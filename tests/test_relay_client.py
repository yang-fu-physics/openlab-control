from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from collections import defaultdict
from dataclasses import replace
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import unquote

from labcontrol.api.approvals import sign_remote_approval
from labcontrol.api.planning import ApiError, digest
from labcontrol.api.relay_client import OpenLabRelayClient, RelayRedirectError
from labcontrol.api.sanitize import sanitize_dat_bytes
from labcontrol.config import load_config
from labcontrol.instruments.base import InstrumentError
from labcontrol.models import RuntimePhase, Severity
from labcontrol.runtime import RuntimeService
from tests.configuration_fixtures import ROOT, write_simulated_configuration

TOKEN = "T" * 48
SECRET = "S" * 48
BASE = "/base/agent/v1/stations/lab_1"
MODULE = "tutorial_resistance"
SEQ = "T Measure\nT End Sequence\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        path = unquote(self.path.removeprefix(BASE))
        server.requests.append((self.command, path, self.headers, body))
        status, reply = 200, {}
        if path.startswith("/commands/next?"):
            server.polling.set()
            if server.block_poll:
                server.release.wait(35)
                return
            try:
                reply = server.commands.get(timeout=0.05)
            except Empty:
                status, reply = 204, b""
        elif path.endswith("/result"):
            server.results.put((path, json.loads(body)))
        elif path == "/state":
            status = server.health
            reply = {"need_capabilities": server.need.is_set()}
            server.need.clear()
        elif server.file_replies and (self.command == "DELETE" or path.endswith("/append")):
            status, reply = server.file_replies.pop(0)
        elif path.endswith("/append"):
            server.uploading.set()
            if server.block_upload and not server.release.wait(15):
                return
            if path.endswith("/experiment.dat/append") and server.conflicts:
                status, reply = 409, server.conflicts.pop(0)
        elif path == "/oversize":
            reply = b"x" * (2 * 1024 * 1024 + 1)
        elif path.startswith("/redirect/"):
            status = int(path.split("/")[-1])
        if not isinstance(reply, bytes):
            reply = json.dumps(reply).encode()
        try:
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", server.location)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
        except ConnectionError:
            # close() aborts in-flight sockets.
            return

    do_PUT = do_POST = do_DELETE = do_GET


