from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import shutil
import socket
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

from labcontrol.api.relay_client import OpenLabRelayClient
from labcontrol.config import load_config
from labcontrol.models import RuntimePhase, Severity
from labcontrol.runtime import RuntimeService
from tests.configuration_fixtures import ROOT, write_simulated_configuration
from tools.relay_server import (
    ClientTokenConfig,
    Error,
    Handler,
    RelayServer,
    RelayServerConfig,
    load_relay_server_config,
)

AGENT = "A" * 48
CLIENT = "C" * 48
READ = "R" * 48
APPROVER = "P" * 48
SECRET = "S" * 48
LOCAL = "L" * 48
BASE = "/api/v1/stations/lab_1"
AGENT_BASE = "/agent/v1/stations/lab_1"
MODULE = "tutorial_resistance"
WAIT = "T Wait For 30.0 secs\nT End Sequence\n"


def final_headers(data):
    return {
        "X-EOF": "true",
        "X-Final-Size": str(len(data)),
        "X-Final-Sha256": hashlib.sha256(data).hexdigest(),
    }


class RelayFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = write_simulated_configuration(self.root)
        self.enterContext(
            patch.dict(os.environ, TEST_AGENT=AGENT, TEST_APPROVAL=SECRET, TEST_LOCAL=LOCAL)
        )
        self.config = RelayServerConfig(
            port=0,
            storage_dir=self.root / "relay",
            agent_tokens={"lab_1": AGENT, "lab_2": "B" * 48},
            client_tokens=(
                ClientTokenConfig(
                    "operator",
                    CLIENT,
                    ("lab_1",),
                    frozenset({"read", "stage", "preflight", "write", "control"}),
                ),
                ClientTokenConfig("reader", READ, ("*",), frozenset({"read"})),
                ClientTokenConfig("reviewer", APPROVER, ("lab_1",), frozenset({"approve"})),
            ),
            offline_threshold_seconds=0.6,
            command_timeout_seconds=6,
        )
        self.start_relay()

    def start_relay(self, **changes):
        self.relay = RelayServer(replace(self.config, **changes))
        self.addCleanup(self.relay.close)

    def start(self, mode="auto_run", *, module=False, local=False):
        if module:
            shutil.copytree(ROOT / "modules" / MODULE, self.root / "modules" / MODULE)
        with self.path.open("a", encoding="utf8") as f:
            if local:
                f.write('\n[api.local]\nmode="auto_run"\nport=0\ntoken_env="TEST_LOCAL"\n')
            f.write(
                f'\n[api.relay]\nmode="{mode}"\nstation_id="lab_1"\n'
                f'endpoint="http://127.0.0.1:{self.relay.server_port}"\n'
                'token_env="TEST_AGENT"\napproval_secret_env="TEST_APPROVAL"\n'
                "heartbeat_interval_seconds=0.06\nsync_interval_seconds=0.08\n"
            )
        self.start_runtime()

    def start_runtime(self):
        self.runtime = RuntimeService(load_config(self.path))
        self.addCleanup(self.runtime.shutdown)
        self.runtime.start()
        self.assertIsNotNone(self.runtime.relay_client, list(self.runtime.messages.queue))
        self.wait_for(lambda: self.request("/status")["online"])
        self.wait_for(lambda: self.relay.stations["lab_1"].capabilities is not None)

    def wait_for(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while not (result := predicate()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.03)
        return result

    def request(
        self,
        path,
        body=None,
        status=200,
        *,
        method=None,
        base=BASE,
        token=CLIENT,
        headers=None,
        code=None,
    ):
        fields = {"Authorization": "Bearer " + token, **(headers or {})}
        if isinstance(body, dict):
            fields["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=10)) as conn:
            conn.request(method or ("GET" if body is None else "POST"), base + path, body, fields)
            with conn.getresponse() as response:
                data = response.read()
                self.assertEqual(response.status, status, (path, data[:500]))
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                if response.getheader("Content-Type") == "application/octet-stream":
                    return data, response.headers
                result = json.loads(data) if data else None
                if code:
                    self.assertEqual(result["error"]["code"], code, result)
                return result

    def agent(self, path, *args, **kwargs):
        return self.request(path, *args, base=AGENT_BASE, token=AGENT, **kwargs)


class RelayTests(RelayFixture):
    def test_approval_execution_synced_files_and_offline_access(self):
        self.start("approval_required", module=True)
        self.runtime.relay_client.chunk_bytes = 256
        job = dict(
            action="run",
            sequence_text="T Remark private-note\nT Measure\n" + WAIT,
            modules={MODULE: {}},
        )
        report = self.request("/jobs", job, 202, headers={"Idempotency-Key": "approved"})
        self.assertEqual(report["state"], "awaiting_approval")
        key = report["job_id"]
        review_path = f"/jobs/{key}/review"
        self.request(review_path, status=403, token=READ, code="SCOPE_FORBIDDEN")
        self.request(f"/jobs/{key}", status=403, token=APPROVER, code="SCOPE_FORBIDDEN")
        review = self.request(review_path, token=APPROVER)
        for field in ("job_id", "approval_fingerprint", "sequence_bundle_sha256", "total_steps",
                      "ordered_execution_plan", "deferred_checks", "warnings", "expires_at", "state"):
            self.assertEqual(review[field], report[field])
        self.assertEqual(review["station_id"], "lab_1")
        self.assertEqual(review["action"], "run")
        self.assertNotIn("private-note", json.dumps(review))
        self.assertIn("[REDACTED_REMARK]", json.dumps(review))
        fields = dict(
            station_id="lab_1",
            job_id=key,
            decision="approve",
            approval_fingerprint=review["approval_fingerprint"],
            nonce=secrets.token_hex(16),
            expires_at=report["expires_at"],
        )
        raw = json.dumps(list(fields.values()), separators=(",", ":"), ensure_ascii=False).encode()
        signed = dict(fields, signature=hmac.digest(SECRET.encode(), raw, "sha256").hex())
        route = f"/jobs/{key}/approve"
        self.request(route, signed, 403, code="SCOPE_FORBIDDEN")
        self.request(route, dict(signed, decision="reject"), 400, token=APPROVER)
        self.request(
            route,
            dict(signed, signature="0" * 64),
            403,
            token=APPROVER,
            code="INVALID_APPROVAL_SIGNATURE",
        )
        started = self.request(route, signed, 202, token=APPROVER)
        self.request(review_path, status=409, token=APPROVER, code="APPROVAL_INVALID")
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.RUNNING)
        paths = self.runtime.logger.paths
        run = paths.directory.name
        prefix = "/runs/" + run
        self.wait_for(lambda: self.request("/status").get("run_id") == run)

        async def write_status():
            snapshots = {
                k: replace(v, message="private-status")
                for k, v in self.runtime.instruments.latest.items()
            }
            self.runtime.logger.write_instrument_status(snapshots, force=True)

        self.runtime._submit(write_status()).result(5)
        self.runtime.inject_event(Severity.INFO, "TEST", "GPIB0::2::INSTR /private/station/log")
        self.wait_for(
            lambda: any(
                e["code"] == "TEST"
                for e in self.request("/events?active_only=false&limit=20")["events"]
            )
        )
        self.assertEqual(self.request("/audit?limit=1")["records"][0]["channel"], "relay")
        self.wait_for(
            lambda: paths.data_file.read_bytes().split(b"[Data]")[-1].strip().count(b"\n") >= 1
        )
        control = dict(
            action="stop",
            run_instance_id=started["run_instance_id"],
            ttl_seconds=10,
            idempotency_key="stop",
        )
        self.request("/control", control)
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        self.assertEqual(self.request("/jobs/" + key)["state"], "stopped")
        expected = {
            "experiment.dat",
            "instrument_status.dat",
            "events.sanitized.dat",
            "sequence.sanitized.seq",
            "module_settings.summary.json",
        }

        def complete():
            runs = self.request("/runs?limit=1")["runs"]
            return runs and {f["path"] for f in runs[0]["files"] if f["eof"]} == expected

        self.wait_for(complete)
        info = self.request(prefix)
        self.assertNotIn("local_directory", info)
        self.assertEqual(info, self.request("/runs")["runs"][0])
        self.assertEqual({f["path"] for f in info["files"]}, expected)
        files = {name: self.request(prefix + "/files/" + name)[0] for name in expected}
        self.assertNotIn(b"private-note", files["sequence.sanitized.seq"])
        self.assertIn(b"[REDACTED_REMARK]", files["sequence.sanitized.seq"])
        self.assertIn(b"REDACTED", files["events.sanitized.dat"])
        self.assertNotIn(b"GPIB", files["events.sanitized.dat"])
        self.assertEqual(
            json.loads(files["module_settings.summary.json"])["modules"][0]["id"], MODULE
        )
        self.assertIn(b"private-status", paths.instrument_status_file.read_bytes())
        rows = list(
            csv.reader(io.StringIO(files["instrument_status.dat"].decode().split("[Data]\n")[1]))
        )
        messages = [i for i, k in enumerate(rows[0]) if k.endswith(".Message")]
        self.assertTrue(messages and rows[1:])
        self.assertTrue(all(not row[i] for row in rows[1:] for i in messages))
        summary_path = prefix + "/data/summary?file=experiment.dat&tail=1"
        summary = self.request(summary_path)
        data = files["experiment.dat"]
        self.assertEqual(summary["committed_bytes"], len(data))
        self.assertGreaterEqual(summary["committed_rows"], 1)
        self.assertEqual(len(summary["tail"][0]), len(summary["columns"]))
        download = prefix + "/files/experiment.dat"
        chunk, headers = self.request(
            download, status=206, headers={"Range": "bytes=2-11", "If-Range": summary["etag"]}
        )
        self.assertEqual(chunk, data[2:12])
        self.assertEqual(headers["Content-Range"], f"bytes 2-11/{len(data)}")
        self.assertEqual(headers["ETag"], summary["etag"])
        self.assertEqual(headers["X-File-Generation"], str(summary["generation"]))
        self.assertEqual(headers["X-Committed-Bytes"], str(len(data)))
        self.assertEqual(headers["Accept-Ranges"], "bytes")

        caps = self.request("/capabilities")
        self.runtime.shutdown()
        self.wait_for(lambda: not self.request("/status")["online"])
        self.assertFalse(self.request("", base="/api/v1/stations")["stations"][0]["online"])
        self.assertEqual(self.request("/capabilities"), caps)
        self.assertEqual(self.request("/runs")["runs"], [info])
        self.assertEqual(self.request(prefix), info)
        self.assertEqual(self.request(summary_path), summary)
        self.assertEqual(self.request(download)[0], data)
        before = time.monotonic()
        for path, body in (
            ("/jobs", job),
            ("/control", control),
            ("/modules/demo/enable", {}),
            (route, signed),
            ("/events", None),
            ("/audit", None),
            ("/jobs/" + key, None),
        ):
            self.request(
                path, body, 503, token=APPROVER if path == route else CLIENT, code="STATION_OFFLINE"
            )
        self.assertLess(time.monotonic() - before, 2)
        self.assertEqual(self.agent("/commands/next?wait=0", status=204), None)

    def test_corrupt_disabled_settings_do_not_block_stop(self):
        self.start(module=True)
        report = self.request("/jobs", dict(action="run", sequence_text=WAIT, idempotency_key="run"), 202)
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.RUNNING)
        cfg = self.runtime.config
        path = cfg.resolve_project_path(cfg.modules.data_directory) / MODULE / "settings.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        station = self.relay.stations["lab_1"]
        for bad in ("bad = [", "last_calibration = 2026-05-01\n"):
            path.write_text(bad)
            self.wait_for(lambda: "capabilities_sha256" not in station.state)
            time.sleep(self.config.offline_threshold_seconds)
            status = self.request("/status")
            self.assertTrue(status["online"])
            self.assertEqual(status["run_instance_id"], report["run_instance_id"])
            path.unlink()
            self.wait_for(lambda: "capabilities_sha256" in station.state)
        path.write_text("last_calibration = 2026-05-01\n")
        self.wait_for(lambda: "capabilities_sha256" not in station.state)
        status = self.request("/status")
        self.request("/control", dict(action="stop", run_instance_id=status["run_instance_id"],
                                      ttl_seconds=5, idempotency_key="stop"))
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        path.unlink()
        self.wait_for(lambda: "capabilities_sha256" in station.state)

    def test_oversized_approval_review_returns_413(self):
        self.start("approval_required")
        seq_dir = self.root / "sequences"
        seq_dir.mkdir(exist_ok=True)
        body = "T Set Temperature 300.000 K at 5.000 K/min\n" * 4000 + "T End Sequence\n"
        lines = []
        for idx in range(7):
            (seq_dir / f"big_{idx}.seq").write_text(body, encoding="utf8")
            lines.append(f"T Call Sequence sequences/big_{idx}.seq")
        lines.append("T End Sequence")
        report = self.request(
            "/jobs",
            dict(action="run", sequence_text="\n".join(lines), idempotency_key="oversize-review"),
            202,
        )
        self.request(
            f"/jobs/{report['job_id']}/review",
            status=413,
            token=APPROVER,
            code="REVIEW_TOO_LARGE",
        )

    def test_auto_control_and_recovery(self):
        self.start()
        job = dict(action="run", sequence_text=WAIT, idempotency_key="auto")
        report = self.request("/jobs", job, 202)
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.RUNNING)
        for action, phase in (("pause", "paused"), ("resume", "running"), ("stop", "stopping")):
            body = dict(
                action=action,
                run_instance_id=report["run_instance_id"],
                job_id=report["job_id"],
                ttl_seconds=5,
            )
            self.assertEqual(
                self.request("/control", body, headers={"Idempotency-Key": action})["phase"], phase
            )
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        service = self.runtime.api_service

        async def interrupt(review):
            service.approvals.change(review, "dispatched")
            self.runtime._end_sequence()

        retry = dict(job, idempotency_key="interrupted")
        with patch.object(service, "_execute", interrupt):
            report = self.request("/jobs", retry, 202)
            self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        self.runtime.shutdown()
        self.wait_for(lambda: not self.request("/status")["online"])
        self.start_runtime()
        self.assertEqual(self.request("/jobs/" + report["job_id"])["state"], "result_unknown")
        self.request("/jobs", retry, 409, code="COMMAND_RESULT_UNKNOWN")

    def test_authorization_and_capability_digest(self):
        for base, route in ((BASE, "/status"), (AGENT_BASE, "/commands/next")):
            for auth in ("", "Bearer " + "Z" * 32, "Bearer é"):
                self.request(
                    route,
                    status=401,
                    base=base,
                    headers={"Authorization": auth},
                    code="UNAUTHORIZED",
                )
            self.request(
                route,
                status=403,
                base=base.replace("lab_1", "lab_2"),
                token=AGENT if base == AGENT_BASE else CLIENT,
                code="STATION_FORBIDDEN",
            )
        self.request("/status", status=401, token=AGENT)
        self.request("/commands/next", status=401, token=CLIENT, base=AGENT_BASE)
        self.assertEqual(len(self.request("", base="/api/v1/stations", token=READ)["stations"]), 2)
        self.assertEqual(len(self.request("", base="/api/v1/stations")["stations"]), 1)
        self.request("/capabilities", status=503, code="STATION_OFFLINE")
        caps = {"mode": "auto_run", "test": "测量"}
        sha = hashlib.sha256(
            json.dumps(caps, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        state = dict(status={}, capabilities_sha256=sha)
        self.assertTrue(self.agent("/state", state, method="PUT")["need_capabilities"])
        self.agent("/capabilities", caps, method="PUT")
        self.assertFalse(self.agent("/state", state, method="PUT")["need_capabilities"])
        self.assertEqual(self.request("/capabilities"), caps)
        for action in ("run", "stage", "preflight"):
            self.request("/jobs", dict(action=action), 403, token=READ, code="SCOPE_FORBIDDEN")
        for path in ("/modules/demo/settings", "/control", "/jobs/key/approve"):
            self.request(path, {}, 403, token=READ, code="SCOPE_FORBIDDEN")
        self.request("/status", status=403, token=APPROVER, code="SCOPE_FORBIDDEN")
        self.request(
            "/jobs",
            dict(action="stage", idempotency_key="a"),
            400,
            headers={"Idempotency-Key": "b"},
            code="INVALID_IDEMPOTENCY_KEY",
        )
        self.request(
            "/jobs", {}, 400, headers={"Transfer-Encoding": "chunked"}, code="INVALID_LENGTH"
        )
        self.request("/jobs", {}, 413, headers={"Content-Length": "1048577"}, code="BODY_TOO_LARGE")

    def test_mode_switch_waits_for_new_capabilities(self):
        old = {"mode": "approval_required"}
        new = {"mode": "auto_run"}
        self.agent("/capabilities", old, method="PUT")
        sha = hashlib.sha256(b'{"mode":"auto_run"}').hexdigest()
        state = dict(status={}, mode="auto_run", capabilities_sha256=sha)
        self.assertTrue(self.agent("/state", state, method="PUT")["need_capabilities"])
        self.request("/capabilities", status=503, code="CAPABILITIES_STALE")
        self.agent("/state", dict(status={}), method="PUT")
        self.request("/capabilities", status=503, code="CAPABILITIES_STALE")
        self.wait_for(lambda: not self.request("/status")["online"])
        self.assertEqual(self.request("/capabilities"), old)
        self.agent("/state", state, method="PUT")
        self.agent("/capabilities", new, method="PUT")
        self.assertEqual(self.request("/capabilities"), new)

    def append(self, path, data, generation=1, offset=0, status=200, code=None, **headers):
        fields = {
            "X-File-Generation": str(generation),
            "X-Offset": str(offset),
            "X-Chunk-Sha256": hashlib.sha256(data).hexdigest(),
            "X-EOF": "false",
            **headers,
        }
        return self.agent(path + "/append", data, status, headers=fields, code=code)

    def test_append_reads_prefix_only_once_after_restart(self):
        path = "/runs/run/files/x.dat"
        data = b""
        original_open = Path.open

        def track_reads(path, mode):
            stream = original_open(path, mode)
            stream.read = Mock(wraps=stream.read)
            reads.append(stream.read)
            return stream

        for restart in (False, True):
            if restart:
                self.relay.close()
                self.start_relay()
            reads = []
            with patch.object(Path, "open", track_reads):
                for chunk in (b"a", b"bb", b"ccc"):
                    self.append(path, chunk, offset=len(data))
                    data += chunk
                self.append(
                    path, b"x", 1, len(data), 400, "FINAL_CHECKSUM_MISMATCH", **final_headers(data)
                )
                if restart:
                    self.append(path, b"!", offset=len(data), **final_headers(data + b"!"))
                self.assertEqual(sum(read.call_count for read in reads), int(restart))
        self.assertFalse(self.relay.storage.digests)
        self.assertEqual(self.request(path)[0], data + b"!")

    def test_resume_untagged_generation_after_upgrade(self):
        path = "/runs/run/files/x.dat"
        self.append(path, b"old", generation=3)
        self.relay.close()
        folder = self.config.storage_dir / "files/lab_1/run"
        (folder / "x.dat.g3").rename(folder / "x.dat")
        self.start_relay()
        self.append(path, b"!", 3, 3, **final_headers(b"old!"))
        data, headers = self.request(path)
        self.assertEqual((data, headers["ETag"]), (b"old!", '"g3"'))

    def test_restarted_client_confirms_finalized_file_without_rewriting(self):
        self.start()
        path = "/runs/run/files/x.dat"
        data = b"abcdefghi"
        service = self.runtime.api_service
        OpenLabRelayClient(service, chunk_bytes=3)._upload("run", "x.dat", 1, data, False)

        restarted = OpenLabRelayClient(service, chunk_bytes=3)
        with patch.object(restarted, "_request", wraps=restarted._request) as send:
            restarted._upload("run", "x.dat", 1, data, False)
        self.assertEqual([call.args[3] for call in send.call_args_list], [data[:3], b""])
        state = restarted._uploads["run", "x.dat"]
        self.assertEqual((state.generation, state.offset, state.eof_sent), (1, len(data), True))
        body, headers = self.request(path)
        self.assertEqual((body, headers["ETag"]), (data, '"g1"'))

        changed = b"abcdefgHi"
        OpenLabRelayClient(service, chunk_bytes=3)._upload("run", "x.dat", 1, changed, False)
        body, headers = self.request(path)
        self.assertEqual((body, headers["ETag"]), (changed, '"g2"'))

    def test_final_generation_only_accepts_matching_confirmation(self):
        path = "/runs/run/files/x.dat"
        final = final_headers(b"abc")
        self.append(path, b"abc", **final)
        self.assertTrue(self.append(path, b"", offset=3, **final)["eof"])
        result = self.append(path, b"", 1, 2, 409, "OFFSET_MISMATCH", **final)
        self.assertEqual((result["expected_generation"], result["expected_offset"]), (1, 3))
        for chunk, offset, fields in (
            (b"d", 3, final_headers(b"abcd")),
            (b"", 3, {}),
            (b"", 4, final),
            (b"", 3, {**final, "X-Final-Size": "4"}),
            (b"", 3, final_headers(b"xyz")),
        ):
            result = self.append(path, chunk, 1, offset, 409, "STALE_GENERATION", **fields)
            self.assertEqual((result["expected_generation"], result["expected_offset"]), (2, 0))
        self.assertEqual(self.request(path)[0], b"abc")

    def test_active_download_cap_and_resume(self):
        path = "/runs/run/files/x.dat"
        block = b"x" * 1048576
        self.append(path, block)
        self.append(path, b"end", offset=len(block))
        data, headers = self.request(path, status=206)
        self.assertEqual(data, block)
        self.assertEqual(headers["Content-Range"], "bytes 0-1048575/1048579")
        self.assertEqual(headers["X-Next-Offset"], "1048576")
        resume = {"Range": "bytes=1048576-", "If-Range": headers["ETag"]}
        self.assertEqual(self.request(path, status=206, headers=resume)[0], b"end")

    def test_slow_finalized_download_does_not_block_replacement(self):
        path = "/runs/run/files/x.dat"
        data = b"x" * 131072
        self.append(path, data, **final_headers(data))
        paused, resume = threading.Event(), threading.Event()
        end_headers = Handler.end_headers

        def pause_download(handler):
            end_headers(handler)
            if handler.command == "GET":
                paused.set()
                resume.wait(5)

        with patch.object(Handler, "end_headers", pause_download), ThreadPoolExecutor(2) as pool:
            download = pool.submit(self.request, path)
            try:
                self.assertTrue(paused.wait(2))
                pool.submit(self.append, path, b"new", 2).result(2)
            finally:
                resume.set()
            body, headers = download.result(2)
        self.assertEqual((body, headers["ETag"]), (data, '"g1"'))
        self.assertEqual(self.request(path)[0], b"new")

    def test_failed_commit_preserves_generation_on_replace_and_delete(self):
        path = "/runs/run/files/x.dat"
        self.append(path, b"old", **final_headers(b"old"))
        connect = sqlite3.connect

        def deny_commit(database):
            db = connect(database)
            db.set_authorizer(
                lambda action, arg, *_: sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT"
                else sqlite3.SQLITE_OK
            )
            return db

        with (
            patch("tools.relay_server.sqlite3.connect", deny_commit),
            self.assertLogs(level="ERROR"),
        ):
            self.append(path, b"new", 2, status=500, code="STORAGE_ERROR")
            self.agent(path + "?generation=1", method="DELETE", status=500, code="STORAGE_ERROR")
        body, headers = self.request(path)
        self.assertEqual((body, headers["ETag"]), (b"old", '"g1"'))

    def test_generation_file_rejects_hard_links(self):
        folder = self.config.storage_dir / "files/lab_1/run"
        folder.mkdir(parents=True)
        target = self.root / "target"
        target.write_bytes(b"original")
        (folder / "x.dat.g1").hardlink_to(target)
        self.append("/runs/run/files/x.dat", b"bad", status=403, code="FILE_FORBIDDEN")
        self.assertEqual(target.read_bytes(), b"original")

    def test_generations_tombstone_restart_and_ranges(self):
        path = "/runs/run/files/rawdata/x.rawdata"
        self.append(
            path, b"a", status=400, code="INVALID_CHUNK_SHA256", **{"X-Chunk-Sha256": "0" * 64}
        )
        self.append(path, b"abc")
        for gen, offset, expected in ((1, 0, 3), (2, 1, 0)):
            conflict = self.append(path, b"d", gen, offset, 409, "OFFSET_MISMATCH")
            self.assertEqual(conflict["expected_offset"], expected)
            self.assertEqual(
                conflict["error"]["details"],
                dict(expected_generation=gen, expected_offset=expected),
            )
        self.append(path, b"def", 1, 3, 400, "FINAL_CHECKSUM_MISMATCH", **{"X-EOF": "true"})
        self.append(
            path,
            b"xyz",
            2,
            0,
            400,
            "FINAL_CHECKSUM_MISMATCH",
            **{"X-EOF": "true", "X-Final-Size": "3", "X-Final-Sha256": "0" * 64},
        )
        self.assertEqual(self.request(path)[0], b"abc")
        self.append(path, b"xyz", 2)
        self.assertEqual(self.request(path, status=206, headers={"Range": "bytes=-2"})[0], b"yz")
        self.request(path, status=416, headers={"Range": "bytes=3-"})
        for key in ("If-Range", "If-Match"):
            self.request(
                path,
                status=412,
                headers={"Range": "bytes=0-", key: '"g1"'},
                code="STALE_GENERATION",
            )
        self.agent(path + "?generation=1", status=409, method="DELETE", code="STALE_GENERATION")
        self.assertTrue(self.agent(path + "?generation=2", method="DELETE")["deleted"])
        folder = self.config.storage_dir / "files/lab_1/run/rawdata"
        self.assertFalse(list(folder.glob("x.rawdata*")))
        self.assertFalse(self.relay.storage.digests)
        self.relay.close()
        self.start_relay()
        self.request(path, status=404)
        self.assertEqual(self.request("/runs")["runs"], [])
        for gen in (1, 2):
            conflict = self.append(path, b"bad", gen, 0, 409, "STALE_GENERATION")
            self.assertEqual(conflict["expected_generation"], gen + 1)
            self.assertEqual(conflict["expected_offset"], 0)
        self.append(path, b"fresh", 3)
        self.assertEqual(self.request(path)[0], b"fresh")

    def test_summary_checks_generation_and_incomplete_multiline_rows(self):
        path = "/runs/a/files/x.dat"
        summary = "/runs/a/data/summary?file=x.dat"
        data = b'[Header]\n[Data]\na,b\n1,2\n"three\nfour'
        self.append(path, data)
        for field in ("If-Range", "If-Match"):
            self.request(summary, status=412, code="STALE_GENERATION", headers={field: '"g2"'})
        result = self.request(summary, headers={"If-Match": '"g1"'})
        self.assertEqual(result["tail"], [["1", "2"]])
        self.assertEqual(result["committed_rows"], 1)
        self.append(path, b'",5\n', offset=len(data))
        self.assertEqual(self.request(summary)["tail"][-1], ["three\nfour", "5"])
        self.append(path, data, 2, **final_headers(data))
        self.request(summary, status=400, code="INVALID_REQUEST")
        self.append(path, b'[Header]\n[Data]\na,b\n"bad"x,2\n', 3)
        self.request(summary, status=400, code="INVALID_REQUEST")

    def test_dat_policy_and_cursor(self):
        for bad in (
            "../x.dat",
            "%2e%2e/x.dat",
            "/x.dat",
            "c%3A/x.dat",
            "CON.dat",
            "aux/x.dat",
            "x.toml",
            "a%5Cb.dat",
        ):
            self.append("/runs/a/files/" + bad, b"x", status=403, code="FILE_FORBIDDEN")
        self.request("/runs/unknown", status=404, code="RUN_NOT_FOUND")
        raw = b'[Header]\nunit\n[Data]\na,b\n"two\nlines",2\n3,4\n5'
        for key in ("a", "b"):
            self.append(f"/runs/{key}/files/x.dat", raw)
        page = self.request("/runs?limit=1")
        self.assertEqual(page["next_cursor"], "b")
        self.assertEqual(self.request("/runs?cursor=b")["runs"][0]["run_id"], "a")
        path = "/runs/a/data/summary?file="
        result = self.request(path + "x.dat")
        self.assertEqual(result["tail"], [["two\nlines", "2"], ["3", "4"]])
        self.assertEqual(result["committed_rows"], 2)
        self.assertEqual(self.request(path + "x.dat&tail=0")["tail"], [])
        self.request(path + "x.dat&tail=201", status=400)
        self.request(path + "x.seq", status=403, code="FILE_FORBIDDEN")
        self.append("/runs/a/files/x.dat", raw + b"\xff\n", 2)
        self.request(path + "x.dat", status=400)
        self.append("/runs/a/files/x.dat", raw + b"a" * 65536 + b"\n", 3)
        self.request(path + "x.dat", status=422, code="ROW_TOO_LONG")

    def test_concurrent_append_has_one_winner_and_survives_restart(self):
        path = "/runs/a/files/x.dat"
        self.append(path, b"first")
        fields = {"X-File-Generation": "1", "X-Offset": "5", "X-EOF": "false"}

        def append(data):
            headers = {
                **fields,
                "X-Chunk-Sha256": hashlib.sha256(data).hexdigest(),
                "Authorization": "Bearer " + AGENT,
            }
            with closing(HTTPConnection(*self.relay.server_address, timeout=5)) as conn:
                conn.request("POST", AGENT_BASE + path + "/append", data, headers)
                with conn.getresponse() as response:
                    return response.status, json.loads(response.read()), data

        with ThreadPoolExecutor(2) as pool:
            winner, loser = sorted(pool.map(append, (b"one", b"two")), key=lambda r: r[0])
        self.assertEqual(winner[0], 200)
        self.assertEqual(loser[0], 409)
        self.assertEqual(loser[1]["expected_offset"], 8)
        self.relay.close()
        self.start_relay()
        self.assertEqual(self.request(path)[0], b"first" + winner[2])
        self.assertEqual(self.request("/runs/a")["files"][0]["committed_bytes"], 8)

    def test_heartbeat_gap_cancels_queued_write(self):
        self.agent("/state", dict(status={}), method="PUT")
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(
                self.request, "/jobs", dict(action="run"), 503, code="STATION_OFFLINE"
            )
            self.wait_for(lambda: self.relay.stations["lab_1"].commands)
            waiting.result(2)
        self.agent("/state", dict(status={}), method="PUT")
        self.agent("/commands/next?wait=0", status=204)

    def test_new_poll_retires_previous_poll_while_online(self):
        self.agent("/state", dict(status={}), method="PUT")
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.agent, "/commands/next?wait=10", status=204)
            self.wait_for(lambda: self.relay.stations["lab_1"].poll_epoch == 1, timeout=1)
            second = pool.submit(self.agent, "/commands/next?wait=10")
            self.assertIsNone(first.result(1))
            self.assertTrue(self.request("/status")["online"])
            waiting = pool.submit(self.request, "/jobs/demo")
            command = second.result(1)["command"]
            self.assertEqual(command["payload"], {"job_id": "demo"})
            self.agent("/commands/" + command["command_id"] + "/result", dict(status=200, body={}))
            self.assertEqual(waiting.result(1), {})

    def test_station_long_polls_leave_room_for_heartbeat_and_result(self):
        self.relay.close()
        tokens = {"lab_1": AGENT} | {f"lab_{i}": secrets.token_hex(24) for i in range(2, 33)}
        self.start_relay(agent_tokens=tokens, offline_threshold_seconds=30)
        stations = self.relay.stations.values()
        with ThreadPoolExecutor(33) as pool:
            polls = {
                sid: pool.submit(
                    self.request,
                    "/commands/next?wait=8",
                    base=f"/agent/v1/stations/{sid}",
                    token=token,
                    status=200 if sid == "lab_1" else 204,
                )
                for sid, token in tokens.items()
            }
            try:
                self.wait_for(lambda: all(s.poll_epoch for s in stations), timeout=3)
                start = time.monotonic()
                self.assertTrue(self.agent("/state", dict(status={}), method="PUT")["ok"])
                waiting = pool.submit(self.request, "/events")
                key = polls["lab_1"].result(1)["command"]["command_id"]
                self.agent(f"/commands/{key}/result", dict(status=200, body={"events": []}))
                self.assertEqual(waiting.result(1), {"events": []})
                self.assertLess(time.monotonic() - start, 2)
            finally:
                for station in stations:
                    with station.condition:
                        station.cancel()
            for poll in polls.values():
                poll.result(2)

    def test_forward_saturation_leaves_room_for_agent(self):
        self.relay.close()
        self.start_relay(offline_threshold_seconds=30)
        self.agent("/state", dict(status={}), method="PUT")
        with ThreadPoolExecutor(16) as pool:
            waiting = [pool.submit(self.request, "/events") for _ in range(16)]
            self.wait_for(lambda: len(self.relay.stations["lab_1"].commands) == 16, timeout=3)
            start = time.monotonic()
            self.request("/control", {}, 503, code="SERVER_BUSY")
            self.assertTrue(self.agent("/state", dict(status={}), method="PUT")["ok"])
            for _ in waiting:
                key = self.agent("/commands/next")["command"]["command_id"]
                self.agent(f"/commands/{key}/result", dict(status=200, body={"events": []}))
            for future in waiting:
                self.assertEqual(future.result(1), {"events": []})
            self.assertLess(time.monotonic() - start, 2)

    def test_overload_skips_tls_handshake_and_handles_disconnected_tcp(self):
        tls = Mock(spec=ssl.SSLSocket)
        tcp = Mock(spec=socket.socket)
        tcp.sendall.side_effect = OSError("disconnected")
        with patch.object(self.relay, "clients", set(range(self.relay.max_clients))):
            self.relay.process_request(tls, None)
            self.relay.process_request(tcp, None)
        tls.sendall.assert_not_called()
        tls.close.assert_called_once()
        self.assertIn(b"503 Service Unavailable", tcp.sendall.call_args.args[0])
        tcp.close.assert_called_once()

    def test_disconnected_windows_client_still_detaches(self):
        request = Mock(spec=socket.socket)
        request.shutdown.side_effect = OSError("not connected")
        with (
            patch.object(self.relay, "clients", {request}),
            patch("tools.relay_server.os") as platform,
            patch("tools.relay_server.socket.close") as close,
        ):
            platform.name = "nt"
            self.relay.close()
        request.detach.assert_called_once()
        close.assert_called_once_with(request.detach.return_value)

    def test_early_denial_handles_disconnect_without_raw_tls_shutdown(self):
        for kind in (ssl.SSLSocket, socket.socket):
            handler = Mock(command="PUT", server=self.relay, connection=Mock(spec=kind))
            handler.dispatch.side_effect = Error(401, "UNAUTHORIZED", "Denied")
            handler.connection.shutdown.side_effect = OSError("not connected")
            handler.rfile.read1.side_effect = OSError("disconnected")
            Handler.do_GET(handler)
            if kind is ssl.SSLSocket:
                handler.connection.shutdown.assert_not_called()
                handler.rfile.read1.assert_called_once()
            else:
                handler.connection.shutdown.assert_called_once_with(socket.SHUT_WR)

    def test_timeout_drops_command_and_shutdown_wakes_waiters(self):
        self.relay.close()
        self.start_relay(command_timeout_seconds=0.1)
        self.agent("/state", dict(status={}), method="PUT")
        self.request("/control", {}, 504, code="GATEWAY_TIMEOUT")
        self.agent("/commands/next?wait=0", status=204)
        self.relay.close()
        self.start_relay(command_timeout_seconds=30, offline_threshold_seconds=30)
        self.agent("/state", dict(status={}), method="PUT")
        with ThreadPoolExecutor(2) as pool, socket.create_connection(
            self.relay.server_address
        ) as partial:
            partial.sendall(b"GET /")
            queued = pool.submit(self.request, "/control", {}, 503, code="STATION_OFFLINE")
            self.wait_for(lambda: self.relay.stations["lab_1"].commands)
            poll = pool.submit(
                self.request,
                "/commands/next?wait=30",
                status=204,
                token="B" * 48,
                base=AGENT_BASE.replace("lab_1", "lab_2"),
            )
            self.wait_for(lambda: len(self.relay.clients) == 3)
            start = time.monotonic()
            self.relay.close()
            self.assertLess(time.monotonic() - start, 2)
            for future in (queued, poll):
                try:
                    future.result(2)
                except ConnectionError as exc:
                    self.assertTrue(self.relay.stations["lab_1"].closing, exc)
            self.assertFalse(self.relay.clients)

    def test_config(self):
        with self.assertRaisesRegex(ValueError, "Configure TLS to bind a non-loopback host"):
            RelayServerConfig(host="0.0.0.0")
        RelayServerConfig(host="0.0.0.0", tls_cert="cert.pem", tls_key="key.pem")
        (self.root / "key").write_text(READ, encoding="ascii")
        for suffix, raw in (
            (
                "toml",
                '[agent_tokens.lab_1]\ntoken_env="TEST_AGENT"\n'
                '[[client_tokens]]\nname="reader"\ntoken_file="key"\nstations=["*"]\nscopes=["read"]',
            ),
            (
                "json",
                json.dumps(
                    dict(
                        agent_tokens=dict(lab_1=AGENT),
                        client_tokens=[
                            dict(name="reader", token=READ, stations=["*"], scopes=["read"])
                        ],
                    )
                ),
            ),
        ):
            path = self.root / ("server." + suffix)
            path.write_text(raw, encoding="utf8")
            config = load_relay_server_config(path)
            self.assertEqual(config.agent_tokens["lab_1"], AGENT)
            self.assertEqual(config.client_tokens[0].token, READ)
        for station, token in (
            ("bad/id", AGENT),
            ("lab", "short"),
            ("lab", " " * 40),
            ("lab", "é" * 40),
        ):
            with self.assertRaises(ValueError):
                RelayServerConfig(agent_tokens={station: token})
        with self.assertRaises(ValueError):
            ClientTokenConfig("x", READ, ("*",), frozenset({"admin"}))
