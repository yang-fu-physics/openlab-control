"""Outbound station agent. Only relay projections cross the transport boundary."""

from __future__ import annotations

import csv
import hashlib
import http.client
import json
import logging
import os
import socket
import sqlite3
import ssl
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from ..instruments.base import InstrumentError
from ..models import Severity
from .files import load_secret, open_read
from .planning import ApiError, digest
from .runs import allowed
from .sanitize import (
    build_events_sanitized_dat,
    build_module_settings_summary,
    build_sequence_sanitized_seq,
    sanitize_dat_bytes,
    sanitize_text,
)


class RelayRedirectError(http.client.HTTPException):
    """The agent must never forward its token to a redirect target."""


@dataclass
class _Upload:
    source_generation: int
    generation: int
    offset: int = 0
    final_sha256: str = ""
    eof_sent: bool = False
    deleted_sent: bool = False


def _json(value):
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=lambda v: v.isoformat(),
    ).encode()


def _object(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Expected a relay JSON object")
    return value


class OpenLabRelayClient:
    def __init__(self, service, *, chunk_bytes=262144, ssl_context=None):
        self.service = service
        config = service.config
        self.relay = relay = config.api.relay
        self._token = load_secret(
            config.project_root,
            relay.token_env,
            relay.token_file,
            required=True,
            label="Relay API token",
        )
        self._url = urlsplit(relay.endpoint)
        self._base = f"{self._url.path.rstrip('/')}/agent/v1/stations/{relay.station_id}"
        self._context = ssl_context
        if self._url.scheme == "https" and ssl_context is None:
            self._context = ssl.create_default_context()
            self._context.minimum_version = ssl.TLSVersion.TLSv1_2
        if type(chunk_bytes) is not int or not 1 <= chunk_bytes <= 1048576:
            raise ValueError("Expected 1..1048576 bytes per chunk")
        self.chunk_bytes = chunk_bytes
        self._capabilities_sha = None
        self._uploads: dict[tuple[str, str], _Upload] = {}
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        # Keep the socket even when getresponse detaches it for Connection: close.
        self._connections: dict[http.client.HTTPConnection, socket.socket | None] = {}
        self._threads = []

    def start(self):
        for name, operation, interval in (
            ("Heartbeat", self._heartbeat, self.relay.heartbeat_interval_seconds),
            ("Sync", self._sync, self.relay.sync_interval_seconds),
            ("Command", self._poll, 0),
        ):
            worker = threading.Thread(
                name="OpenLabRelay" + name,
                target=self._work,
                args=(operation, interval),
                daemon=True,
            )
            worker.start()
            self._threads.append(worker)

    def close(self, timeout_seconds: float = 0.5):
        deadline = time.monotonic() + timeout_seconds
        self._stop_event.set()
        with self._lock:
            connections = tuple(self._connections.items())
        for conn, sock in connections:
            sock = sock or conn.sock
            if sock is not None:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                if os.name == "nt":
                    # On Winsock shutdown alone doesn't wake a pending select.
                    # HTTPResponse.makefile() keeps the handle open past conn.close().
                    with suppress(OSError):
                        socket.close(sock.detach())
            with suppress(OSError):
                conn.close()
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))

    def _request(self, method, path, timeout, body=b"", headers=None):
        url = self._url
        if url.scheme == "https":
            conn = http.client.HTTPSConnection(
                url.hostname, url.port, timeout=timeout, context=self._context
            )
        else:  # parse_config limits HTTP to loopback.
            conn = http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)
        fields = {
            "Authorization": b"Bearer " + self._token,
            "Content-Length": str(len(body)),
            "Content-Type": "application/json",
            "Connection": "close",
            **(headers or {}),
        }
        with self._lock:
            if self._stop_event.is_set():
                raise ConnectionAbortedError("Relay stopped")
            self._connections[conn] = None
        try:
            conn.connect()
            conn.auto_open = False
            with self._lock:
                if self._stop_event.is_set():
                    raise ConnectionAbortedError("Relay stopped")
                self._connections[conn] = conn.sock
            conn.request(method, self._base + path, body, fields)
            with conn.getresponse() as response:
                status = response.status
                if 300 <= status < 400:
                    raise RelayRedirectError(f"Relay refused redirect (HTTP {status})")
                if not 200 <= status < 300 and not (status == 409 and path.endswith("/append")):
                    raise http.client.HTTPException(f"Relay HTTP {status}")
                limit = 2 * 1024 * 1024
                raw = response.read(limit + 1)
                if len(raw) > limit or response.length:
                    raise http.client.HTTPException("Oversized or incomplete relay response")
                return status, raw
        finally:
            with self._lock:
                del self._connections[conn]
            conn.close()

    def _work(self, operation, interval):
        while not self._stop_event.is_set():
            try:
                operation()
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                ApiError,
                csv.Error,
                RecursionError,
                OverflowError,
            ) as exc:
                if self._stop_event.is_set():
                    return
                if operation == self._heartbeat:
                    # Event listeners include the run logger, owned by the runtime loop.
                    runtime = self.service.runtime
                    runtime._loop.call_soon_threadsafe(
                        runtime.events.report,
                        Severity.WARNING,
                        "relay",
                        "RELAY_UNREACHABLE",
                        f"Relay heartbeat failed: {exc}",
                        self.relay.endpoint,
                    )
                else:
                    logging.warning("Relay %s failed: %s", operation.__name__, exc)
                self._stop_event.wait(interval or 1)
            else:
                self._stop_event.wait(interval)

    def _heartbeat(self):
        status = self.service.runtime_snapshot(True, channel="relay")
        caps = self.service.capabilities("relay")[0]
        sha = digest(caps)
        state = dict(
            station_id=self.relay.station_id,
            mode=self.relay.mode,
            static_config_sha256=caps["static_config_sha256"],
            capabilities_sha256=sha,
            status=status,
            active_run_id=status["run_id"],
        )
        data = _json(state)
        if len(data) >= 65536:
            state["status"] = {
                k: status[k]
                for k in (
                    "online",
                    "phase",
                    "run_instance_id",
                    "job_id",
                    "run_id",
                    "control_ready",
                    "active_alarm_count",
                )
            }
            data = _json(state)
        timeout = self.relay.heartbeat_timeout_seconds
        _, raw = self._request("PUT", "/state", timeout, data)
        if raw and _object(raw).get("need_capabilities") is True:
            self._capabilities_sha = None
        if sha != self._capabilities_sha:
            self._request("PUT", "/capabilities", timeout, _json(caps))
            self._capabilities_sha = sha
        self.service.runtime.resolve_event("relay", "RELAY_UNREACHABLE", self.relay.endpoint)

    def _sync(self):
        runs = self.service.runs
        journal = runs.journal
        recent = runs.listing(20, None)["runs"]
        active = journal.active
        if active:
            if not any(row["run_id"] == active.name for row in recent):
                recent.append(runs.info(active.name))
            recent.sort(key=lambda row: row["run_id"] != active.name)
        for run in recent:
            if self._stop_event.is_set():
                return
            directory = Path(run["local_directory"])
            key = run["run_id"]
            names = {f["path"] for f in run["files"]}
            # Missing files no longer appear in listing. A sidecar can even be
            # created and deleted between the first two sync passes.
            names.update(name for rid, name in self._uploads if rid == key)
            if directory == journal.active:
                for path in journal.current_paths.copy():
                    if path.is_relative_to(directory):
                        rel = path.relative_to(directory)
                        if allowed(rel):
                            names.add(rel.as_posix())
            names.update(("sequence.sanitized.seq", "module_settings.summary.json"))
            event_name = self.service.config.logging.event_file_name
            if event_name in names:
                names.remove(event_name)
                names.add("events.sanitized.dat")
            for name in sorted(names):
                if self._stop_event.is_set():
                    return
                path = Path(name)
                if path.name.casefold() in ("events.dat", event_name.casefold()):
                    continue
                if path.suffix.lower() == ".rawdata" and not self.relay.upload_rawdata:
                    continue
                live = directory == journal.active
                try:
                    generation, content = self._view(directory, name, live)
                except (ValueError, csv.Error, OSError) as exc:
                    logging.warning("Cannot read relay view %s/%s: %s", key, name, exc)
                    continue
                if (
                    content is None
                    and name == "module_settings.summary.json"
                    and (key, name) not in self._uploads
                ):
                    continue
                self._upload(key, name, generation, content, live)

    def _view(self, directory, name, live):
        config = self.service.config
        runs = self.service.runs
        if name == "module_settings.summary.json":
            # Settings and sequence are immutable snapshots, written before
            # journal.active is published. They have no mutable journal entry.
            modules, _ = self.service.runtime_snapshot(False, "relay")
            return 1, build_module_settings_summary(
                directory,
                modules,
                resources=config.resource_payload("measurement"),
                upload_raw_module_settings=self.relay.upload_raw_module_settings,
                project_root=config.project_root,
            )
        source = {
            "events.sanitized.dat": config.logging.event_file_name,
            "sequence.sanitized.seq": "sequence.seq",
        }.get(name, name)
        path = directory / source
        entry = runs.journal.entries.get(path)
        generation = 1
        try:
            if live and entry:
                with entry.truncation_lock:
                    with entry.metadata_lock:
                        generation, deleted, size = (
                            entry.generation,
                            entry.deleted,
                            entry.committed_bytes,
                        )
                    if deleted:
                        return generation, None
                    with open_read(runs.root, path) as handle:
                        raw = handle.read(size)
                    if len(raw) != size:
                        raise ValueError("Incomplete committed file")
            else:
                if live and source != "sequence.seq":
                    raise ValueError("Unjournaled active file")
                if entry:
                    generation = entry.generation
                    if entry.deleted:
                        return generation, None
                with open_read(runs.root, path) as handle:
                    raw = handle.read()
        except FileNotFoundError:
            return generation, None

        redactions = self.service._redactions()
        if name == "events.sanitized.dat":
            content = build_events_sanitized_dat(raw, **redactions)
        elif name == "sequence.sanitized.seq":
            content = build_sequence_sanitized_seq(raw.decode("utf8"), **redactions)
        elif path.suffix.lower() == ".rawdata":
            content = raw
        else:
            content = sanitize_dat_bytes(
                raw,
                is_instrument_status=path.name.casefold()
                in ("instrument_status.dat", config.logging.instrument_status_file_name.casefold()),
                keep_messages=False,
                **redactions,
            )
        return generation, content

    def _upload(self, run_id, name, generation, content, live):
        key = run_id, name
        state = self._uploads.get(key)
        # The wire generation can advance independently of the file journal:
        # a projection changed, or the relay already knows a newer generation.
        if state is None:
            state = self._uploads[key] = _Upload(generation, generation)
        elif state.source_generation != generation:
            state = self._uploads[key] = _Upload(generation, max(generation, state.generation + 1))

        path = f"/runs/{quote(run_id, safe='')}/files/{quote(name)}"
        timeout = self.relay.sync_timeout_seconds
        if content is None:
            if not state.deleted_sent:
                self._request("DELETE", f"{path}?generation={state.generation}", timeout)
                state.deleted_sent = True
            return

        prefix = hashlib.sha256(memoryview(content)[: state.offset])
        if (
            state.deleted_sent
            or state.offset > len(content)
            or (state.offset and prefix.hexdigest() != state.final_sha256)
            or (state.eof_sent and state.offset != len(content))
        ):
            state = self._uploads[key] = _Upload(generation, state.generation + 1)
            prefix = hashlib.sha256()
        conflicts = 0
        while not self._stop_event.is_set() and (
            state.offset < len(content) or (not live and not state.eof_sent)
        ):
            chunk = content[state.offset : state.offset + self.chunk_bytes]
            end = state.offset + len(chunk)
            eof = not live and end == len(content)
            prefix.update(chunk)
            headers = {
                "Content-Type": "application/octet-stream",
                "X-File-Generation": str(state.generation),
                "X-Offset": str(state.offset),
                "X-Chunk-Sha256": hashlib.sha256(chunk).hexdigest(),
                "X-EOF": "true" if eof else "false",
            }
            if eof:
                headers.update({"X-Final-Size": str(end), "X-Final-Sha256": prefix.hexdigest()})
            status, raw = self._request("POST", path + "/append", timeout, chunk, headers)
            if status == 409:
                conflict = _object(raw)
                error = conflict.get("error", {})
                if not isinstance(error, dict):
                    raise ValueError("Invalid relay conflict error")
                details = error.get("details") or {}
                if not isinstance(details, dict):
                    raise ValueError("Invalid relay conflict details")
                offset = conflict.get("expected_offset", details.get("expected_offset"))
                expected = conflict.get("expected_generation", details.get("expected_generation"))
                if (
                    error.get("code", conflict.get("code")) == "STALE_GENERATION"
                    or type(offset) is not int
                    or not 0 <= offset <= len(content)
                ):
                    offset = 0
                    if type(expected) is int and expected > state.generation:
                        state.generation = expected
                prefix = hashlib.sha256(memoryview(content)[:offset])
                state.offset = offset
                state.final_sha256 = prefix.hexdigest()
                conflicts += 1
                if conflicts > 3:
                    raise http.client.HTTPException("Repeated relay append conflicts")
                continue
            state.offset = end
            state.final_sha256 = prefix.hexdigest()
            state.eof_sent = eof

    def _poll(self):
        status, raw = self._request(
            "GET",
            f"/commands/next?wait={self.relay.command_poll_wait_seconds}",
            self.relay.command_poll_timeout_seconds,
        )
        if status == 204 or self._stop_event.is_set():
            return
        envelope = _object(raw)
        command = envelope.get("command", envelope)
        if command is None:
            return
        if not isinstance(command, dict) or not isinstance(command.get("command_id"), str):
            raise ValueError("Missing relay command ID")
        command_id = command["command_id"]
        if not command_id or command_id in (".", ".."):
            raise ValueError("Invalid relay command ID")
        path = f"/commands/{quote(command_id, safe='')}/result"
        try:
            code, body = self._dispatch(command)
        except ApiError as exc:
            error = exc
        except InstrumentError as exc:
            error = ApiError(exc.code, str(exc), 409)
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
            error = ApiError("INVALID_REQUEST", str(exc), 400)
        except TimeoutError as exc:
            error = ApiError("TIMEOUT", str(exc), 503)
        except (OSError, sqlite3.Error):
            error = ApiError("STORAGE_ERROR", "Station storage operation failed", 500)
        else:
            error = None
        if error:
            clean = self.service._relay_error(error)
            code = clean.status
            body = {"error": dict(code=clean.code, message=str(clean), details=clean.details)}
        self._request(
            "POST", path, self.relay.heartbeat_timeout_seconds, _json(dict(status=code, body=body))
        )

    def _dispatch(self, command):
        service = self.service
        kind = command["kind"]
        payload = command["payload"]
        if not isinstance(payload, dict):
            raise ValueError("Expected a command payload object")
        if len(_json(payload)) > service.config.api.max_body_bytes:
            raise ApiError("BODY_TOO_LARGE", "Invalid request size", 413)
        if kind == "submit_job":
            result = service.submit(payload, channel="relay")
        elif kind == "submit_module":
            module_id, action, body = payload["module_id"], payload["action"], payload["body"]
            if (
                not isinstance(module_id, str)
                or action not in ("enable", "disable", "settings")
                or not isinstance(body, dict)
                or "module_id" in body
                or "action" in body
            ):
                raise ValueError("Invalid module request")
            result = service.submit(
                body, module_id=module_id, module_action=action, channel="relay"
            )
        elif kind == "remote_decide":
            result = service.runtime_result(service.remote_decide(payload))
        elif kind == "control":
            age = command.get("age_seconds")
            received = time.monotonic()
            if type(age) in (int, float):
                received -= max(0.0, float(age))
            return 200, service.runtime_result(service.control(payload, received, channel="relay"))
        elif kind == "get_job":
            if not isinstance(payload["job_id"], str):
                raise ValueError("Expected a job ID")
            return 200, service.job(payload["job_id"], channel="relay")
        elif kind in ("get_events", "get_audit"):
            limit = int(payload.get("limit", 100))
            if not 1 <= limit <= 500:
                raise ValueError("Expected a limit of 1..500")
            if kind == "get_events":
                return 200, service.events(
                    bool(payload.get("active_only", True)), limit, channel="relay"
                )
            audit = service.audit(limit)
            for row in audit["records"]:
                row["action"] = sanitize_text(row["action"], **service._redactions())
            return 200, audit
        elif kind == "get_capabilities":
            return 200, service.capabilities("relay")[0]
        elif kind == "get_status":
            return 200, service.runtime_snapshot(True, "relay")
        else:
            raise ApiError("INVALID_COMMAND", "Unknown relay command", 400)
        pending = result["state"] in (
            "awaiting_approval",
            "approved",
            "preparing",
            "starting",
            "running",
            "paused",
            "stopping",
        )
        return (202 if pending else 200), result
