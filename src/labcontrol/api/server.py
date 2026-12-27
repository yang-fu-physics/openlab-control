"""Bounded, authenticated loopback transport. No CORS or HTTP approval routes."""

from __future__ import annotations

import csv
import hmac
import json
import logging
import socket
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, BaseHTTPRequestHandler
from threading import Thread, Lock
from urllib.parse import unquote, parse_qsl

from .files import credentials
from .planning import ApiError
from .policy import token_bytes
from .service import ControlApiService


class OpenLabLocalAPI(HTTPServer):
    def __init__(self, runtime, service=None):
        local = runtime.config.api.local
        if local.host == "::1":
            self.address_family = socket.AF_INET6
        super().__init__((local.host, local.port), Handler)
        try:
            self.service = ControlApiService(runtime) if service is None else service
            self.token, self.session_file = credentials(runtime.config, self.server_port)
        except (OSError, ValueError, sqlite3.Error):
            if service is None and hasattr(self, "service") and self.service.approvals is not None:
                self.service.approvals.owner.close()
            self.server_close()
            raise
        self.authority = (
            f"[::1]:{self.server_port}" if local.host == "::1" else f"127.0.0.1:{self.server_port}"
        )
        self.clients = set()
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="OpenLabHTTP")
        self.thread = Thread(
            target=self.serve_forever, args=(0.05,), daemon=True, name="OpenLabLocalAPI"
        )
        self.thread.start()

    def process_request(self, request, address):
        with self.lock:
            overloaded = len(self.clients) >= 16
            if not overloaded:
                self.clients.add(request)
        if overloaded:
            try:
                request.settimeout(0.05)
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            except OSError as exc:
                logging.debug("Client disconnected during overload response: %s", exc)
            finally:
                self.shutdown_request(request)
            return
        request.settimeout(15)
        self.pool.submit(self.handle_client, request, address).add_done_callback(
            lambda future: future.result()
        )

    def handle_client(self, request, address):
        try:
            self.finish_request(request, address)
        except (ConnectionError, TimeoutError) as exc:
            logging.debug("HTTP connection ended: %s", exc)
        except OSError:
            self.handle_error(request, address)
        finally:
            with self.lock:
                self.clients.remove(request)
            self.shutdown_request(request)

    def close(self):
        try:
            if self.session_file:
                self.session_file.unlink(missing_ok=True)
        finally:
            self.shutdown()
            self.server_close()
            with self.lock:
                clients = tuple(self.clients)
            for request in clients:
                self.shutdown_request(request)
            self.pool.shutdown(wait=False)


