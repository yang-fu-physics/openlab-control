"""Standalone OpenLab relay. Only sanitized station projections belong here."""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import socket
import sqlite3
import ssl
import stat
import threading
import time
import tomllib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote
from uuid import uuid4
from weakref import WeakValueDictionary

SCOPES = frozenset({"read", "preflight", "stage", "write", "control", "approve"})
STATION = re.compile(r"[a-z][a-z0-9_-]{0,63}")
TOKEN = re.compile(r"[!-~]{32,256}")


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


@dataclass(frozen=True)
class ClientTokenConfig:
    name: str
    token: str = field(repr=False)
    stations: tuple[str, ...]
    scopes: frozenset[str]

    def __post_init__(self):
        if not isinstance(self.token, str) or not TOKEN.fullmatch(self.token):
            raise ValueError("Invalid client token")
        if not self.scopes <= SCOPES:
            raise ValueError("Unknown client scope")
        if isinstance(self.stations, str) or any(
            not isinstance(s, str) or (s != "*" and not STATION.fullmatch(s)) for s in self.stations
        ):
            raise ValueError("Invalid client station ID")

    def permits(self, station_id):
        return "*" in self.stations or station_id in self.stations

    def require(self, scope):
        if scope not in self.scopes:
            raise Error(403, "SCOPE_FORBIDDEN", "Missing scope: " + scope)


@dataclass(frozen=True)
class RelayServerConfig:
    host: str = "127.0.0.1"
    port: int = 8443
    storage_dir: Path = Path("relay-data")
    agent_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    client_tokens: tuple[ClientTokenConfig, ...] = ()
    offline_threshold_seconds: float = 30.0
    command_timeout_seconds: float = 30.0
    max_body_bytes: int = 1048576
    tls_cert: str | None = None
    tls_key: str | None = None

    def __post_init__(self):
        for sid, token in self.agent_tokens.items():
            if (
                not isinstance(sid, str)
                or not STATION.fullmatch(sid)
                or not isinstance(token, str)
                or not TOKEN.fullmatch(token)
            ):
                raise ValueError("Invalid agent station ID or token")
        tokens = [*self.agent_tokens.values(), *(c.token for c in self.client_tokens)]
        if len(set(tokens)) != len(tokens):
            raise ValueError("Use distinct tokens for each station and client")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ValueError("Configure both tls_cert and tls_key")
        if not self.tls_cert and self.host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("Configure TLS to bind a non-loopback host")
        for seconds in (self.offline_threshold_seconds, self.command_timeout_seconds):
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("Expected a positive finite timeout")
        if type(self.max_body_bytes) is not int or self.max_body_bytes <= 0:
            raise ValueError("Invalid body limit")


def load_relay_server_config(path):
    path = Path(path).resolve()
    text = path.read_text(encoding="utf8")
    config = json.loads(text) if path.suffix.lower() == ".json" else tomllib.loads(text)

    def secret(entry):
        if isinstance(entry, str):
            return entry
        sources = entry.keys() & {"token", "token_env", "token_file"}
        if len(sources) != 1:
            raise ValueError("Choose exactly one token source")
        if "token_env" in entry:
            return os.environ[entry["token_env"]]
        if "token_file" in entry:
            return (path.parent / entry["token_file"]).read_text("ascii").removesuffix("\n")
        return entry["token"]

    config["agent_tokens"] = {k: secret(v) for k, v in config["agent_tokens"].items()}
    clients = []
    for c in config["client_tokens"]:
        if not isinstance(c["stations"], list) or not isinstance(c["scopes"], list):
            raise ValueError("Client stations and scopes must be arrays")
        clients.append(
            ClientTokenConfig(c["name"], secret(c), tuple(c["stations"]), frozenset(c["scopes"]))
        )
    config["client_tokens"] = tuple(clients)
    config["storage_dir"] = path.parent / config.get("storage_dir", "relay-data")
    for key in ("tls_cert", "tls_key"):
        if config.get(key):
            config[key] = str(path.parent / config[key])
    return RelayServerConfig(**config)


