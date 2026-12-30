from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from labcontrol.api.approvals import sign_remote_approval
from labcontrol.api.files import load_secret
from labcontrol.api.planning import ApiError, digest
from labcontrol.api.policy import RelayConfig, parse_config
from labcontrol.api.sanitize import (
    build_events_sanitized_dat,
    build_module_settings_summary,
    build_sequence_sanitized_seq,
    resource_address_map,
    sanitize_capabilities,
    sanitize_dat_bytes,
    sanitize_events,
    sanitize_job_report,
    sanitize_review_previews,
    sanitize_run_info,
    sanitize_status,
    sanitize_text,
)
from labcontrol.config import load_config
from labcontrol.models import RunState, RuntimePhase, Severity
from labcontrol.runtime import RuntimeService
from tests.configuration_fixtures import ROOT, write_simulated_configuration

SECRET = "S" * 48
TOKEN = "T" * 48
RELAY = dict(mode="approval_required", endpoint="https://relay.example/api", station_id="lab_1")
JOB = dict(action="run", sequence_text="T Measure\nT End Sequence\n", idempotency_key="run")


class RelayConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def parse(self, **raw):
        return parse_config(raw, self.root, "runs", "module_data")

    def test_defaults_and_valid_endpoints(self):
        self.assertEqual(self.parse().relay, RelayConfig())
        for endpoint in (
            "https://example.com",
            "http://localhost:80",
            "http://127.0.0.1",
            "http://[::1]:8080/base",
        ):
            relay = self.parse(relay=dict(RELAY, endpoint=endpoint)).relay
            self.assertEqual(relay.endpoint, endpoint)
            self.assertEqual(relay.token_env, "OPENLAB_RELAY_TOKEN")
            self.assertFalse(relay.upload_raw_module_settings)

    def test_invalid_config(self):
        invalid = [
            dict(mode="enabled"),
            dict(token="x"),
            dict(approval_secret="x"),
            dict(token_env=""),
            dict(token_env="bad name"),
            dict(approval_secret_env="9_VAR"),
            dict(token_file=False),
            dict(approval_secret_file=32),
            dict(upload_rawdata=1),
            dict(upload_raw_module_settings="false"),
            dict(command_poll_timeout_seconds=20),
            dict(command_poll_wait_seconds=31),
            *(dict(station_id=s) for s in ("", "Upper", "a.b", "a" * 65, 42)),
            *(
                dict(endpoint=s)
                for s in (
                    "http://relay.example",
                    "http://127.0.0.2",
                    "http://[::1]invalid",
                    "https://",
                    "https://user:x@example.com",
                    "https://example.com/?token=x",
                    "https://example.com#frag",
                    "ftp://localhost",
                )
            ),
            *(
                {field: value}
                for field in vars(RelayConfig)
                if field.endswith("_seconds")
                for value in (0, True, -1, 301, float("nan"), float("inf"), "5")
            ),
            *(
                {field: folder + "/token"}
                for field in ("token_file", "approval_secret_file")
                for folder in (
                    "configs",
                    "runs",
                    "module_data",
                    ".openlab_api",
                    "sequences/inbox",
                    "examples",
                )
            ),
        ]
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.parse(relay={**RELAY, **options})
        with self.assertRaises(ValueError):
            self.parse(relay=[])
        with self.assertRaises(ValueError):
            self.parse(relay=RELAY, state_directory="runs/state")
        with patch.dict(os.environ, TEST_BAD="short"):
            for field in ("token_env", "approval_secret_env"):
                with self.assertRaises(ValueError):
                    self.parse(relay={**RELAY, field: "TEST_BAD"})

    def test_secret_sources(self):
        (self.root / "secret").write_bytes(SECRET.encode() + b"\r\n")
        with patch.dict(os.environ, TEST_RELAY=TOKEN):
            self.assertEqual(load_secret(self.root, "TEST_RELAY", "secret"), TOKEN.encode())
            del os.environ["TEST_RELAY"]
            self.assertEqual(load_secret(self.root, "TEST_RELAY", "secret"), SECRET.encode())
            with self.assertRaisesRegex(ValueError, "Relay approval secret"):
                load_secret(
                    self.root, "TEST_RELAY", "", required=False, label="Relay approval secret"
                )
        self.assertIsNone(load_secret(self.root, "", "", required=False))
        with self.assertRaises(ValueError):
            load_secret(self.root, "", "")


class RelayServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = write_simulated_configuration(self.root)
        self.enterContext(patch.dict(os.environ, TEST_LOCAL=TOKEN, TEST_APPROVAL=SECRET))
        # Exercise the service without contacting the placeholder relay endpoint.
        self.enterContext(patch("labcontrol.runtime.OpenLabRelayClient"))

    def config(self, local="off", relay="approval_required", secret=True):
        with self.path.open("a", encoding="utf8") as f:
            f.write(
                f'\n[api.local]\nmode="{local}"\nport=0\ntoken_env="TEST_LOCAL"\n'
                f'[api.relay]\nmode="{relay}"\nendpoint="https://relay.example"\n'
                'station_id="lab_1"\n'
            )
            if secret:
                f.write('approval_secret_env="TEST_APPROVAL"\n')
        return load_config(self.path)

    def start(self, **options):
        self.runtime = RuntimeService(self.config(**options))
        self.addCleanup(self.runtime.shutdown)
        self.runtime.start()
        self.assertIsNotNone(self.runtime.api_service, list(self.runtime.messages.queue))
        return self.runtime.api_service

    @contextmanager
    def error(self, status, code):
        with self.assertRaises(ApiError) as raised:
            yield
        self.assertEqual((raised.exception.status, raised.exception.code), (status, code))

    def signed(self, report, **changes):
        fields = dict(
            station_id="lab_1",
            job_id=report["job_id"],
            decision="approve",
            approval_fingerprint=report["approval_fingerprint"],
            nonce="a" * 24,
            expires_at=report["expires_at"],
        )
        fields.update(changes)
        return dict(fields, signature=sign_remote_approval(SECRET.encode(), **fields))

    def decide(self, payload):
        service = self.runtime.api_service
        return service.runtime_result(service.remote_decide(payload))

    def finished(self, report):
        deadline = time.monotonic() + 10
        while self.runtime.phase is not RuntimePhase.IDLE:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertIsNone(self.runtime.instruments._control_owner)
        return self.runtime.api_service.job(report["job_id"], "relay")

    def test_remark_is_private_throughout_run(self):
        service = self.start(relay="auto_run")
        runtime = self.runtime
        steps = {text: (Event(), asyncio.Event()) for text in ("secret-note", "样品编号123", "Secret")}
        execute = runtime.engine._execute_command

        async def capture_step(command, path):
            await execute(command, path)
            if command.type.value == "remark":
                runtime.logger.write_system_row({}, runtime.progress.step_path)
                entered, release = steps[command.params["text"]]
                entered.set()
                await asyncio.wait_for(release.wait(), 5)

        remarks = "T Remark secret-note\nT Remark样品编号123\nT RemarkSecret\n"
        job = dict(JOB, sequence_text=remarks + JOB["sequence_text"])
        with patch.object(runtime.engine, "_execute_command", side_effect=capture_step):
            report = service.submit(job, channel="relay")
            try:
                for text, (entered, release) in steps.items():
                    self.assertTrue(entered.wait(5))
                    self.assertIn(text, runtime.progress.message)
                    for view in (
                        service.runtime_snapshot(True, "relay"),
                        service.job(report["job_id"], "relay"),
                    ):
                        for field in ("message", "step_path"):
                            self.assertIn("[REDACTED_REMARK]", view["progress"][field])
                        self.assertNotIn(text, str(view))
                    runtime._loop.call_soon_threadsafe(release.set)
            finally:
                for _, release in steps.values():
                    runtime._loop.call_soon_threadsafe(release.set)
                result = self.finished(report)
        self.assertEqual(result["state"], "completed")
        events = service.events(False, 100, "relay")["events"]
        for text in steps:
            self.assertNotIn(text, str(events))
        for code in ("STEP_STARTED", "STEP_COMPLETED"):
            messages = [e["message"] for e in events if e["code"] == code]
            self.assertEqual(messages.count("[REDACTED_REMARK]"), len(steps))
        self.assertIn("REMARK", {e["code"] for e in events})
        paths = runtime.logger.paths
        for path, project in (
            (paths.event_file, build_events_sanitized_dat),
            (paths.data_file, sanitize_dat_bytes),
            (paths.sequence_snapshot, lambda raw: build_sequence_sanitized_seq(raw.decode())),
        ):
            raw = path.read_bytes()
            clean = project(raw)
            for text in steps:
                self.assertIn(text.encode(), raw)
                self.assertNotIn(text.encode(), clean)
            self.assertIn(b"[REDACTED_REMARK]", clean)

    def test_system_address_in_relay_views(self):
        service = self.start()
        address = "GPIB0::17"
        first, *others = service.config.instrument_instances
        first = replace(first, address=address, panels=tuple(
            replace(panel, display_name=address) for panel in first.panels
        ))
        service.config = replace(service.config, instrument_instances=(first, *others))
        self.runtime.events.report(Severity.INFO, "test", "MESSAGE", address)
        self.runtime.progress.message = address
        self.assertIn(address, str(service.capabilities()[0]["panels"]))
        for view in (
            service.events(False, 10, "relay"),
            service.runtime_snapshot(True, "relay"),
            service.capabilities("relay")[0],
        ):
            self.assertNotIn(address, str(view))
            self.assertIn("[REDACTED_VISA]", str(view))

    def test_relay_only_and_subsequence_privacy(self):
        service = self.start(relay="preflight_only", secret=False)
        self.assertIsNone(self.runtime.local_api)
        self.assertIsNotNone(self.runtime.logger.journal)
        self.assertIsNone(service.approvals)
        with self.assertRaises(ValueError):
            service.channel_mode("other")
        with self.error(403, "WRITE_FORBIDDEN"):
            service.submit(dict(JOB, action="preflight"))
        with self.error(403, "WRITE_FORBIDDEN"):
            service.submit(JOB, channel="relay")
        with self.error(403, "WRITE_FORBIDDEN"):
            self.decide({})
        self.assertEqual(service.capabilities("relay")[0]["mode"], "preflight_only")
        self.assertTrue(service.runtime_snapshot(True, "relay")["online"])
        self.assertEqual(service.events(True, 10, "relay"), {"events": []})
        sub = self.root / "sequences/private.seq"
        sub.parent.mkdir(exist_ok=True)
        sub.write_text("T Remark hello\nT Wait For PRIVATE_TEXT\nT End Sequence\n")
        job = dict(
            action="preflight",
            sequence_text="T Call Sequence sequences/private.seq\nT End Sequence\n",
        )
        with self.assertRaises(ApiError) as caught:
            service.submit(job, channel="relay")
        self.assertEqual(caught.exception.code, "SEQUENCE_PARSE_ERROR")
        self.assertIn("Line 2", str(caught.exception))
        self.assertNotIn("PRIVATE_TEXT", str(caught.exception))

    def test_migration_and_channel_keys(self):
        state = self.root / ".openlab_api"
        state.mkdir()
        job = dict(JOB, action="stage")
        old = dict(job_id="old", state="staged")
        with closing(sqlite3.connect(state / "journal.sqlite")) as db, db:
            db.execute(
                "CREATE TABLE stage_keys(key_sha256 TEXT PRIMARY KEY, request_sha256 TEXT NOT NULL, job_id TEXT UNIQUE NOT NULL, result TEXT)"
            )
            db.execute(
                "CREATE TABLE audit(id INTEGER PRIMARY KEY, job_id TEXT UNIQUE, created_at REAL, action TEXT, state TEXT, result TEXT)"
            )
            db.execute(
                "INSERT INTO stage_keys VALUES(?,?,?,?)",
                (digest("run"), digest(job), "old", json.dumps(old)),
            )
            db.execute("INSERT INTO audit VALUES(1,'old',0,'stage','staged',?)", (json.dumps(old),))
        service = self.start(local="preflight_only", relay="preflight_only")
        self.assertIs(self.runtime.local_api.service, service)
        self.assertEqual(service.submit(job), old)
        report = service.submit(job, channel="relay")
        self.assertNotEqual(report["job_id"], "old")
        self.assertEqual(service.submit(job, channel="relay"), report)
        self.assertTrue(report["sequence_path"].startswith("sequences/inbox/"))
        self.assertTrue((self.root / report["sequence_path"]).is_file())
        self.assertEqual([r["channel"] for r in service.audit(2)["records"]], ["relay", "local"])
        with closing(sqlite3.connect(service.db)) as db:
            pk = [r[1] for r in db.execute("PRAGMA table_info(stage_keys)") if r[5]]
            self.assertEqual(pk, ["channel", "key_sha256"])

    def test_modes_and_control(self):
        service = self.start(local="auto_run")
        report = service.submit(JOB, channel="relay")
        self.assertEqual(report["state"], "awaiting_approval")
        review = service._pending_reviews[report["job_id"]]
        self.assertFalse(review.auto)
        self.assertNotEqual(review.binding, replace(review, auto=True).binding)
        self.assertNotEqual(review.binding, replace(review, channel="local").binding)
        self.assertEqual(self.decide(self.signed(report, decision="reject"))["state"], "rejected")
        self.assertNotIn(review.job_id, service._pending_reviews)
        control = dict(
            action="resume", run_instance_id="target", ttl_seconds=60, idempotency_key="go"
        )
        with patch.multiple(
            self.runtime, phase=RuntimePhase.PAUSED, run_instance_id="target"
        ), patch.object(self.runtime.engine, "state", RunState.PAUSED), patch.object(
            self.runtime, "_resume_sequence"
        ) as resume:
            with self.error(403, "WRITE_FORBIDDEN"):
                service.runtime_result(service.control(control, time.monotonic(), channel="relay"))
            self.assertEqual(
                service.runtime_result(service.control(control, time.monotonic()))["state"],
                "completed",
            )
            resume.assert_called_once()
        self.assertEqual([r["channel"] for r in service.audit(2)["records"]], ["local", "relay"])

    def test_preflight_relay_cannot_use_local_writes(self):
        service = self.start(local="auto_run", relay="preflight_only")
        with self.error(403, "WRITE_FORBIDDEN"):
            service.submit({}, module_id="demo", module_action="enable", channel="relay")
        with self.error(403, "WRITE_FORBIDDEN"):
            service.runtime_result(
                service.control({"action": "stop"}, time.monotonic(), channel="relay")
            )

    def test_relay_auto_run_without_local_listener_or_secret(self):
        service = self.start(relay="auto_run", secret=False)
        result = service.submit(JOB, channel="relay")
        self.assertEqual(result["state"], "preparing")
        self.assertEqual(self.finished(result)["state"], "completed")
        self.assertEqual(service.submit(JOB, channel="relay")["state"], "completed")
        self.assertFalse(service._pending_reviews)

    def test_review_uses_pending_bundle_and_expires(self):
        service = self.start()
        with self.error(404, "JOB_NOT_FOUND"):
            service.approval_review("missing")
        sub = self.root / "sequences/sub.seq"
        sub.parent.mkdir(exist_ok=True)
        sub.write_text("T Remark hidden-sub\nT Measure\nT End Sequence")
        seq = "T Remark hidden-main\nT Call Sequence sequences/sub.seq\nT End Sequence"
        report = service.submit(dict(JOB, sequence_text=seq), channel="relay")
        key = report["job_id"]
        sub.write_text("T End Sequence")
        review = service.approval_review(key)
        previews = {row["title"]: row["content"] for row in review["previews"]}
        for title in ("Submitted SEQ", "sequences/sub.seq"):
            self.assertIn("[REDACTED_REMARK]", previews[title])
        self.assertIn("T Measure", previews["sequences/sub.seq"])
        self.assertEqual(review["warnings"][0]["code"], "NO_ENABLED_MODULES")
        self.assertEqual(review["expected_columns"], report["expected_columns"])
        self.assertEqual(review["scan_points"], report["scan_points"])
        self.assertEqual(json.loads(previews["Execution plan"])["ordered_execution_plan"],
                         report["ordered_execution_plan"])
        with closing(sqlite3.connect(service.db)) as db:
            self.assertNotIn("hidden-", " ".join(db.iterdump()))
        with patch("time.time", return_value=report["expires_at"]):
            with self.error(409, "APPROVAL_EXPIRED"):
                service.approval_review(key)
        self.assertNotIn(key, service._pending_reviews)
        self.assertEqual(service.job(key)["state"], "expired")

    def test_settings_review_keeps_submission_schema_and_redacts_secrets(self):
        mid = "tutorial_resistance"
        shutil.copytree(ROOT / "modules" / mid, self.root / "modules" / mid)
        service = self.start()
        values = dict(bus="GPIB0::7::INSTR", path="/home/alice/private", secret="hidden")
        schema = {"fields": [dict(name=k, type="string", sensitive=k == "secret") for k in values]}
        with patch.multiple(self.runtime.modules.records[mid], enabled=True, configurable=True,
                            settings_schema=schema, settings_state="unapplied"):
            report = service.submit(dict(settings=values, idempotency_key="settings"),
                                    module_id=mid, module_action="settings", channel="relay")
        resources = {"meter": {"id": "meter", "address": values["bus"]}}
        for upload in (False, True):
            relay = replace(service.config.api.relay, upload_raw_module_settings=upload)
            api = replace(service.config.api, relay=relay)
            with (
                patch.object(service, "config", replace(service.config, api=api)),
                patch.object(type(service.config), "resource_payload", return_value=resources),
            ):
                review = service.approval_review(report["job_id"])
            self.assertEqual((review["module_id"], review["action"]), (mid, "settings"))
            previews = {row["title"]: row["content"] for row in review["previews"]}
            row = json.loads(previews["Active modules"])[mid]
            self.assertEqual(row["settings_sha256"], digest(values))
            self.assertEqual(row["settings"], dict(bus="meter", path="[REDACTED_PATH]"))
            self.assertNotIn("hidden", json.dumps(review))

    def test_headless_review_expires(self):
        service = self.start()
        report = service.submit(dict(JOB, ttl_seconds=1), channel="relay")
        deadline = time.monotonic() + 4
        while service._pending_reviews:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        with self.error(409, "APPROVAL_EXPIRED"):
            service.approval_review(report["job_id"])
        self.assertEqual(service.job(report["job_id"], "relay")["state"], "expired")

    def test_loop_closes_while_scheduling_review_expiry(self):
        service = self.start()
        loop = self.runtime._loop
        schedule = loop.call_soon_threadsafe

        def close_on_timer(callback, *args, **kwargs):
            if callback == loop.call_later:
                raise RuntimeError("Event loop is closed")
            return schedule(callback, *args, **kwargs)

        with patch.object(loop, "call_soon_threadsafe", side_effect=close_on_timer):
            report = service.submit(JOB, channel="relay")
        self.assertEqual(report["state"], "awaiting_approval")
        self.assertEqual(service.job(report["job_id"], "relay"), report)

    def test_relay_review_cannot_expire_local_approval(self):
        service = self.start(local="approval_required")
        self.runtime.approval_ui = True
        report = service.submit(JOB)
        key = report["job_id"]
        with patch("time.time", return_value=report["expires_at"]):
            with patch.object(service, "_stored_job", side_effect=AssertionError("unexpected lookup")):
                with self.error(409, "APPROVAL_INVALID"):
                    service.approval_review(key)
                with self.error(409, "APPROVAL_INVALID"):
                    service.approval_review("missing", channel="local")
            self.assertIn(key, service._pending_reviews)
            service._resolve_review(key)
            with self.error(409, "APPROVAL_INVALID"):
                service.approval_review(key)
        self.assertEqual(service.job(key), report)

    def test_local_review_cannot_be_approved_remotely_or_over_http(self):
        service = self.start(local="approval_required")
        with self.error(403, "APPROVAL_UI_REQUIRED"):
            service.submit(JOB)
        self.runtime.approval_ui = True
        report = service.submit(JOB)
        with self.error(409, "APPROVAL_INVALID"):
            service.approval_review(report["job_id"])
        with self.error(409, "APPROVAL_INVALID"):
            self.decide(self.signed(report))
        for route in ("approve", "reject"):
            with closing(
                HTTPConnection("127.0.0.1", self.runtime.local_api.server_port, timeout=5)
            ) as conn:
                conn.request(
                    "POST",
                    f"/api/v1/jobs/{report['job_id']}/{route}",
                    headers={"Authorization": "Bearer " + TOKEN},
                )
                response = conn.getresponse()
                self.assertEqual(response.status, 403)
                self.assertEqual(json.load(response)["error"]["code"], "WRITE_FORBIDDEN")
        service.approvals.recover()
        self.assertFalse(service._pending_reviews)
        self.assertEqual(service.job(report["job_id"])["state"], "cancelled_on_restart")

    def test_no_secret(self):
        service = self.start(secret=False)
        with self.error(403, "REMOTE_APPROVAL_DISABLED"):
            self.decide({})
        with self.error(403, "APPROVAL_UI_REQUIRED"):
            service.submit(JOB, channel="relay")

    def test_approval_validation_and_execution(self):
        service = self.start()
        report = service.submit(JOB, channel="relay")
        signed = self.signed(report)
        for change in (
            dict(extra="no"),
            dict(station_id="other"),
            dict(decision="yes"),
            dict(job_id=""),
            dict(approval_fingerprint=None),
            dict(nonce="short"),
            dict(nonce=" " * 16),
            dict(nonce="a" * 129),
            dict(expires_at=True),
            dict(expires_at=float("nan")),
            dict(expires_at=float("inf")),
            dict(signature="x" * 64),
        ):
            with self.subTest(change=change), self.error(422, "INVALID_JOB"):
                self.decide({**signed, **change})
        with self.error(403, "INVALID_APPROVAL_SIGNATURE"):
            self.decide(dict(signed, decision="reject"))
        with self.error(409, "APPROVAL_FINGERPRINT_MISMATCH"):
            self.decide(self.signed(report, approval_fingerprint="different"))
        for expires_at in (time.time() - 1, report["expires_at"] + 1):
            with self.error(409, "APPROVAL_EXPIRED"):
                self.decide(self.signed(report, expires_at=expires_at))
        result = self.decide(dict(signed, signature=signed["signature"].upper()))
        self.assertEqual(result["state"], "preparing")
        self.assertTrue(result["run_instance_id"])
        self.assertFalse(service._pending_reviews)
        result = self.finished(result)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(service.audit(1)["records"][0]["channel"], "relay")
        self.assertNotIn("local_directory", service.run_info(result["run_id"], channel="relay"))
        self.assertNotIn("local_directory", service.runs_listing(5, channel="relay")["runs"][0])
        self.assertIn("local_directory", service.run_info(result["run_id"]))
        with self.error(409, "APPROVAL_INVALID"):
            self.decide(signed)

    def test_remote_approval_can_retry_busy_or_dirty_station(self):
        service = self.start()
        report = service.submit(JOB, channel="relay")
        signed = self.signed(report)
        for obj, attr, value, code in (
            (self.runtime, "phase", RuntimePhase.RUNNING, "RUNTIME_BUSY"),
            (self.runtime, "_closing", True, "RUNTIME_BUSY"),
            (self.runtime, "_in_flight_manual_ops", 1, "RUNTIME_BUSY"),
            (self.runtime.instruments, "_control_owner", "other", "RUNTIME_BUSY"),
            (self.runtime, "gui_dirty_modules", frozenset({"demo"}), "GUI_UNAPPLIED_EDITS"),
        ):
            with self.subTest(attr=attr):
                with patch.object(obj, attr, value), self.error(409, code):
                    self.decide(signed)
                self.assertIn(report["job_id"], service._pending_reviews)
                self.assertEqual(service.job(report["job_id"], "relay")["state"], "awaiting_approval")
        result = self.decide(signed)
        self.assertEqual(result["state"], "preparing")
        self.assertEqual(self.finished(result)["state"], "completed")

    def test_remote_approval_releases_lease_if_admission_fails(self):
        service = self.start()
        report = service.submit(JOB, channel="relay")
        with patch.object(service.approvals, "change", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.decide(self.signed(report))
        self.assertEqual(self.runtime.phase, RuntimePhase.IDLE)
        self.assertIsNone(self.runtime.instruments._control_owner)
        self.assertEqual(service.job(report["job_id"], "relay")["state"], "awaiting_approval")

    def test_remote_recheck_failure_is_reported_in_background(self):
        service = self.start()
        report = service.submit(JOB, channel="relay")
        error = ApiError("APPROVAL_STALE", "Changed /outside/file.seq", 409)
        with patch.object(service, "recheck", side_effect=error):
            result = self.decide(self.signed(report))
            self.assertEqual(result["state"], "preparing")
            failed = self.finished(result)
        self.assertEqual(self.runtime.progress.state, RunState.FAULTED)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["code"], "APPROVAL_STALE")
        self.assertEqual(failed["message"], "Changed [REDACTED_PATH]")

    def test_persistent_nonce_across_restart(self):
        service = self.start()
        first = service.submit(JOB, channel="relay")
        self.decide(self.signed(first, decision="reject"))
        with closing(sqlite3.connect(service.db)) as db:
            self.assertEqual(
                db.execute("SELECT nonce_sha256 FROM approval_nonces").fetchone(),
                (digest("a" * 24),),
            )
        self.runtime.shutdown()
        self.runtime = RuntimeService(load_config(self.path))
        self.addCleanup(self.runtime.shutdown)
        self.runtime.start()
        report = self.runtime.api_service.submit(dict(JOB, idempotency_key="2"), channel="relay")
        with self.error(409, "NONCE_REPLAYED"):
            self.decide(self.signed(report))
        self.assertEqual(
            self.decide(self.signed(report, nonce="b" * 16, decision="reject"))["state"], "rejected"
        )

    def test_signature_encoding(self):
        raw = '["lab_1","job","approve","α","abcdefghijklmnop",123]'.encode()
        actual = sign_remote_approval(
            SECRET.encode(),
            station_id="lab_1",
            job_id="job",
            decision="approve",
            approval_fingerprint="α",
            nonce="abcdefghijklmnop",
            expires_at=123,
        )
        self.assertEqual(actual, hmac.digest(SECRET.encode(), raw, "sha256").hex())

    def test_remote_decision_closes_review_without_rejecting_again(self):
        from PySide6.QtWidgets import QApplication, QDialog
        from labcontrol.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        self.addCleanup(app.processEvents)
        window = MainWindow(self.config())
        self.addCleanup(window.close)
        self.runtime = window.runtime
        service = self.runtime.api_service
        report = service.submit(JOB, channel="relay")
        window._drain_runtime_messages()
        (dialog,) = window.findChildren(QDialog, "apiRunReview")
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.property("apiJobId"), report["job_id"])
        entered, release = Event(), asyncio.Event()

        async def wait_for_stop(*args):
            entered.set()
            await asyncio.wait_for(release.wait(), 8)

        with (
            patch.object(service, "decide", wraps=service.decide) as decide,
            patch.object(self.runtime.engine, "_execute_commands", side_effect=wait_for_stop),
        ):
            try:
                result = self.decide(self.signed(report))
                self.assertEqual(result["state"], "preparing")
                self.assertTrue(result["run_instance_id"])
                self.assertTrue(entered.wait(5))
                self.assertEqual(result["run_instance_id"], self.runtime.instruments._control_owner)
                window._drain_runtime_messages()
                self.assertFalse(dialog.isVisible())
                decide.assert_not_called()
                stop = dict(
                    action="stop", run_instance_id=result["run_instance_id"],
                    job_id=report["job_id"], ttl_seconds=60, idempotency_key="stop",
                )
                response = service.runtime_result(
                    service.control(stop, time.monotonic(), channel="relay")
                )
                self.assertEqual(response["phase"], "stopping")
            finally:
                self.runtime._loop.call_soon_threadsafe(release.set)
            finished = self.finished(result)
            window._drain_runtime_messages()
            self.assertEqual(finished["state"], "stopped")
            self.assertIs(window.current_run_state, RunState.STOPPED)
            self.assertTrue(window.modules_action.isEnabled())
            self.assertTrue(window.run_button.isEnabled())
            self.assertFalse(window.pause_button.isEnabled())
            self.assertFalse(window.stop_button.isEnabled())


class RelayViewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.resources = {
            "meter": {"id": "meter", "address": "Custom-Bus", "identity": "DMM"},
            "spare": {"id": "spare", "address": "COM7"},
        }
        self.values = dict(resource="custom-bus", label="/home/alice/private", secret="hidden")
        self.module = dict(
            id="demo",
            active_resources=["CUSTOM-BUS"],
            failure_retained_resources=["USB0::1::INSTR"],
            saved_settings=self.values,
            last_applied_request=None,
            confirmed_settings=self.values,
        )
        self.caps = dict(
            static_config_sha256="hash",
            modules=[self.module],
            measurement_resources=list(self.resources.values()),
        )

    def test_text_addresses_and_paths(self):
        for address in (
            "GPIB0::1::INSTR",
            "tcpip0::192.168.2.1::inst0::instr",
            "ASRL9::INSTR",
            "usb0::1::2::123::INSTR",
            "PXI0::1::INSTR",
            "com123",
            "CUSTOM-bus",
        ):
            with self.subTest(address=address):
                self.assertEqual(
                    sanitize_text(address, addresses=["custom-BUS"]), "[REDACTED_VISA]"
                )
        for path in (
            r"C:\Lab\private.seq",
            r"\\host\share\file.dat",
            self.root.as_posix(),
            str(self.root / "private" / "file.txt"),
            "/outside/sensitive.seq",
            "/tmp",
            str(self.root),
            *(f"/{folder}/file" for folder in "home Users etc var tmp opt root srv mnt".split()),
        ):
            with self.subTest(path=path):
                self.assertEqual(sanitize_text(path, project_root=self.root), "[REDACTED_PATH]")
        self.assertEqual(sanitize_text("Set 5 K/min, COMPACT 3.0"), "Set 5 K/min, COMPACT 3.0")

    def test_quoted_paths_and_calls(self):
        for path in (
            r"C:\Lab Data\Project Alpha\John Smith Sample 1.dat",
            r"\\lab\sample, private notes.dat",
            "/home/user/John Smith, Sample 1.dat",
        ):
            self.assertEqual(sanitize_text(f'read "{path}" at 5 K'), 'read "[REDACTED_PATH]" at 5 K')
        seq = 'T Call Sequence "../secret.seq"\n' + r'T Call Sequence "C:\Lab\sequences\my sub.seq"'
        self.assertEqual(
            build_sequence_sanitized_seq(seq, project_root=Path(r"C:\Lab")),
            b"T Call Sequence [REDACTED_PATH]\nT Call Sequence sequences/my sub.seq\n",
        )

    def test_display_text_redaction_preserves_identifiers(self):
        text = "COM7 /tmp/secret"
        command = dict(command_id="COM7", label=text, description=text, fields=[
            dict(name="COM7", label=text, description=text, default=text),
            dict(name="count", default=12),
        ])
        caps = dict(
            self.caps,
            panels=[dict(panel_id="COM7", instrument_id="COM7", control_id="COM7",
                         display_name=text, reading=dict(key="COM7", display_name=text))],
            instrument_sequence_commands=[command],
            modules=[dict(id="COM7", template_id="COM7", version="COM7", name=text,
                          sequence_commands=[command])],
        )
        for view in (sanitize_capabilities(caps), sanitize_status(caps)):
            self.assertNotIn("/tmp/secret", str(view))
            panel = view["panels"][0]
            module = view["modules"][0]
            self.assertEqual(module["name"], "[REDACTED_VISA] [REDACTED_PATH]")
            for key in ("panel_id", "instrument_id", "control_id"):
                self.assertEqual(panel[key], "COM7")
            for key in ("id", "template_id", "version"):
                self.assertEqual(module[key], "COM7")
            for row in (module["sequence_commands"][0], view["instrument_sequence_commands"][0]):
                self.assertEqual(row["command_id"], "COM7")
                self.assertEqual(row["fields"][0]["name"], "COM7")
                self.assertEqual(row["fields"][1]["default"], 12)

    def test_command_choices_redact_like_default(self):
        field = dict(default="GPIB0::17", choices=["GPIB0::17", "safe"])
        self.module["sequence_commands"] = [dict(fields=[field])]
        caps = sanitize_capabilities(self.caps, addresses=["GPIB0::17"])
        clean = caps["modules"][0]["sequence_commands"][0]["fields"][0]
        self.assertEqual(clean["default"], "[REDACTED_VISA]")
        self.assertEqual(clean["choices"], ["[REDACTED_VISA]", "safe"])

    def test_remark_command_labels(self):
        prefixes = ("Started: ", "Completed: ", "Scan > ", "Disabled: ", "Skipped disabled command: ")
        for prefix in prefixes:
            for flag in ("", "T ", "F "):
                (event,) = sanitize_events([dict(message=f"{prefix}{flag}RemarkSecret")])
                self.assertEqual(event["message"], prefix + "[REDACTED_REMARK]")
        prose = dict(message="A Remarkable result: Remarkable precision")
        self.assertEqual(sanitize_events([prose]), [prose])

    def test_paths_preserve_units_and_adjacent_readings(self):
        for text, expected in (
            ("Rate (/s) 5 K/min", "Rate (/s) 5 K/min"),
            ("Rate (/min)", "Rate (/min)"),
            ("Read /var/log/a.log (0.5 s)", "Read [REDACTED_PATH] (0.5 s)"),
            (r"C:\Lab\a.dat 5.0 K", "[REDACTED_PATH] 5.0 K"),
            (r"C:\Test Site\personal samples.dat", "[REDACTED_PATH]"),
        ):
            with self.subTest(text=text):
                self.assertEqual(sanitize_text(text), expected)

    def test_capabilities_schema_and_opt_in(self):
        self.assertEqual(
            resource_address_map(self.resources), {"CUSTOM-BUS": "meter", "COM7": "spare"}
        )
        caps = sanitize_capabilities(self.caps)
        self.assertEqual(caps["static_config_sha256"], "hash")
        meter, spare = caps["measurement_resources"]
        self.assertNotIn("address", meter)
        self.assertEqual(meter["in_use_by"], "demo")
        self.assertIsNone(spare["in_use_by"])
        (row,) = caps["modules"]
        self.assertEqual(row["active_resources"], ["meter"])
        self.assertEqual(row["failure_retained_resources"], ["[REDACTED_VISA]"])
        for field in ("saved_settings", "confirmed_settings", "last_applied_request"):
            self.assertIsNone(row[field])
            expected = digest(self.values) if self.module[field] else None
            self.assertEqual(row[field + "_sha256"], expected)
        self.assertNotIn("hidden", json.dumps(caps))
        self.assertEqual(self.module["saved_settings"]["resource"], "custom-bus")
        self.module["settings_schema"] = {
            "fields": [
                {"name": "resource"},
                {"name": "label"},
                {"name": "secret", "sensitive": True, "default": "hidden"},
            ]
        }
        filtered = sanitize_capabilities(self.caps)["modules"][0]
        self.assertNotIn("hidden", json.dumps(filtered))
        self.assertEqual(
            filtered["confirmed_settings"], dict(resource="meter", label="[REDACTED_PATH]")
        )
        raw = sanitize_capabilities(self.caps, upload_raw_module_settings=True)
        self.assertEqual(
            raw["modules"][0]["saved_settings"],
            dict(filtered["confirmed_settings"], secret="hidden"),
        )
        self.assertNotIn("custom-bus", json.dumps(raw).lower())

    def test_review_redacts_resource_addresses_and_dict_schema_secrets(self):
        schema = {"fields": {
            "resource": {},
            "secret": dict(sensitive=True, default="hidden", choices=["hidden"]),
        }}
        self.module["settings_schema"] = schema
        filtered = sanitize_capabilities(self.caps)["modules"][0]
        self.assertEqual(filtered["settings_schema"]["fields"]["secret"], {"sensitive": True})
        self.assertEqual(filtered["saved_settings"], {"resource": "meter"})
        review = SimpleNamespace(
            settings_schemas={"demo": schema},
            previews=(
                ("Submitted SEQ", "T Set custom-bus"),
                ("sub.seq", "T Set Custom-Bus"),
                ("Execution plan", "CUSTOM-BUS"),
                ("Active modules", json.dumps({"demo": {"settings": self.values}})),
            ),
        )
        previews = sanitize_review_previews(
            review, resources=self.resources, addresses=(), project_root=self.root,
            upload_raw_module_settings=True,
        )
        for row in previews[:3]:
            self.assertIn("[REDACTED_VISA]", row["content"])
        settings = json.loads(previews[-1]["content"])["demo"]["settings"]
        self.assertEqual(settings, dict(resource="meter", label="[REDACTED_PATH]"))

    def test_status_events_reports_and_info(self):
        message = "CUSTOM-bus disconnected at /var/private/log"
        status = sanitize_status(
            dict(
                modules=[
                    dict(
                        id="demo",
                        active_resources=["Custom-bus"],
                        failure_retained_resources=["COM7"],
                    )
                ],
                progress=dict(message=message, step_path=r"C:\secret\step"),
                control_block_reason=message,
            ),
            resources=self.resources,
        )
        self.assertEqual(status["modules"][0]["failure_retained_resources"], ["spare"])
        self.assertEqual(status["modules"][0]["active_resources"], ["meter"])
        self.assertEqual(status["progress"]["step_path"], "[REDACTED_PATH]")
        self.assertEqual(status["progress"]["message"], status["control_block_reason"])
        self.assertEqual(
            status["control_block_reason"], "[REDACTED_VISA] disconnected at [REDACTED_PATH]"
        )
        (event,) = sanitize_events(
            [dict(message=message, context={"key": "COM7"})], addresses=["custom-bus"]
        )
        self.assertEqual(event["message"], status["control_block_reason"])
        self.assertEqual(event["context"]["key"], "[REDACTED_VISA]")
        report = sanitize_job_report(
            dict(
                message="COM7",
                bundle_directory=str(self.root / "sequences/test"),
                sequence_path="/outside/sensitive.seq",
            ),
            project_root=self.root,
        )
        self.assertEqual(
            report,
            dict(
                message="[REDACTED_VISA]",
                bundle_directory="sequences/test",
                sequence_path="[REDACTED_PATH]",
            ),
        )
        job = dict(job_id="0123", approval_fingerprint="012345")
        self.assertEqual(sanitize_job_report(job, addresses=["123"]), job)
        self.assertEqual(
            sanitize_run_info(dict(local_directory="private", run_id="ok")), {"run_id": "ok"}
        )

    def test_measurement_status_and_event_dat(self):
        data = (
            b"[Header]\r\n; COM8 /etc/file\r\n[Data]\r\n"
            b"Time,SequenceStep,Module.Label,Metric,Device.Message\r\n"
            b'1.20e-05,"COM123, step",Custom-bus,/home/private,"failed COM8\nat /opt/file"\r\n'
        )
        for status, keep in ((False, False), (True, False), (True, True)):
            clean = sanitize_dat_bytes(
                data, is_instrument_status=status, keep_messages=keep, addresses=["custom-BUS"]
            )
            self.assertNotIn(b"\r", clean)
            self.assertTrue(clean.endswith(b"\n"))
            header, table = clean.decode().split("[Data]\n")
            self.assertIn("; [REDACTED_VISA] [REDACTED_PATH]", header)
            _, row = csv.reader(io.StringIO(table))
            self.assertEqual(
                row[:-1],
                ["1.20e-05", "[REDACTED_VISA], step", "[REDACTED_VISA]", "[REDACTED_PATH]"],
            )
            self.assertEqual(
                row[-1], "" if status and not keep else "failed [REDACTED_VISA]\nat [REDACTED_PATH]"
            )
        events = build_events_sanitized_dat(b"[Header]\n[Events]\nContext,Message\n/tmp/file,COM7")
        self.assertEqual(
            events, b"[Header]\n[Events]\nContext,Message\n[REDACTED_PATH],[REDACTED_VISA]\n"
        )
        for invalid in (data + b"\xff", b"not DAT", b"[Header]\n[Data]\nx,y\n1\n", data + b'"open'):
            with self.assertRaises((ValueError, csv.Error)):
                sanitize_dat_bytes(invalid)

    def test_sequence_view(self):
        text = (
            "T Set Temperature 5 K at 5 K/min\nT Scan Field from 0 T to 1 T\n"
            "  T Remark confidential words\n  F remark hidden too\n  T Wait For Field\n"
            '  T Module Command "demo" "write" {"bus":"COM17"}\n  T Module Scan "demo"\n'
            f"  T Call Sequence {self.root / 'sequences/sub.seq'}\n  T Measure\nT End Scan\nT End Sequence"
        )
        result = build_sequence_sanitized_seq(text, project_root=self.root).decode()
        self.assertEqual(
            result,
            text.replace("confidential words", "[REDACTED_REMARK]")
            .replace("hidden too", "[REDACTED_REMARK]")
            .replace("COM17", "[REDACTED_VISA]")
            .replace(str(self.root / "sequences/sub.seq"), "sequences/sub.seq")
            + "\n",
        )

    def test_module_summary(self):
        folder = self.root / "module_settings"
        folder.mkdir()
        (folder / "demo.status-at-start.json").write_bytes(b"never read this")
        modules = [self.module]
        self.assertIsNone(build_module_settings_summary(self.root, modules))
        (folder / "demo.settings.toml").write_text(
            'resource = "custom-bus"\nlabel = "/home/alice/private"\nsecret = "hidden"\n'
        )
        for schema, upload, expected in (
            (None, False, None),
            (
                {"fields": {"label": {}, "secret": {"sensitive": True}}},
                False,
                {"label": "[REDACTED_PATH]"},
            ),
            (None, True, dict(resource="meter", label="[REDACTED_PATH]", secret="hidden")),
        ):
            self.module["settings_schema"] = schema
            raw = build_module_settings_summary(
                self.root, modules, resources=self.resources, upload_raw_module_settings=upload
            )
            self.assertNotIn(b"never read", raw)
            self.assertNotIn(b"custom-bus", raw)
            (row,) = json.loads(raw)["modules"]
            self.assertEqual(row["settings_sha256"], digest(self.values))
            self.assertEqual(row["resources"], ["meter"])
            self.assertEqual(row["settings"], expected)