class RelayClientTests(unittest.TestCase):
    def server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.requests = []
        server.commands, server.results = Queue(), Queue()
        server.health = 200
        server.conflicts = []
        server.file_replies = []
        server.block_upload = server.block_poll = False
        server.need, server.polling, server.uploading, server.release = (
            Event(),
            Event(),
            Event(),
            Event(),
        )
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)
        return server

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = write_simulated_configuration(self.root)
        self.http = self.server()
        self.enterContext(patch.dict(os.environ, TEST_AGENT=TOKEN, TEST_APPROVAL=SECRET))
        self.serial = 0

    def start(self, mode="auto_run", *, module=False, raw=False, local=False):
        if module:
            shutil.copytree(ROOT / "modules" / MODULE, self.root / "modules" / MODULE)
        with self.path.open("a", encoding="utf8") as f:
            if local:
                self.enterContext(
                    patch.dict(os.environ, LOCALAPPDATA=str(self.root), HOME=str(self.root))
                )
                f.write('\n[api.local]\nmode="preflight_only"\nport=0\ntoken_env=""\n')
            f.write(
                f'\n[api.relay]\nmode="{mode}"\nstation_id="lab_1"\n'
                f'endpoint="http://127.0.0.1:{self.http.server_port}/base/"\n'
                'token_env="TEST_AGENT"\napproval_secret_env="TEST_APPROVAL"\n'
                "heartbeat_interval_seconds=0.08\nsync_interval_seconds=0.1\n"
                f"upload_rawdata={str(raw).lower()}\n"
            )
        self.runtime = RuntimeService(load_config(self.path))
        self.addCleanup(self.runtime.shutdown)
        self.runtime.start()
        self.client = self.runtime.relay_client
        if not local:
            self.assertIsNotNone(self.client, list(self.runtime.messages.queue))

    def wait_for(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertLess(time.monotonic(), deadline, [r[1] for r in self.http.requests[-8:]])
            time.sleep(0.01)

    def requests(self, suffix):
        return [r for r in self.http.requests if r[1].endswith(suffix)]

    def command(self, kind, payload=None, status=200, **fields):
        self.serial += 1
        cmd = dict(command_id=str(self.serial), kind=kind, payload=payload or {}, **fields)
        self.http.commands.put(cmd if self.serial % 2 else {"command": cmd})
        path, result = self.http.results.get(timeout=5)
        self.assertEqual(path, f"/commands/{self.serial}/result")
        self.assertEqual(result["status"], status, result)
        return result["body"]

    def test_heartbeat_refresh_warning_and_recovery(self):
        self.start(module=True)
        self.wait_for(lambda: len(self.requests("/state")) >= 3)
        caps = self.requests("/capabilities")
        self.assertEqual(len(caps), 1)
        method, _, _, raw = self.requests("/state")[0]
        state = json.loads(raw)
        self.assertEqual(method, "PUT")
        self.assertLess(len(raw), 65536)
        self.assertEqual(state["station_id"], "lab_1")
        self.assertIsNone(state["active_run_id"])
        self.assertTrue(state["status"]["online"])
        self.assertEqual(state["mode"], "auto_run")
        first = json.loads(caps[0][3])
        self.assertEqual(state["capabilities_sha256"], digest(first))
        self.assertEqual(state["static_config_sha256"], first["static_config_sha256"])
        self.assertTrue(all("address" not in r for r in first["measurement_resources"]))
        self.http.need.set()
        self.wait_for(lambda: len(self.requests("/capabilities")) == 2)
        self.runtime.enable_module(MODULE).result(8)
        self.wait_for(
            lambda: any(
                json.loads(r[3])["modules"][0]["enabled"] for r in self.requests("/capabilities")
            )
        )
        self.http.health = 503
        events = self.runtime.events
        self.wait_for(lambda: any(e.code == "RELAY_UNREACHABLE" for e in events.active_events()))
        self.http.health = 200
        self.wait_for(lambda: not any(e.source == "relay" for e in events.active_events()))
        notices = [e for e in events.recent_events(100) if e.source == "relay"]
        self.assertTrue(notices)
        self.assertTrue(all(e.severity is Severity.WARNING for e in notices))
        self.assertFalse(notices[0].active)
        for _, _, headers, data in self.http.requests:
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(headers["Content-Length"], str(len(data)))
            self.assertNotIn("Transfer-Encoding", headers)

    def test_capabilities_failure_does_not_break_state_or_recovery(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start(module=True)
        service = self.runtime.api_service
        with patch.object(service, "capabilities", side_effect=TypeError), self.assertRaises(TypeError):
            self.client._heartbeat()
        with patch.object(service, "capabilities", side_effect=ApiError("INVALID_SAVED_SETTINGS", MODULE, 500)):
            self.client._heartbeat()
        state = json.loads(self.requests("/state")[0][3])
        self.assertEqual(set(state), {"station_id", "mode", "status", "active_run_id"})
        self.assertFalse(self.requests("/capabilities"))
        self.wait_for(lambda: any(e.code == "RELAY_CAPABILITIES_UNAVAILABLE"
                                  for e in self.runtime.events.active_events()))
        with patch.object(self.client, "_request", side_effect=[(200, b"{}"), HTTPException("503")]):
            self.client._heartbeat()
        self.assertIsNone(self.client._capabilities_sha)
        self.client._heartbeat()
        self.wait_for(lambda: not any(e.source == "relay" for e in self.runtime.events.active_events()))
        self.assertEqual(len(self.requests("/capabilities")), 1)
        self.assertNotIn("RELAY_UNREACHABLE", [e.code for e in self.runtime.events.recent_events(20)])

    def test_heartbeat_failure_during_loop_shutdown(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        with (
            patch.object(self.client, "_heartbeat", side_effect=OSError("offline")),
            patch.object(self.client._stop_event, "wait", side_effect=lambda _: self.client._stop_event.set()),
            patch.object(self.runtime, "_loop") as loop,
        ):
            loop.is_running.return_value = True
            loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
            self.client._work(self.client._heartbeat, 1)
            loop.call_soon_threadsafe.assert_called_once()
            self.client._stop_event.clear()
            self.runtime._loop = None
            self.client._work(self.client._heartbeat, 1)

    def test_reject_redirects_and_bound_reads(self):
        target = self.server()
        self.http.location = f"http://127.0.0.1:{target.server_port}/stolen"
        self.start()
        for code in (302, 307):
            with self.assertRaises(RelayRedirectError):
                self.client._request("PUT", f"/redirect/{code}", 2, b"{}")
        self.assertEqual(target.requests, [])
        with self.assertRaises(HTTPException):
            self.client._request("GET", "/oversize", 2)

    def test_failed_start_closes_local_listener(self):
        from labcontrol.api.server import OpenLabLocalAPI

        opened = []

        def capture(*args):
            opened.append(OpenLabLocalAPI(*args))
            return opened[0]

        del os.environ["TEST_AGENT"]
        with patch("labcontrol.runtime.OpenLabLocalAPI", side_effect=capture):
            self.start(local=True)
        self.assertIsNone(self.runtime.local_api)
        self.assertIsNone(self.client)
        self.assertFalse(opened[0].thread.is_alive())
        self.assertFalse(opened[0].session_file.exists())
        self.assertEqual(opened[0].socket.fileno(), -1)
        self.assertTrue(
            any(
                m.kind == "startup_error" and "Relay API token" in str(m)
                for m in self.runtime.messages.queue
            )
        )

    def test_partial_start_closes_workers_before_ready(self):
        started = []
        original = Thread.start

        def start_thread(thread):
            if thread.name == "OpenLabRelayCommand":
                raise RuntimeError("Cannot create command thread")
            if thread.name.startswith("OpenLabRelay"):
                started.append(thread)
            original(thread)

        with patch.object(Thread, "start", start_thread):
            self.start(local=True)
        self.assertEqual(len(started), 2)
        self.assertFalse(any(thread.is_alive() for thread in started))
        self.assertIsNone(self.client)
        self.assertIsNone(self.runtime.local_api)

    def start_upload(self):
        self.http.block_upload = True
        self.start()
        self.command("submit_job", dict(action="run", sequence_text=SEQ, idempotency_key="a"), 202)
        self.assertTrue(self.http.uploading.wait(5))

    def test_slow_upload_does_not_block_heartbeat_or_command(self):
        self.start_upload()
        before = len(self.requests("/state"))
        started = time.monotonic()
        self.assertTrue(self.command("get_status")["online"])
        self.wait_for(lambda: len(self.requests("/state")) >= before + 3, 1.5)
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(self.http.release.wait(2))
        self.http.release.set()

    def test_shutdown_aborts_poll_and_upload(self):
        self.http.block_upload = self.http.block_poll = True
        self.start()
        self.runtime.api_service.submit(
            dict(action="run", sequence_text=SEQ, idempotency_key="a"), channel="relay"
        )
        self.assertTrue(self.http.polling.wait(3))
        self.assertTrue(self.http.uploading.wait(5))
        self.assertEqual(
            {t.name for t in self.client._threads},
            {
                "OpenLabRelayHeartbeat",
                "OpenLabRelaySync",
                "OpenLabRelayCommand",
            },
        )
        self.assertTrue(all(t.daemon and t.is_alive() for t in self.client._threads))
        times = []
        close = self.client.close

        def timed_close(timeout):
            times.append(time.monotonic())
            close(timeout)
            times.append(time.monotonic())

        with patch.object(self.client, "close", timed_close):
            started = time.monotonic()
            self.runtime.shutdown()
            self.assertLess(time.monotonic() - started, 1.5)
        self.assertLessEqual(times[1] - times[0], 0.5)
        self.assertFalse(any(t.is_alive() for t in self.client._threads))

    def test_approval_control_and_reads(self):
        self.start("approval_required", module=True)
        self.http.commands.put({"command": None})
        job = dict(sequence_text="T Wait For 30.0 secs\nT End Sequence\n")
        self.assertEqual(
            self.command("submit_job", dict(job, action="preflight"))["state"], "preflight_ok"
        )
        staged = self.command("submit_job", dict(job, action="stage"))
        self.assertEqual(staged["state"], "staged")
        self.assertFalse(Path(staged["sequence_path"]).is_absolute())
        report = self.command("submit_job", dict(job, action="run", idempotency_key="run"), 202)
        self.assertEqual(report["state"], "awaiting_approval")
        fields = dict(
            station_id="lab_1",
            job_id=report["job_id"],
            decision="approve",
            approval_fingerprint=report["approval_fingerprint"],
            nonce="n" * 24,
            expires_at=report["expires_at"],
        )
        signed = dict(fields, signature=sign_remote_approval(SECRET.encode(), **fields))
        started = self.command("remote_decide", signed, 202)
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.RUNNING)
        self.http.health = 503
        self.wait_for(lambda: any(e.source == "relay" for e in self.runtime.events.active_events()))
        self.assertEqual(self.runtime.phase, RuntimePhase.RUNNING)
        self.assertTrue(self.command("get_events", {"active_only": False})["events"])
        self.http.health = 200
        target = dict(
            action="stop",
            run_instance_id=started["run_instance_id"],
            idempotency_key="stop",
            ttl_seconds=5,
        )
        expired = self.command("control", target, 409, age_seconds=20)
        self.assertEqual(expired["error"]["code"], "CONTROL_EXPIRED")
        self.assertEqual(self.command("control", target)["phase"], "stopping")
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        self.assertEqual(self.command("get_job", {"job_id": report["job_id"]})["state"], "stopped")
        self.assertEqual(self.command("get_audit", {"limit": 1})["records"][0]["channel"], "relay")
        self.assertEqual(self.command("get_capabilities")["mode"], "approval_required")
        module = dict(module_id=MODULE, action="enable", body={"idempotency_key": "enable"})
        self.assertEqual(self.command("submit_module", module, 202)["state"], "awaiting_approval")
        self.assertEqual(self.command("unknown", status=400)["error"]["code"], "INVALID_COMMAND")
        for kind, limit in (("get_events", 501), ("get_audit", 0)):
            self.assertEqual(
                self.command(kind, {"limit": limit}, 400)["error"]["code"], "INVALID_REQUEST"
            )

    def test_queued_writes_expire_but_admitted_keys_replay(self):
        self.start(module=True)
        job = dict(action="run", sequence_text=SEQ, idempotency_key="run", ttl_seconds=30)
        module = dict(module_id=MODULE, action="enable", body=dict(idempotency_key="enable", ttl_seconds=30))
        for kind, payload in (("submit_job", job), ("submit_module", module)):
            expired = self.command(kind, payload, 409, age_seconds=60)
            self.assertEqual(expired["error"]["code"], "APPROVAL_EXPIRED")
            report = self.command(kind, payload, 202)
            self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
            replay = self.command(kind, payload, age_seconds=60)
            self.assertEqual(replay["job_id"], report["job_id"])
            self.assertEqual(replay["state"], "completed")

    def test_command_errors_are_sanitized(self):
        self.start()
        message = "failure /private/agent/log GPIB0::1::INSTR"
        for error, status, code in (
            (ApiError("FAIL", message, 422, {"context": message}), 422, "FAIL"),
            (InstrumentError(message), 409, "INSTRUMENT_ERROR"),
            (ValueError(message), 400, "INVALID_REQUEST"),
            (KeyError(message), 400, "INVALID_REQUEST"),
            (TypeError(message), 400, "INVALID_REQUEST"),
            (TimeoutError(message), 503, "TIMEOUT"),
            (OSError(message), 500, "STORAGE_ERROR"),
            (sqlite3.Error(message), 500, "STORAGE_ERROR"),
        ):
            with patch.object(self.runtime.api_service, "job", side_effect=error):
                result = self.command("get_job", {"job_id": "x"}, status)
            self.assertEqual(result["error"]["code"], code)
            self.assertNotIn("/private", str(result))
            self.assertNotIn("GPIB", str(result))

    def test_incremental_run_and_conflict_recovery(self):
        self.http.conflicts = [
            {"expected_offset": 17},
            {"error": {"code": "STALE_GENERATION", "details": {"expected_generation": 7}}},
            {"error": {"details": {"expected_offset": 0}}},
        ]
        self.start(module=True, raw=True)
        self.client.chunk_bytes = 256
        job = dict(
            action="run",
            idempotency_key="auto",
            modules={MODULE: {}},
            sequence_text="T Remark secret-note\nT Measure\nT Wait For 30.0 secs\nT End Sequence\n",
        )
        report = self.command("submit_job", job, 202)
        self.wait_for(lambda: any(".rawdata/append" in r[1] for r in self.http.requests), 10)
        paths = self.runtime.logger.paths
        directory = paths.directory

        async def write_status():
            snapshots = {
                key: replace(snapshot, message="private-status-text")
                for key, snapshot in self.runtime.instruments.latest.items()
            }
            self.runtime.logger.write_instrument_status(snapshots, force=True)

        self.runtime._submit(write_status()).result(5)
        self.assertTrue((directory / "configuration/general.toml").exists())
        for suffix in ("settings.toml", "status-at-start.json"):
            self.assertTrue((directory / f"module_settings/{MODULE}.{suffix}").exists())
        self.runtime.inject_event(
            Severity.INFO, "TEST", "private GPIB0::2::INSTR /private/secret/log"
        )
        self.wait_for(
            lambda: any(b"REDACTED" in r[3] for r in self.requests("/events.sanitized.dat/append"))
        )
        self.wait_for(
            lambda: any(
                json.loads(r[3])["active_run_id"] == directory.name for r in self.requests("/state")
            )
        )
        self.assertTrue(all(r[2]["X-EOF"] == "false" for r in self.requests("/append")))
        self.command(
            "control",
            dict(
                action="stop",
                run_instance_id=report["run_instance_id"],
                ttl_seconds=60,
                idempotency_key="stop",
            ),
        )
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        raw = next(directory.glob("rawdata/*.rawdata")).relative_to(directory).as_posix()
        expected = {
            "experiment.dat",
            "events.sanitized.dat",
            "sequence.sanitized.seq",
            "instrument_status.dat",
            "module_settings.summary.json",
            raw,
        }
        self.wait_for(
            lambda: len([r for r in self.requests("/append") if r[2]["X-EOF"] == "true"])
            >= len(expected)
        )
        attempts = self.requests("/experiment.dat/append")
        self.assertEqual([int(r[2]["X-Offset"]) for r in attempts[:4]], [0, 17, 0, 0])
        self.assertEqual([int(r[2]["X-File-Generation"]) for r in attempts[:4]], [1, 1, 7, 7])
        files = defaultdict(bytes)
        prefix = f"/runs/{directory.name}/files/"
        for method, path, h, chunk in self.requests("/append"):
            self.assertEqual(method, "POST")
            self.assertTrue(path.startswith(prefix))
            name = path.removeprefix(prefix).removesuffix("/append")
            self.assertIn(name, expected)
            self.assertEqual(h["Content-Type"], "application/octet-stream")
            self.assertEqual(h["X-Chunk-Sha256"], hashlib.sha256(chunk).hexdigest())
            self.assertLessEqual(len(chunk), 256)
            if name == "experiment.dat" and h in [a[2] for a in attempts[:3]]:
                continue
            self.assertEqual(int(h["X-File-Generation"]), 7 if name == "experiment.dat" else 1)
            self.assertEqual(int(h["X-Offset"]), len(files[name]))
            files[name] += chunk
            if h["X-EOF"] == "true":
                self.assertEqual(int(h["X-Final-Size"]), len(files[name]))
                self.assertEqual(h["X-Final-Sha256"], hashlib.sha256(files[name]).hexdigest())
            else:
                self.assertNotIn("X-Final-Size", h)
                self.assertNotIn("X-Final-Sha256", h)
        self.assertEqual(set(files), expected)
        self.assertEqual(files[raw], (directory / raw).read_bytes())
        self.assertGreater(len(files["experiment.dat"]), 256)
        self.assertEqual(
            files["experiment.dat"],
            sanitize_dat_bytes(paths.data_file.read_bytes(), project_root=self.root),
        )
        self.assertNotIn(b"secret-note", files["sequence.sanitized.seq"])
        self.assertIn(b"[REDACTED_REMARK]", files["sequence.sanitized.seq"])
        self.assertNotIn(b"GPIB", files["events.sanitized.dat"])
        self.assertNotIn(b"/private", files["events.sanitized.dat"])
        self.assertIn(b"private-status-text", paths.instrument_status_file.read_bytes())
        self.assertNotIn(b"private-status-text", files["instrument_status.dat"])
        self.assertEqual(
            json.loads(files["module_settings.summary.json"])["modules"][0]["id"], MODULE
        )
        rows = list(
            csv.reader(io.StringIO(files["instrument_status.dat"].decode().split("[Data]\n")[1]))
        )
        messages = [i for i, col in enumerate(rows[0]) if col.endswith(".Message")]
        self.assertTrue(messages and rows[1:])
        self.assertTrue(all(not row[i] for row in rows[1:] for i in messages))
        (directory / raw).unlink()
        self.wait_for(lambda: any(r[0] == "DELETE" for r in self.http.requests))
        self.assertEqual(
            [r[1].split("?")[0] for r in self.http.requests if r[0] == "DELETE"], [prefix + raw]
        )

    def test_rawdata_is_opt_in(self):
        self.start(module=True)
        logger = self.runtime.logger

        async def run():
            paths = logger.open_run("data.seq", SEQ, self.runtime.module_descriptors)
            logger.write_module_row({}, MODULE, {}, "one", raw_values=(1.0,))
            logger.close()
            return paths.directory

        directory = self.runtime._submit(run()).result(5)
        self.assertTrue(list(directory.glob("rawdata/*.rawdata")))
        self.wait_for(
            lambda: any(
                r[2]["X-EOF"] == "true" for r in self.requests("/sequence.sanitized.seq/append")
            )
        )
        self.assertFalse(any("rawdata/" in r[1] for r in self.http.requests))

    def test_active_replacement_and_raw_tombstone(self):
        self.start(module=True, raw=True)
        logger = self.runtime.logger

        async def create():
            paths = logger.open_run("data.seq", SEQ, self.runtime.module_descriptors)
            logger.write_module_row({}, MODULE, {}, "one", raw_values=(1.0,))
            return paths.directory

        async def truncate():
            logger.set_datafile("experiment.dat", "create")
            logger.write_system_row({}, "two")

        directory = self.runtime._submit(create()).result(5)
        raw = next(directory.glob("rawdata/*.rawdata")).relative_to(directory).as_posix()
        self.wait_for(lambda: self.requests(raw + "/append"))
        self.runtime._submit(truncate()).result(5)
        self.wait_for(lambda: self.requests(raw + "?generation=2"))
        self.wait_for(
            lambda: any(
                r[2]["X-File-Generation"] == "2" for r in self.requests("/experiment.dat/append")
            )
        )
        time.sleep(0.25)
        deleted = [r[1] for r in self.http.requests if r[0] == "DELETE"]
        self.assertEqual(deleted, [f"/runs/{directory.name}/files/{raw}?generation=2"])

    def test_backfill_retries_and_skips_finished_directories(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        ids = [f"20260101_000000_{i:02d}" for i in range(45)]
        runs = self.runtime.api_service.runs
        for key in ids:
            folder = runs.root / key
            folder.mkdir(parents=True)
            (folder / "sequence.seq").write_text(SEQ)
        self.http.file_replies = [(200, {})] * 20 + [(503, {})]
        with self.assertLogs(level="WARNING"):
            self.client._sync()
        self.assertEqual(self.client._backfilled_runs, set(ids[5:24]))
        self.assertEqual(self.requests("/sequence.sanitized.seq/append")[0][1],
                         f"/runs/{ids[-1]}/files/sequence.sanitized.seq/append")
        self.client._sync()
        self.assertEqual(self.client._backfilled_runs, set(ids[:24]))
        self.client._sync()
        self.assertEqual(self.client._backfilled_runs, set(ids[:25]))
        self.assertEqual({key for key, _ in self.client._uploads}, set(ids[25:]))
        self.assertEqual(len(self.requests("/sequence.sanitized.seq/append")), 46)
        with patch.object(runs, "info", wraps=runs.info) as info:
            self.client._sync()
            self.assertEqual(info.call_count, 20)
        self.assertEqual(len(self.requests("/sequence.sanitized.seq/append")), 46)

    def test_backfill_survives_unreadable_dir_and_full_failing_page(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        ids = [f"20260101_000000_{i:02d}" for i in range(45)]
        runs = self.runtime.api_service.runs
        for idx, key in enumerate(ids):
            folder = runs.root / key
            folder.mkdir(parents=True)
            (folder / "sequence.seq").write_text(SEQ)
            if 5 <= idx < 25:
                (folder / "bad.dat").write_text("not a valid dat\n")
        original_info = runs.info
        original_is_file = Path.is_file

        def flaky_info(key):
            if key == ids[4]:
                raise PermissionError("access denied")
            return original_info(key)

        def flaky_is_file(path):
            if path.parent.name == ids[3] and path.name == "sequence.seq":
                raise PermissionError("access denied")
            return original_is_file(path)

        with (
            patch.object(runs, "info", side_effect=flaky_info),
            patch.object(Path, "is_file", autospec=True, side_effect=flaky_is_file),
            self.assertLogs(level="WARNING"),
        ):
            self.client._sync()
            self.assertEqual(self.client._backfilled_runs, set())
            self.client._sync()
        self.assertEqual(self.client._backfilled_runs, set(ids[:3]))

    def test_historical_custom_logs_and_unchanged_files(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        run = self.root / "runs/20260101_000000_old"
        settings = run / "module_settings"
        settings.mkdir(parents=True)
        (settings / "demo.settings.toml").write_text("value = 1\n")
        (run / "sequence.seq").write_text(SEQ)
        (run / "old-status.dat").write_text(
            "[Header]\n; OpenLab Control Instrument Status Log\n\n[Data]\n"
            "Time,Device.Message\n1,private-status\n"
        )
        (run / "old-log.dat").write_text(
            "[Header]\n; OpenLab Control Event Log\n\n[Events]\n"
            "Code,Context,Message\nREMARK,Remark secret-note,secret-note\n"
        )
        self.client._sync()
        self.assertFalse(self.requests("/old-log.dat/append"))
        events = self.requests("/events.sanitized.dat/append")[0][3]
        self.assertIn(b"[REDACTED_REMARK]", events)
        self.assertNotIn(b"secret-note", events)
        self.assertTrue(self.requests("/old-status.dat/append")[0][3].endswith(b"1,\n"))
        self.assertTrue(self.requests("/module_settings.summary.json/append"))
        with (
            patch.object(self.client, "_view", wraps=self.client._view) as view,
            patch.object(self.client, "_upload", wraps=self.client._upload) as upload,
        ):
            self.client._sync()
            view.assert_not_called()
            upload.assert_not_called()
            (settings / "demo.settings.toml").write_text("value = 123\n")
            self.client._sync()
            view.assert_called_once()
            self.assertEqual(upload.call_args.args[1], "module_settings.summary.json")
        (run / "sequence.seq").unlink()
        self.client._sync()
        self.assertFalse(self.client._uploads)

    def test_skip_unchanged_live_files_until_close(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        logger = self.runtime.logger
        logger.open_run("sample.seq", SEQ)
        try:
            logger.write_system_row({}, "one")
            self.client._sync()
            with patch.object(self.client, "_view", wraps=self.client._view) as view:
                self.client._sync()
                view.assert_not_called()
                logger.write_system_row({}, "two")
                self.client._sync()
                view.assert_called_once()
        finally:
            logger.close()
        self.client._sync()
        chunks = self.requests("/experiment.dat/append")
        self.assertEqual([r[2]["X-EOF"] for r in chunks], ["false", "false", "true"])

    def test_upload_error_does_not_block_other_files(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        run = self.root / "runs/20260101_000000_old"
        run.mkdir(parents=True)
        (run / "sequence.seq").write_text(SEQ)
        (run / "experiment.dat").write_text("[Header]\n[Data]\nTime\n1\n")
        self.http.file_replies = [(400, {"code": "INVALID_CHUNK"})]
        with self.assertLogs(level="WARNING") as logs:
            self.client._sync()
        self.assertIn("Relay HTTP 400", str(logs.output))
        self.assertTrue(self.requests("/sequence.sanitized.seq/append"))
        self.client._sync()
        self.assertEqual(len(self.requests("/experiment.dat/append")), 2)

    def test_delete_retries_stale_generation(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        self.http.file_replies = [
            (409, {"error": {"details": {"expected_generation": 7}}}),
            (409, {"expected_generation": 7}),
        ]
        self.client._upload("test", "old.dat", 1, None, False)
        self.assertTrue(self.client._uploads["test", "old.dat"].deleted_sent)
        self.assertEqual([r[1].split("=")[-1] for r in self.http.requests], ["1", "7", "8"])

    def test_restart_append_recovers_generation_and_checksum(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        for key, code, generation, offset, retry in (
            ("stale", "STALE_GENERATION", 7, 0, 7),
            ("stale-long", "STALE_GENERATION", 7, 10, 8),
            ("shorter", "OFFSET_MISMATCH", 1, 10, 2),
            ("same", "OFFSET_MISMATCH", 1, 5, 2),
        ):
            self.http.file_replies = [
                (409, dict(code=code, expected_generation=generation, expected_offset=offset))
            ]
            if key == "same":
                self.http.file_replies.append((400, {"error": {"code": "FINAL_CHECKSUM_MISMATCH"}}))
            self.client._upload(key, "experiment.dat", 1, b"other", False)
            _, _, headers, chunk = self.requests("/append")[-1]
            self.assertEqual(headers["X-File-Generation"], str(retry))
            self.assertEqual(headers["X-Offset"], "0")
            self.assertEqual(chunk, b"other")
            self.assertEqual(headers["X-Final-Sha256"], hashlib.sha256(chunk).hexdigest())

    def test_divergent_view_and_invalid_offset(self):
        with patch.object(OpenLabRelayClient, "start"):
            self.start()
        self.http.conflicts = [{"expected_offset": 10000, "expected_generation": 3}]
        self.client._upload("test", "experiment.dat", 1, b"first", True)
        self.client._upload("test", "experiment.dat", 1, b"other", True)
        self.client._upload("test", "experiment.dat", 1, b"oth", True)
        self.client._upload("test", "experiment.dat", 1, b"other", False)
        self.assertEqual(
            [(r[2]["X-File-Generation"], r[2]["X-Offset"], r[3]) for r in self.requests("/append")],
            [
                ("1", "0", b"first"),
                ("4", "0", b"first"),
                ("5", "0", b"other"),
                ("6", "0", b"oth"),
                ("6", "3", b"er"),
            ],
        )