class Error(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details


def offline():
    return Error(503, "STATION_OFFLINE", "Station unavailable")


@dataclass
class Command:
    kind: str
    payload: dict
    created: float = field(default_factory=time.monotonic)
    done: threading.Event = field(default_factory=threading.Event)
    delivered: bool = False
    result: tuple[int, dict] | None = None


class Station:
    def __init__(self, station_id, config):
        self.station_id = station_id
        self.config = config
        self.condition = threading.Condition()
        self.closing = False
        self.poll_epoch = 0
        self.last_heartbeat_at = None
        self.state = {}
        self.capabilities = self.capabilities_sha256 = None
        self.expected_capabilities_sha256 = None
        self.commands: dict[str, Command] = {}

    def online(self):
        return (
            not self.closing
            and self.last_heartbeat_at is not None
            and time.monotonic() - self.last_heartbeat_at < self.config.offline_threshold_seconds
        )

    def info(self):
        with self.condition:
            age = (
                None
                if self.last_heartbeat_at is None
                else time.monotonic() - self.last_heartbeat_at
            )
            return dict(
                station_id=self.station_id,
                online=self.online(),
                mode=self.state.get("mode"),
                last_heartbeat_age_seconds=age,
                active_run_id=self.state.get("active_run_id"),
            )

    def cancel(self):
        # Retire long polls from the previous connection before offering new work.
        self.poll_epoch += 1
        for command in self.commands.values():
            command.done.set()
        self.commands.clear()
        self.condition.notify_all()

    def heartbeat(self, state):
        if state.get("station_id", self.station_id) != self.station_id or not isinstance(
            state.get("status"), dict
        ):
            raise Error(400, "INVALID_REQUEST", "Invalid station state")
        with self.condition:
            # A new heartbeat after a gap must never revive an old queue.
            if self.last_heartbeat_at is not None and not self.online():
                self.cancel()
            self.last_heartbeat_at = time.monotonic()
            self.state = state
            if "capabilities_sha256" in state:
                self.expected_capabilities_sha256 = state["capabilities_sha256"]
            need = (
                self.capabilities is None
                or self.capabilities_sha256 != self.expected_capabilities_sha256
            )
            return dict(ok=True, need_capabilities=need)

    def forward(self, kind, payload):
        key = uuid4().hex
        command = Command(kind, payload)
        deadline = command.created + self.config.command_timeout_seconds
        with self.condition:
            if not self.online():
                raise offline()
            self.commands[key] = command
            self.condition.notify()
        while True:
            with self.condition:
                if command.result is not None:
                    return command.result
                if command.done.is_set() or not self.online():
                    self.commands.pop(key, None)
                    raise offline()
                if time.monotonic() >= deadline:
                    del self.commands[key]
                    raise Error(504, "GATEWAY_TIMEOUT", "Station did not reply in time")
                expiry = self.last_heartbeat_at + self.config.offline_threshold_seconds
            command.done.wait(min(deadline, expiry) - time.monotonic())

    def poll(self, wait):
        deadline = time.monotonic() + min(max(wait, 0), 30)
        with self.condition:
            self.poll_epoch += 1
            self.condition.notify_all()
            epoch = self.poll_epoch
            while not self.closing and epoch == self.poll_epoch:
                if self.online():
                    for key, command in self.commands.items():
                        age = time.monotonic() - command.created
                        if not command.delivered and age < self.config.command_timeout_seconds:
                            command.delivered = True
                            return {
                                "command": dict(
                                    command_id=key,
                                    kind=command.kind,
                                    payload=command.payload,
                                    age_seconds=age,
                                )
                            }
                if not self.condition.wait(deadline - time.monotonic()):
                    break
        return None

    def resolve(self, key, data):
        status, body = data.get("status"), data.get("body")
        if (
            type(status) is not int
            or not (200 <= status < 300 or 400 <= status < 600)
            or not isinstance(body, dict)
        ):
            raise Error(400, "INVALID_REQUEST", "Invalid command result")
        with self.condition:
            command = self.commands.get(key)
            if (
                command is None
                or not command.delivered
                or not self.online()
                or time.monotonic() - command.created >= self.config.command_timeout_seconds
            ):
                raise Error(404, "COMMAND_NOT_FOUND", "Unknown command")
            del self.commands[key]
            command.result = status, body
            command.done.set()
        return {"ok": True}


def check_component(parent, part):
    if (
        not part
        or part.endswith((" ", "."))
        or re.search(r'[\x00-\x1f<>:"|?*/\\]', part)
        or re.fullmatch(
            r"con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³]",
            part.split(".")[0].rstrip(),
            re.I,
        )
    ):
        raise Error(403, "FILE_FORBIDDEN", "Invalid file path")
    path = parent / part
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (
            not stat.S_ISDIR(info.st_mode)
            and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
        )
    ):
        raise Error(403, "FILE_FORBIDDEN", "Unsafe file path")
    return path