def number(query, key, default, maximum, minimum=1):
    value = int(query.get(key, default))
    if not minimum <= value <= maximum:
        raise ApiError("INVALID_QUERY", key, 400)
    return value


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        logging.debug("OpenLab API %s", format % args)

    def reply(self, status, body):
        data = json.dumps(
            body, allow_nan=False, ensure_ascii=False, default=lambda v: v.isoformat()
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def download(self, headers, stream):
        self.send_response(206 if "Content-Range" in headers else 200)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if isinstance(stream, bytes):
            self.wfile.write(stream)
        else:
            remaining = int(headers["Content-Length"])
            while remaining:
                block = stream.read(min(65536, remaining))
                if not block:
                    raise ConnectionError("Historical DAT shortened during download")
                self.wfile.write(block)
                remaining -= len(block)

    def authenticate(self):
        h = self.headers
        if (
            h.get_all("Host") != [self.server.authority]
            or "Origin" in h
            or any(v.lower() == "cross-site" for v in h.get_all("Sec-Fetch-Site", []))
        ):
            raise ApiError("ORIGIN_FORBIDDEN", "Loopback requests only", 403)
        auth = h.get_all("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            raise ApiError("UNAUTHORIZED", "Bearer token required", 401)
        try:
            token = token_bytes(auth[0][7:])
        except ValueError as exc:
            raise ApiError("UNAUTHORIZED", "Invalid token", 401) from exc
        if not hmac.compare_digest(token, self.server.token):
            raise ApiError("UNAUTHORIZED", "Invalid token", 401)

    def dispatch(self):
        self.authenticate()
        service = self.server.service
        path, _, raw = self.path.partition("?")
        if not path.startswith("/api/v1/"):
            raise ApiError("NOT_FOUND", "Unknown endpoint", 404)
        route = unquote(path[8:], errors="strict").split("/")
        if (
            self.command == "POST"
            and len(route) == 3
            and route[0] == "jobs"
            and route[2] in ("approve", "reject")
        ):
            raise ApiError("WRITE_FORBIDDEN", "HTTP approvals are disabled", 403)
        query = dict(parse_qsl(raw, strict_parsing=True, max_num_fields=8, errors="strict"))
        if self.command == "POST":
            received = time.monotonic()
            h = self.headers
            if "Transfer-Encoding" in h or len(h.get_all("Content-Length", [])) != 1:
                raise ApiError("INVALID_LENGTH", "One Content-Length is required", 400)
            length = int(h["Content-Length"])
            if not 0 < length <= service.config.api.max_body_bytes:
                raise ApiError("BODY_TOO_LARGE", "Invalid request size", 413)
            if h.get_content_type() != "application/json":
                raise ApiError("JSON_REQUIRED", "Expected application/json", 415)
            data = self.rfile.read(length)
            if len(data) != length:
                raise ApiError("INCOMPLETE_BODY", "Truncated request", 400)
            if route != ["jobs"] and service.channel_mode("local") not in (
                "approval_required",
                "auto_run",
            ):
                raise ApiError("WRITE_FORBIDDEN", "Hardware writes and approvals disabled", 403)
            job = json.loads(data.decode())
            if not isinstance(job, dict):
                raise ApiError("INVALID_JOB", "Expected an object", 400)
            json.dumps(job, allow_nan=False, ensure_ascii=False).encode()
            keys = h.get_all("Idempotency-Key", [])
            if keys:
                if len(keys) != 1 or job.get("idempotency_key", keys[0]) != keys[0]:
                    raise ApiError("INVALID_IDEMPOTENCY_KEY", "Conflicting idempotency keys", 400)
                job["idempotency_key"] = keys[0]
            match route:
                case ["jobs"]:
                    result = service.submit(job)
                case ["control"]:
                    return service.runtime_result(service.control(job, received))
                case ["modules", key, ("enable" | "disable" | "settings") as action]:
                    if "action" in job or "module_id" in job:
                        raise ApiError("INVALID_JOB", "Module and action are set by the URL")
                    result = service.submit(job, module_id=key, module_action=action)
                case _:
                    raise ApiError("WRITE_FORBIDDEN", "Unsupported write route", 403)
            if result["state"] in (
                "awaiting_approval",
                "approved",
                "preparing",
                "starting",
                "running",
                "paused",
                "stopping",
            ):
                self.reply(202, result)
                return None
            return result
        match route:
            case ["capabilities"]:
                return service.capabilities()[0]
            case ["status"]:
                return service.runtime_snapshot(True)
            case ["events"]:
                limit = number(query, "limit", 100, 500)
                active = query.get("active_only", "true")
                if active not in ("true", "false"):
                    raise ApiError("INVALID_QUERY", "active_only", 400)
                return service.events(active == "true", limit)
            case ["audit"]:
                return service.audit(number(query, "limit", 100, 500))
            case ["jobs", key]:
                return service.job(key)
            case ["runs"]:
                return service.runs_listing(number(query, "limit", 50, 100), query.get("cursor"))
            case ["runs", key]:
                return service.run_info(key)
            case ["runs", key, "data", "summary"]:
                return service.runs.read(
                    key, query.get("file", ""), self.headers, tail=number(query, "tail", 20, 200, 0)
                )
            case ["runs", key, "files", *parts]:
                return service.runs.read(key, "/".join(parts), self.headers, send=self.download)
        raise ApiError("NOT_FOUND", "Unknown endpoint", 404)

    def do_GET(self):
        try:
            result = self.dispatch()
            if result is not None:
                self.reply(200, result)
            return
        except ApiError as exc:
            error = exc
        except FileNotFoundError as exc:
            error = ApiError("NOT_FOUND", str(exc), 404)
        except PermissionError as exc:
            error = ApiError("FILE_FORBIDDEN", str(exc), 403)
        except (ValueError, OverflowError, RecursionError, csv.Error) as exc:
            error = ApiError("INVALID_REQUEST", str(exc), 400)
        except TimeoutError as exc:
            error = ApiError("TIMEOUT", str(exc), 503)
        except ConnectionError:
            raise
        except (OSError, sqlite3.Error) as exc:
            logging.exception("OpenLab API storage error")
            error = ApiError("STORAGE_ERROR", str(exc), 500)
        self.reply(
            error.status,
            {"error": {"code": error.code, "message": str(error), "details": error.details}},
        )

    do_POST = do_GET