def generation_path(path, generation):
    return check_component(path.parent, f"{path.name}.g{generation}")


def metadata(row):
    return dict(
        path=row["rel_path"],
        generation=row["generation"],
        etag=f'"g{row["generation"]}"',
        committed_bytes=row["offset"],
        eof=bool(row["eof"]),
    )


def number(value, minimum=0, maximum=2**63 - 1):
    if not re.fullmatch(r"[0-9]+", value) or not minimum <= int(value) <= maximum:
        raise Error(400, "INVALID_REQUEST", "Integer outside allowed range")
    return int(value)


class Storage:
    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()
        self.database = self.root / "relay.sqlite"
        self.lock = threading.Lock()
        self.files = WeakValueDictionary()
        self.digests = {}
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS synced_files(
                station_id TEXT, run_id TEXT, rel_path TEXT, generation INTEGER NOT NULL,
                offset INTEGER NOT NULL, sha256 TEXT NOT NULL, eof INTEGER NOT NULL,
                deleted INTEGER NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY(station_id, run_id, rel_path))"""
            )

    def runs(self, sid, run=None, limit=50, cursor=None):
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            keys = (
                [run]
                if run is not None
                else [
                    row[0]
                    for row in db.execute(
                        """SELECT DISTINCT run_id FROM synced_files
                       WHERE station_id=? AND deleted=0 AND (? IS NULL OR run_id < ?)
                       ORDER BY run_id DESC LIMIT ?""",
                        (sid, cursor, cursor, limit + 1),
                    )
                ]
            )
            runs = []
            for key in keys[:limit]:
                rows = db.execute(
                    """SELECT * FROM synced_files WHERE station_id=? AND run_id=?
                                     AND deleted=0 ORDER BY rel_path""",
                    (sid, key),
                )
                runs.append(dict(run_id=key, files=[metadata(r) for r in rows]))
            if run is not None:
                if not runs[0]["files"]:
                    raise Error(404, "RUN_NOT_FOUND", "Unknown run")
                return runs[0]
            return dict(runs=runs, next_cursor=keys[limit - 1] if len(keys) > limit else None)

    @contextmanager
    def file(self, key):
        sid, run, name = key
        parts = ["files", sid, run, *name.split("/")]
        path = self.root
        for part in parts:
            path = check_component(path, part)
        if path.suffix.lower() not in (".dat", ".seq", ".json", ".rawdata"):
            raise Error(403, "FILE_FORBIDDEN", "Unsupported file type")
        with self.lock:
            lock = self.files.setdefault(path, threading.Lock())
        with lock, closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """SELECT * FROM synced_files WHERE station_id=? AND run_id=?
                                AND rel_path=?""",
                key,
            ).fetchone()
            # Adopt files written before generation suffixes on first access.
            if row and not row["deleted"] and path.is_file():
                current = generation_path(path, row["generation"])
                if not current.exists():
                    path.rename(current)
            yield db, path, row

    def read(self, key, headers, *, tail=None):
        with self.file(key) as (_, path, row):
            if not row or row["deleted"]:
                raise Error(404, "FILE_NOT_FOUND", "Unknown file")
            meta = metadata(row)
            for field in ("If-Range", "If-Match"):
                if field in headers and headers.get_all(field) != [meta["etag"]]:
                    raise Error(412, "STALE_GENERATION", "File has been replaced")
            path = generation_path(path, meta["generation"])
            size = meta["committed_bytes"]
            if tail is not None:
                with path.open("rb") as stream:
                    return {**meta, **summary(stream, size, tail, eof=meta["eof"])}
            start, end = byte_range(headers, size)
            if meta["eof"]:
                return meta, start, end, path.open("rb")
            end = min(end, start + 1048576)
            with path.open("rb") as stream:
                stream.seek(start)
                data = stream.read(end - start)
                if len(data) != end - start:
                    raise OSError("Incomplete committed slice")
            return meta, start, end, io.BytesIO(data)

    def update(self, key, generation, *, chunk=None, headers=None):
        with self.file(key) as (db, path, row):
            if row and row["generation"] > generation:
                raise Error(
                    409,
                    "STALE_GENERATION",
                    "Newer generation exists",
                    expected_generation=row["generation"],
                    expected_offset=row["offset"],
                )
            deleted = chunk is None
            same = row and row["generation"] == generation
            obsolete = None
            if row and not row["deleted"] and (deleted or not same):
                obsolete = generation_path(path, row["generation"])
            if deleted:
                offset, sha, eof = 0, "", False
                result = dict(ok=True, deleted=True, generation=generation)
            else:
                offset = number(headers.get("X-Offset", ""))
                eof = headers.get("X-EOF") == "true"
                expected = row["offset"] if same else 0
                if same and (row["deleted"] or (row["eof"] and offset >= expected)):
                    if (
                        row["eof"]
                        and offset == expected
                        and not chunk
                        and eof
                        and headers.get("X-Final-Size") == str(offset)
                        and headers.get("X-Final-Sha256", "").lower() == row["sha256"]
                    ):
                        return dict(ok=True, generation=generation, offset=offset, eof=True)
                    raise Error(
                        409,
                        "STALE_GENERATION",
                        "Generation deleted" if row["deleted"] else "Generation already finalized",
                        expected_generation=generation + 1,
                        expected_offset=0,
                    )
                if offset != expected:
                    raise Error(
                        409,
                        "OFFSET_MISMATCH",
                        "Resume at committed offset",
                        expected_generation=generation,
                        expected_offset=expected,
                    )
                if headers.get("X-EOF") not in ("true", "false"):
                    raise Error(400, "INVALID_REQUEST", "Invalid X-EOF")
                path = generation_path(path, generation)
                # Hash a candidate copy so failed writes and commits leave retries intact.
                cached = self.digests.get(path)
                digest = cached.copy() if cached else hashlib.sha256()
                if offset and not cached:
                    with path.open("rb") as stream:
                        remaining = offset
                        while remaining:
                            block = stream.read(min(remaining, 262144))
                            if not block:
                                raise OSError("Incomplete stored file")
                            digest.update(block)
                            remaining -= len(block)
                    self.digests[path] = digest.copy()
                digest.update(chunk)
                sha = digest.hexdigest()
                if eof and (
                    headers.get("X-Final-Size") != str(offset + len(chunk))
                    or headers.get("X-Final-Sha256", "").lower() != sha
                ):
                    raise Error(400, "FINAL_CHECKSUM_MISMATCH", "Invalid final size or digest")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("r+b" if offset else "wb") as stream:
                    stream.seek(offset)
                    stream.write(chunk)
                    stream.truncate()
                    stream.flush()
                offset += len(chunk)
                result = dict(ok=True, generation=generation, offset=offset, eof=eof)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO synced_files VALUES(?,?,?,?,?,?,?,?,?)",
                    (*key, generation, offset, sha, eof, deleted, time.time()),
                )
            if not deleted:
                if eof:
                    self.digests.pop(path, None)
                else:
                    self.digests[path] = digest
            if obsolete is not None:
                self.digests.pop(obsolete, None)
                # Windows may still have a reader on the previous generation.
                with suppress(OSError):
                    obsolete.unlink(missing_ok=True)
            return result


def byte_range(headers, size):
    ranges = headers.get_all("Range", [])
    if not ranges:
        return 0, size
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", ranges[0])
    if len(ranges) > 1 or not match or not any(match.groups()):
        raise Error(416, "INVALID_RANGE", "Expected one byte range", size=size)
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(size, int(last) + 1) if last else size
    else:
        start, end = max(0, size - int(last)), size
    if start >= end:
        raise Error(416, "INVALID_RANGE", "Range outside committed bytes", size=size)
    return start, end


def summary(stream, size, tail, *, eof):
    header = []
    while stream.tell() < min(size, 1048576):
        raw = stream.readline(min(65537, size - stream.tell()))
        if len(raw) > 65536 or not raw.endswith(b"\n"):
            raise Error(422, "NOT_MEASUREMENT_DAT", "Incomplete DAT header")
        line = raw.decode("utf-8-sig").rstrip("\r\n")
        if line == "[Data]" and header and header[0] == "[Header]":
            break
        header.append(line)
    else:
        raise Error(422, "NOT_MEASUREMENT_DAT", "Expected a DAT header")

    def lines():
        nonlocal length, exhausted
        while stream.tell() < size:
            raw = stream.readline(min(65537, size - stream.tell()))
            length += len(raw)
            if length > 65536:
                raise Error(422, "ROW_TOO_LONG", "DAT record exceeds 64 KiB")
            if not raw.endswith(b"\n"):
                break
            yield raw.decode("utf8")
        exhausted = True

    length = 0
    exhausted = False
    reader = csv.reader(lines(), strict=True)
    columns = next(reader, None)
    if not columns:
        raise Error(422, "NOT_MEASUREMENT_DAT", "Expected DAT columns")
    length = count = 0
    rows = deque(maxlen=tail)
    try:
        for row in reader:
            length = 0
            count += 1
            rows.append(row)
    except csv.Error:
        # An active upload may end inside a quoted multiline record.
        if eof or not exhausted:
            raise
    return dict(header_lines=header, columns=columns, committed_rows=count, tail=list(rows))


class RelayServer(HTTPServer):
    request_queue_size = 64

    def __init__(self, config: RelayServerConfig):
        self.config = config
        self.stations = {sid: Station(sid, config) for sid in config.agent_tokens}
        self.storage = Storage(config.storage_dir)
        self.forward_slots = threading.BoundedSemaphore(16)
        self.max_clients = max(64, len(self.stations) + 64)
        self.clients = set()
        self.lock = threading.Lock()
        if ":" in config.host:
            self.address_family = socket.AF_INET6
        if config.tls_cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(config.tls_cert, config.tls_key)
        super().__init__((config.host, config.port), Handler)
        if config.tls_cert:
            # Handshake in a worker, never in accept().
            self.socket = context.wrap_socket(
                self.socket, server_side=True, do_handshake_on_connect=False
            )
        self.pool = ThreadPoolExecutor(
            max_workers=max(32, len(self.stations) + 32), thread_name_prefix="OpenLabRelayHTTP"
        )
        self.thread = threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def process_request(self, request, address):
        with self.lock:
            if len(self.clients) < self.max_clients:
                self.clients.add(request)
                request.settimeout(35)
                self.pool.submit(self.handle_client, request, address).add_done_callback(
                    lambda future: future.result()
                )
                return
        if not isinstance(request, ssl.SSLSocket):
            with suppress(OSError):
                request.settimeout(0.05)
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nCache-Control: no-store\r\nContent-Length: 0\r\n\r\n"
                )
        self.shutdown_request(request)

    def handle_client(self, request, address):
        try:
            self.finish_request(request, address)
        except (ConnectionError, TimeoutError, ssl.SSLError) as exc:
            logging.debug("Relay connection ended: %s", exc)
        except OSError as exc:
            if request.fileno() != -1:
                raise
            logging.debug("Relay socket closed during shutdown: %s", exc)
        finally:
            with self.lock:
                self.clients.remove(request)
            self.shutdown_request(request)

    def close(self):
        for station in self.stations.values():
            with station.condition:
                station.closing = True
                station.cancel()
        self.shutdown()
        self.thread.join()
        self.server_close()
        with self.lock:
            for request in self.clients:
                with suppress(OSError):
                    request.shutdown(socket.SHUT_RDWR)
                if os.name == "nt":
                    # Wake pending Winsock selects even with makefile references.
                    with suppress(OSError):
                        socket.close(request.detach())
        self.pool.shutdown()


class Handler(BaseHTTPRequestHandler):
    server: RelayServer

    def log_message(self, format, *args):
        logging.debug("Relay HTTP %s", format % args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def reply(self, status, body, *, range_size=None):
        data = b"" if status == 204 else encode(body)
        self.send_response(status)
        if range_size is not None:
            self.send_header("Content-Range", f"bytes */{range_size}")
        if status != 204:
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authenticate(self, agent, sid):
        config = self.server.config
        fields = self.headers.get_all("Authorization", [])
        if len(fields) == 1 and fields[0].startswith("Bearer ") and TOKEN.fullmatch(fields[0][7:]):
            token = fields[0][7:]
            if agent:
                for owner, expected in config.agent_tokens.items():
                    if hmac.compare_digest(token, expected):
                        if owner != sid:
                            raise Error(
                                403, "STATION_FORBIDDEN", "Token belongs to another station"
                            )
                        return None
            else:
                for client in config.client_tokens:
                    if hmac.compare_digest(token, client.token):
                        if sid is not None and not client.permits(sid):
                            raise Error(403, "STATION_FORBIDDEN", "Station access denied")
                        return client
        raise Error(401, "UNAUTHORIZED", "Valid bearer token required")

    def read_body(self):
        data = self.rfile.read(self.length)
        self.body_read = True
        if len(data) != self.length:
            raise Error(400, "INCOMPLETE_BODY", "Truncated body")
        return data

    def json_body(self):
        if self.headers.get_content_type() != "application/json":
            raise Error(415, "JSON_REQUIRED", "Expected application/json")
        value = json.loads(self.read_body().decode())
        if not isinstance(value, dict):
            raise Error(400, "INVALID_REQUEST", "Expected a JSON object")
        encode(value)
        return value

    def dispatch(self):
        path, _, raw = self.path.partition("?")
        match path.split("/"):
            case ["", ("agent" | "api") as channel, "v1", "stations", *parts]:
                sid = unquote(parts[0], errors="strict") if parts else None
            case _:
                raise Error(404, "NOT_FOUND", "Unknown route")
        client = self.authenticate(channel == "agent", sid)
        lengths = self.headers.get_all("Content-Length", [])
        if (
            "Transfer-Encoding" in self.headers
            or len(lengths) > 1
            or (not lengths and self.command in ("POST", "PUT"))
        ):
            raise Error(400, "INVALID_LENGTH", "Expected one Content-Length")
        self.length = number(lengths[0]) if lengths else 0
        if self.length > self.server.config.max_body_bytes:
            raise Error(413, "BODY_TOO_LARGE", "Request too large")
        if sid is None and self.command == "GET" and channel == "api":
            client.require("read")
            return 200, {
                "stations": [s.info() for k, s in self.server.stations.items() if client.permits(k)]
            }
        if sid not in self.server.stations:
            raise Error(404, "STATION_NOT_FOUND", "Unknown station")
        station = self.server.stations[sid]
        route = [unquote(p, errors="strict") for p in parts[1:]]
        query = dict(parse_qsl(raw, strict_parsing=True, max_num_fields=8, errors="strict"))
        if channel == "agent":
            return self.agent(station, route, query)
        return self.remote(station, client, route, query)

    def agent(self, station, route, query):
        storage = self.server.storage
        sid = station.station_id
        match self.command, route:
            case "PUT", ["state"]:
                return 200, station.heartbeat(self.json_body())
            case "PUT", ["capabilities"]:
                caps = self.json_body()
                sha = hashlib.sha256(encode(caps)).hexdigest()
                with station.condition:
                    station.capabilities, station.capabilities_sha256 = caps, sha
                return 200, {"ok": True}
            case "GET", ["commands", "next"]:
                wait = float(query.get("wait", "0"))
                if not math.isfinite(wait):
                    raise Error(400, "INVALID_QUERY", "Invalid wait")
                result = station.poll(wait)
                return (200, result) if result else (204, None)
            case "POST", ["commands", key, "result"]:
                return 200, station.resolve(key, self.json_body())
            case "POST", ["runs", run, "files", *parts, "append"]:
                generation = number(self.headers.get("X-File-Generation", ""), 1)
                chunk = self.read_body()
                if (
                    hashlib.sha256(chunk).hexdigest()
                    != self.headers.get("X-Chunk-Sha256", "").lower()
                ):
                    raise Error(400, "INVALID_CHUNK_SHA256", "Invalid chunk digest")
                return 200, storage.update(
                    (sid, run, "/".join(parts)), generation, headers=self.headers, chunk=chunk
                )
            case "DELETE", ["runs", run, "files", *parts]:
                generation = number(query.get("generation", ""), 1)
                return 200, storage.update((sid, run, "/".join(parts)), generation)
        raise Error(404, "NOT_FOUND", "Unknown agent route")

    def remote(self, station, client, route, query):
        storage = self.server.storage
        sid = station.station_id
        if self.command == "GET" and route and route[0] in ("status", "capabilities", "runs"):
            client.require("read")
            match route:
                case ["status"]:
                    with station.condition:
                        return 200, dict(station.state.get("status", {}), online=station.online())
                case ["capabilities"]:
                    with station.condition:
                        if station.capabilities is None:
                            raise offline()
                        if (
                            station.online()
                            and station.expected_capabilities_sha256 is not None
                            and station.capabilities_sha256 != station.expected_capabilities_sha256
                        ):
                            raise Error(
                                503, "CAPABILITIES_STALE", "Station capabilities update in progress"
                            )
                        return 200, station.capabilities
                case ["runs"]:
                    return 200, storage.runs(
                        sid,
                        limit=number(query.get("limit", "50"), 1, 100),
                        cursor=query.get("cursor"),
                    )
                case ["runs", run]:
                    return 200, storage.runs(sid, run)
                case ["runs", run, "data", "summary"]:
                    name = query.get("file", "")
                    if not name.lower().endswith(".dat"):
                        raise Error(403, "FILE_FORBIDDEN", "Expected a DAT file")
                    tail = number(query.get("tail", "20"), 0, 200)
                    return 200, storage.read((sid, run, name), self.headers, tail=tail)
                case ["runs", run, "files", *parts]:
                    return self.download((sid, run, "/".join(parts)))
        with station.condition:
            if not station.online():
                raise offline()

        def forward(kind, payload):
            if not self.server.forward_slots.acquire(blocking=False):
                raise Error(503, "SERVER_BUSY", "Too many in-flight station requests")
            try:
                return station.forward(kind, payload)
            finally:
                self.server.forward_slots.release()

        match self.command, route:
            case "GET", ["jobs", key, "review"]:
                client.require("approve")
                return forward("get_approval_review", dict(job_id=key))
            case "GET", ["jobs", key]:
                client.require("read")
                return forward("get_job", dict(job_id=key))
            case "GET", [("events" | "audit") as kind]:
                client.require("read")
                payload = dict(limit=number(query.get("limit", "100"), 1, 500))
                if kind == "events":
                    active = query.get("active_only", "true")
                    if active not in ("true", "false"):
                        raise Error(400, "INVALID_QUERY", "Invalid active_only")
                    payload["active_only"] = active == "true"
                return forward("get_" + kind, payload)
            case "POST", ["jobs", key, ("approve" | "reject") as decision]:
                client.require("approve")
                data = self.json_body()
                if (data.get("station_id"), data.get("job_id"), data.get("decision")) != (
                    sid,
                    key,
                    decision,
                ):
                    raise Error(400, "INVALID_JOB", "Approval does not match route")
                return forward("remote_decide", data)
            case "POST", ["jobs"]:
                data = self.write_body()
                action = data.get("action")
                if action not in ("preflight", "stage", "run"):
                    raise Error(400, "INVALID_JOB", "Invalid job action")
                client.require("write" if action == "run" else action)
                return forward("submit_job", data)
            case "POST", ["modules", key, ("enable" | "disable" | "settings") as action]:
                client.require("write")
                return forward(
                    "submit_module", dict(module_id=key, action=action, body=self.write_body())
                )
            case "POST", ["control"]:
                client.require("control")
                return forward("control", self.write_body())
        raise Error(404, "NOT_FOUND", "Unknown client route")

    def write_body(self):
        body = self.json_body()
        keys = self.headers.get_all("Idempotency-Key", [])
        if keys:
            if len(keys) != 1 or body.get("idempotency_key", keys[0]) != keys[0]:
                raise Error(400, "INVALID_IDEMPOTENCY_KEY", "Conflicting idempotency keys")
            body["idempotency_key"] = keys[0]
        return body

    def download(self, key):
        meta, start, end, stream = self.server.storage.read(key, self.headers)
        with stream:
            if meta["eof"]:
                stream.seek(start)
            size = meta["committed_bytes"]
            partial = "Range" in self.headers or end < size
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start))
            self.send_header("ETag", meta["etag"])
            self.send_header("X-File-Generation", str(meta["generation"]))
            self.send_header("X-Committed-Bytes", str(size))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end-1}/{size}")
            if end < size:
                self.send_header("X-Next-Offset", str(end))
            self.end_headers()
            remaining = end - start
            while remaining:
                block = stream.read(min(65536, remaining))
                if not block:
                    raise ConnectionError("Incomplete committed file")
                self.wfile.write(block)
                remaining -= len(block)

    def do_GET(self):
        self.body_read = False
        try:
            response = self.dispatch()
            if response is not None:
                self.reply(*response)
            return
        except Error as exc:
            error = exc
        except (ValueError, OverflowError, RecursionError, csv.Error) as exc:
            error = Error(400, "INVALID_REQUEST", str(exc))
        except (ConnectionError, TimeoutError, ssl.SSLError):
            raise
        except (OSError, sqlite3.Error):
            if self.connection.fileno() == -1:
                raise
            logging.exception("Relay storage error")
            error = Error(500, "STORAGE_ERROR", "Relay storage operation failed")
        self.reply(
            error.status,
            dict(
                error=dict(code=error.code, message=str(error), details=error.details),
                **(error.details if error.status == 409 else {}),
            ),
            range_size=error.details.get("size") if error.status == 416 else None,
        )
        if not self.body_read and self.command in ("POST", "PUT"):
            # Send early denials immediately. Closing with unread input can reset
            # the connection on Windows before the client receives the response.
            with suppress(OSError):
                if not isinstance(self.connection, ssl.SSLSocket):
                    self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(0.05)
                self.rfile.read1(min(self.server.config.max_body_bytes, 65536))

    do_PUT = do_POST = do_DELETE = do_GET


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    with closing(RelayServer(load_relay_server_config(args.config))) as relay:
        try:
            relay.thread.join()
        except KeyboardInterrupt:
            logging.info("Stopping relay")


if __name__ == "__main__":
    main()
