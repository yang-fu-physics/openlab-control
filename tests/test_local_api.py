from __future__ import annotations

import asyncio
import json
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from http.client import HTTPConnection
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tests.configuration_fixtures import write_simulated_configuration
from labcontrol.config import load_config, ConfigurationError
from labcontrol.datafile import DatRunLogger
from labcontrol.runtime import RuntimeService
from labcontrol.measurement.manifest import ModuleColumn
from labcontrol.measurement.service import ModuleRuntimeRecord
from labcontrol.measurement.worker import _normalize_settings_schema
from labcontrol.module_commands import ModulePointLimitSpec, resolve_module_scan_points
from labcontrol.instruments.base import InstrumentError
from labcontrol.models import RunState, RuntimePhase, Severity
from labcontrol.sequence.model import Command, CommandType, SequenceDocument
from labcontrol.sequence.parser import load_sequence
from labcontrol.sequence.module_settings import load_sequence_module_settings
from labcontrol.api.planning import ApiError, digest, plan_modules, validate_settings
from labcontrol.api.approvals import Review, RunApprovals
from labcontrol.api.service import ControlApiService
from labcontrol.api.server import OpenLabLocalAPI
from labcontrol.api.journal import Entry

TOKEN = "T" * 48
HALL = {
    "name": "Hall_5K_sweep",
    "action": "preflight",
    "sequence_text": 'T Set Datafile open|create hall_5k.dat\nT Module Command "tutorial_resistance" "set_current" {"current": "100 uA", "settle_seconds": 0.0}\nT Set Temperature 5 K at 5 K/min\nT Wait For Temperature, Delay 10.0 secs\nT Scan Field from -5 T to 5 T in 21 steps at 0.5 T/min, Settle\n    T Measure\nT End Scan\nT End Sequence\n',
    "modules": {
        "tutorial_resistance": {
            "base_resistance_ohm": 120.0,
            "channel_step_ohm": 10.0,
            "delay_seconds": 0.02,
            "noise_ohm": 0.001,
            "over_range_ohm": 1000000.0,
        }
    },
    "module_versions": {"tutorial_resistance": "0.1.1"},
    "sync_disable_unspecified": False,
    "ttl_seconds": 300,
}


class ApiFixture(unittest.TestCase):
    mode = "preflight_only"

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        config = write_simulated_configuration(cls.root)
        shutil.copytree(
            ROOT / "modules" / "tutorial_resistance", cls.root / "modules" / "tutorial_resistance"
        )
        with config.open("a") as f:
            f.write(f'\n[api.local]\nmode="{cls.mode}"\nport=0\ntoken_env="OPENLAB_TEST_TOKEN"\n')
        with patch.dict(os.environ, OPENLAB_TEST_TOKEN=TOKEN):
            cls.runtime = RuntimeService(load_config(config))
            cls.addClassCleanup(cls.runtime.shutdown)
            cls.runtime.approval_ui = cls.mode != "auto_run"
            cls.runtime.start()
        if cls.runtime.local_api is None:
            raise RuntimeError(
                [str(m) for m in cls.runtime.messages.queue if m.kind == "startup_error"]
            )
        cls.port = cls.runtime.local_api.server_port

    def fail_missing_subsequence(self):
        doc = SequenceDocument([Command(CommandType.CALL_SEQUENCE, {"path": "missing.seq"})])
        self.assertEqual(self.runtime.run_sequence(doc).result(5), RunState.FAULTED)
        self.assertTrue(any(
            e.code == "SEQUENCE_NOT_FOUND" and e.resolved_at
            for e in self.runtime.events.recent_events(10)
        ))

    def request(self, path, body=None, status=200, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(
                "GET" if body is None else "POST",
                "/api/v1/" + path,
                None if body is None else json.dumps(body),
                {
                    "Authorization": "Bearer " + TOKEN,
                    "Content-Type": "application/json",
                    **(headers or {}),
                },
            )
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, data[:500])
            if response.getheader("Content-Type").startswith("application/json"):
                return json.loads(data)
            return data, response.headers
        finally:
            conn.close()


class LocalApiTests(ApiFixture):

    def test_auth_and_permissions(self):
        for headers, status in [
            ({"Authorization": "Bearer " + "é" * 32}, 401),
            ({"Host": "localhost"}, 403),
            ({"Origin": "null"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
        ]:
            self.request("status", headers=headers, status=status)
        for path in (
            "control",
            "jobs",
            "jobs/abc/approve",
            "modules/tutorial_resistance/enable",
            "modules/tutorial_resistance/disable",
            "modules/tutorial_resistance/settings",
        ):
            self.request(path, {"action": "run"}, 403)
        self.assertTrue(self.request("status")["online"])
        self.request("events?active_only=false")
        self.assertEqual(self.request("status")["phase"], "idle")

    def test_hall(self):
        caps = self.request("capabilities")
        self.assertEqual(caps["modules"][0]["version"], "0.1.1")
        self.assertEqual(caps["modules"][0]["settings_state"], "disabled")
        self.assertEqual({p["role"] for p in caps["panels"]}, {"sample_temp", "field", "none"})
        report = self.request("jobs", HALL)
        self.assertTrue(report["ok"])
        self.assertEqual(report["scan_points"], 21)
        self.assertEqual(report["ordered_execution_plan"]["to_enable"], ["tutorial_resistance"])
        self.assertTrue(report["deferred_checks"])
        self.assertIsNone(report["expected_columns"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report, self.request("jobs/" + report["job_id"]))
        staged = self.request("jobs", {**HALL, "action": "stage"})
        self.assertEqual(staged["approval_fingerprint"], report["approval_fingerprint"])
        self.assertEqual(
            load_sequence_module_settings(Path(staged["sequence_path"])).settings, HALL["modules"]
        )
        self.assertFalse(self.runtime.modules.records["tutorial_resistance"].enabled)
        self.assertIn(staged["job_id"], [r["job_id"] for r in self.request("audit")["records"]])

    def test_invalid(self):
        error = self.request("jobs", dict(
            action="preflight", sequence_text="T Remark sample\nT End Sequence\nT Measure"
        ), 422)["error"]
        self.assertEqual(error["code"], "SEQUENCE_PARSE_ERROR")
        self.assertIn("Line 3", error["message"])
        for line in [
            "T Set Temperature 900 K at 1 K/min",
            "T Unrecognized",
            "T Call Sequence ../configs/a.seq",
            "T Set Datafile create rawdata/test.dat",
            "T Set Datafile open missing.dat",
            "T Set Datafile create a.dat:stream",
            "T Set Datafile create AUX.dat",
            "T Set Datafile create external bad.dat",
            "T Remark " + "a" * 4097,
            "T Scan Field from 0 T to 1 T in 100001 steps at 0.5 T/min, Settle\nT End Scan",
        ]:
            with self.subTest(line=line[:40]):
                self.request(
                    "jobs",
                    {"action": "preflight", "sequence_text": line + "\nT End Sequence\n"},
                    422,
                )
        self.request("jobs", {"action": "preflight", "sequence_text": "T Measure"}, 422)
        self.request("jobs", {**HALL, "modules": {"tutorial_resistance": {"bad": None}}}, 422)
        self.request("jobs", {**HALL, "module_versions": {"tutorial_resistance": "9"}}, 422)

    def test_preflight_columns_use_runtime_snapshot(self):
        service = self.runtime.api_service
        record = self.runtime.modules.records["tutorial_resistance"]
        metric_schemas = DatRunLogger.metric_schemas

        def capture(readings):
            self.assertIs(asyncio.get_running_loop(), self.runtime._loop)
            return metric_schemas(readings)

        with (
            patch.multiple(record, enabled=True, settings_state="not_configurable"),
            patch.object(record.descriptor, "columns", (ModuleColumn("Captured"),)),
            patch.object(DatRunLogger, "metric_schemas", side_effect=capture) as metrics,
        ):
            plan = service._preflight()
        metrics.assert_called_once()
        report = plan.validate(dict(action="preflight", sequence_text="T Measure\nT End Sequence"))
        self.assertTrue(report["expected_columns"][-1].endswith("Captured"))

    def test_module_state_and_measurement(self):
        mid = "tutorial_resistance"
        static = self.request("capabilities")["static_config_sha256"]
        self.runtime.enable_module(mid).result(10)
        try:
            before = self.request("capabilities")["modules"][0]
            fields = before["settings_schema"]["fields"]
            self.assertEqual({f["name"] for f in fields}, HALL["modules"][mid].keys())
            self.assertFalse(any(f["required"] for f in fields))
            for values in ({"delay_seconds": -1}, {"delay_seconds": 61}, {"noise_ohm": True},
                           {"base_resistance_ohm": 0}, {"unexpected": 1}):
                error = self.request("jobs", dict(HALL, modules={mid: values}), 422)["error"]
                self.assertEqual(error["code"], "INVALID_MODULE_SETTINGS")
            self.assertFalse(self.request("jobs", dict(HALL, modules={mid: {}}))["deferred_checks"])
            self.assertTrue(before["configurable"])
            self.assertEqual(before["settings_state"], "unapplied")
            self.runtime.apply_module_settings(mid, HALL["modules"][mid]).result(5)
            caps = self.request("capabilities")
            applied = caps["modules"][0]
            self.assertEqual(caps["static_config_sha256"], static)
            self.assertEqual(applied["settings_revision"], before["settings_revision"] + 1)
            self.assertEqual(applied["settings_confirmation"], "request_only")
            self.assertEqual(applied["last_applied_request"], HALL["modules"][mid])
            self.assertIsNone(applied["confirmed_settings"])
            report = self.request("jobs", HALL)
            self.assertFalse(report["deferred_checks"])
            self.assertFalse(report["ordered_execution_plan"]["ordered_apply_steps"])
            draft = self.request(
                "jobs",
                {
                    "action": "stage",
                    "sequence_text": "T Set Datafile create hall.dat\nT Measure\nT End Sequence\n",
                },
            )
            doc = load_sequence(Path(draft["sequence_path"])).document
            self.assertEqual(
                self.runtime.run_sequence(doc, HALL["modules"]).result(12), RunState.COMPLETED
            )
            key = self.runtime.logger.paths.directory.name
            summary = self.request("runs/" + key + "/data/summary?file=hall.dat&tail=2")
            self.assertEqual(report["expected_columns"], summary["columns"])
            self.assertEqual(summary["committed_rows"], 4)
            self.assertEqual(len(summary["tail"]), 2)
        finally:
            self.runtime.disable_module(mid).result(5)
        self.assertIsNone(self.request("capabilities")["modules"][0]["last_applied_request"])
        self.assertIsNone(self.request("capabilities")["modules"][0]["settings_schema"])

    def test_plain_scan_enforces_hardware_maximum(self):
        mid = "tutorial_resistance"
        self.runtime.enable_module(mid).result(10)
        self.addCleanup(lambda: self.runtime.disable_module(mid).result(5))
        self.runtime.apply_module_settings(mid, HALL["modules"][mid]).result(5)
        record = self.runtime.modules.records[mid]
        specs = tuple(
            replace(s, point_unit="A", point_limits=ModulePointLimitSpec(maximum=0.1))
            if s.kind == "scan" else s for s in record.sequence_commands
        )
        with patch.object(record, "sequence_commands", specs):
            job = dict(HALL, sequence_text=(
                'T Module Scan "tutorial_resistance" "scan_current" '
                '{"points":[0.1,0.2],"settle_seconds":0}\nT End Scan\nT End Sequence\n'
            ))
            error = self.request("jobs", job, 422)["error"]
            self.assertEqual(error["code"], "SOFTWARE_LIMIT_EXCEEDED")
            job["sequence_text"] = job["sequence_text"].replace("0.2", "0.05")
            self.assertEqual(self.request("jobs", job)["scan_points"], 2)

    def test_invalid_late_scan_prevents_first_apply(self):
        runtime = self.runtime
        doc = SequenceDocument(
            [
                Command(CommandType.MEASURE),
                Command(CommandType.SCAN_TEMPERATURE, {"start": 300, "stop": 10, "steps": 0}),
            ]
        )
        with patch.object(runtime.modules, "apply_settings") as apply:
            result = runtime.run_sequence(doc, {"a": {}}, apply_modules=("a",)).result(3)
            self.assertEqual(result, RunState.FAULTED)
            apply.assert_not_awaited()
            self.assertEqual(self.request("status")["phase"], "idle")
            self.assertFalse(any(e.source == "sequence" for e in runtime.events.active_events()))

    def test_apply_and_run_after_invalid_sequence(self):
        mid = "tutorial_resistance"
        self.runtime.enable_module(mid).result(10)
        self.addCleanup(lambda: self.runtime.disable_module(mid).result(5))
        self.fail_missing_subsequence()
        result = self.runtime.run_sequence(
            SequenceDocument([Command(CommandType.MEASURE)]), HALL["modules"], apply_modules=(mid,)
        ).result(12)
        self.assertEqual(result, RunState.COMPLETED)

    def test_large_scan_executes_from_one_validated_plan(self):
        runtime = self.runtime
        engine = runtime.engine
        scan = Command(
            CommandType.SCAN_TEMPERATURE,
            {"start": 300, "stop": 10, "steps": 100000, "rate": 1},
            [Command(CommandType.MEASURE)],
        )
        written = []

        async def stop_after_first_target(instrument, point, *args, **kwargs):
            written.append((instrument, point))
            engine.request_stop()
            return True

        with (
            patch.object(engine, "_scan_parameters", wraps=engine._scan_parameters) as expand,
            patch.object(
                engine, "_validate_scan_points", wraps=engine._validate_scan_points
            ) as check,
            patch.object(runtime.instruments, "set_target", stop_after_first_target),
        ):
            result = runtime.run_sequence(SequenceDocument([scan])).result(15)
            self.assertEqual(result, RunState.STOPPED)
            expand.assert_called_once()
            check.assert_called_once()
            self.assertEqual(len(check.call_args.args[3]), 100000)
        self.assertEqual(written, [("temperature", 300)])
        self.assertEqual(runtime.progress.total_steps, 100001)

    def test_stop_while_validating_100k_points_prevents_writes(self):
        runtime = self.runtime
        entered, release = Future(), Future()
        validated = 0
        validate = runtime.instruments.validate_target

        def check(*args, **kwargs):
            nonlocal validated
            validated += 1
            if validated == 100:
                entered.set_result(None)
                release.result(5)
            validate(*args, **kwargs)

        scan = Command(
            CommandType.SCAN_TEMPERATURE,
            {"start": 300, "stop": 10, "steps": 100000, "rate": 1},
            [Command(CommandType.MEASURE)],
        )
        with (
            patch.object(runtime.instruments, "validate_target", check),
            patch.object(runtime.instruments, "set_target") as write,
            patch.object(runtime.modules, "apply_settings") as apply,
        ):
            pending = runtime.run_sequence(
                SequenceDocument([scan]), {"a": {}}, apply_modules=("a",)
            )
            try:
                entered.result(4)
                self.assertEqual(self.request("status")["phase"], "preparing")
                runtime.stop_sequence()
                self.assertEqual(self.request("status")["phase"], "stopping")
            finally:
                release.set_result(None)
            self.assertEqual(pending.result(3), RunState.STOPPED)
            self.assertEqual(validated, 100)
            write.assert_not_awaited()
            apply.assert_not_awaited()
        self.assertEqual(self.request("status")["phase"], "idle")

    def test_preparation_lease_and_stop(self):
        runtime = self.runtime
        started, release = Future(), Future()
        calls = []

        async def apply(module_id, settings):
            calls.append(module_id)
            started.set_result(None)
            await asyncio.wait_for(asyncio.wrap_future(release), 5)

        with (
            patch.object(runtime.modules, "apply_settings", side_effect=apply),
            patch.object(runtime.engine, "run_plan") as run,
        ):
            pending = runtime.run_sequence(
                SequenceDocument(), {"a": {}, "b": {}}, apply_modules=("a", "b")
            )
            try:
                started.result(3)
                status = self.request("status")
                self.assertEqual(status["phase"], "preparing")
                self.assertIsNotNone(status["run_instance_id"])
                self.assertEqual(runtime.instruments._control_owner, status["run_instance_id"])
                for future in (
                    runtime.run_sequence(SequenceDocument()),
                    runtime.set_target("temperature", 100, 2, control="main"),
                    runtime.hold_instrument("field", control="main"),
                    runtime.instrument_action("field", "test"),
                    runtime.execute_instrument_action("field", "test"),
                    runtime.enable_module("a"),
                    runtime.disable_module("a"),
                    runtime.apply_module_settings("a", {}),
                    runtime.module_action("a", "test", {}),
                    runtime.replace_module_descriptors(()),
                    runtime.add_module_descriptor(runtime.module_descriptors[0]),
                    runtime.remove_module_descriptor("a"),
                ):
                    with self.assertRaises(InstrumentError) as rejected:
                        future.result(2)
                    self.assertEqual(rejected.exception.code, "RUNTIME_BUSY")
                runtime.stop_sequence()
                self.assertEqual(self.request("status")["phase"], "stopping")
            finally:
                release.set_result(None)
            self.assertEqual(pending.result(3), RunState.STOPPED)
            self.assertEqual(calls, ["a"])
            run.assert_not_awaited()
        self.assertEqual(self.request("status")["phase"], "idle")
        self.assertIsNone(runtime.instruments._control_owner)

    def test_manual_write_blocks_run_even_if_caller_cancels(self):
        runtime = self.runtime
        started, release = Future(), Future()

        async def hold(*args, **kwargs):
            started.set_result(None)
            await asyncio.wait_for(asyncio.wrap_future(release), 5)

        with patch.object(runtime.instruments, "hold_instrument", side_effect=hold):
            pending = runtime.hold_instrument("field", control="main")
            try:
                started.result(3)
                pending.cancel()
                with self.assertRaises(InstrumentError) as rejected:
                    runtime.run_sequence(SequenceDocument()).result(2)
                self.assertEqual(rejected.exception.code, "RUNTIME_BUSY")
            finally:
                release.set_result(None)

        async def idle():
            while runtime._in_flight_manual_ops:
                await asyncio.sleep(0)

        runtime._submit(asyncio.wait_for(idle(), 2)).result(3)

    def test_error_during_preparation_blocks_remaining_writes(self):
        runtime = self.runtime

        async def transient_error(*args):
            runtime.events.report(Severity.ERROR, "test", "FAULT", "test fault")
            runtime.events.resolve("test", "FAULT")

        with (
            patch.object(runtime.modules, "apply_settings", side_effect=transient_error) as apply,
            patch.object(runtime.engine, "run_plan") as run,
        ):
            for before in (True, False):
                if before:
                    runtime.events.report(Severity.ERROR, "test", "FAULT", "test fault")
                try:
                    with self.assertRaises(InstrumentError) as rejected:
                        runtime.run_sequence(
                            SequenceDocument(), {"a": {}, "b": {}}, apply_modules=("a", "b")
                        ).result(3)
                    self.assertEqual(rejected.exception.code, "PREPARATION_ERROR")
                    self.assertEqual(apply.await_count, 0 if before else 1)
                    run.assert_not_awaited()
                    self.assertIsNone(runtime.instruments._control_owner)
                finally:
                    runtime.events.resolve("test", "FAULT")

        sequence = self.root / "after_fault.seq"
        sequence.write_text("T Measure\nT End Sequence\n")
        state = runtime.run_sequence(load_sequence(sequence).document).result(12)
        self.assertEqual(state, RunState.COMPLETED)
        events = runtime.logger.paths.event_file.read_text(encoding="utf-8")
        self.assertIn("RUN_STARTED", events)
        self.assertNotIn("test fault", events)
        self.assertTrue(any(e.code == "FAULT" for e in runtime.events.recent_events(100)))

    def test_invalid_saved_settings_identifies_module(self):
        cfg = self.runtime.config
        path = (
            cfg.resolve_project_path(cfg.modules.data_directory)
            / "tutorial_resistance"
            / "settings.toml"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            self.addCleanup(path.write_bytes, path.read_bytes())
        else:
            self.addCleanup(path.unlink)
        for content in ("invalid = [", "last_calibration = 2026-05-01\n", "bad = nan\n"):
            with self.subTest(content=content.strip()):
                path.write_text(content)
                error = self.request("capabilities", status=500)["error"]
                self.assertEqual(error["code"], "INVALID_SAVED_SETTINGS")
                self.assertEqual(error["details"]["module_id"], "tutorial_resistance")

    def test_ttl_and_datafile_extension(self):
        for ttl in (0, -1, "1", True, 1.5, None):
            self.request("jobs", {**HALL, "ttl_seconds": ttl}, 422)
        job = {"action": "preflight", "ttl_seconds": 60}
        for suffix, status in [("txt", 422), ("DAT", 200)]:
            self.request(
                "jobs",
                {**job, "sequence_text": f"T Set Datafile create test.{suffix}\nT End Sequence\n"},
                status,
            )

    def test_stage_storage_failure_is_unknown_on_retry_and_lookup(self):
        job = {"action": "stage", "sequence_text": "T End Sequence\n", "idempotency_key": "storage"}
        with patch("labcontrol.api.preflight.Preflight.stage", side_effect=OSError("disk full")):
            failure = self.request("jobs", job, 500)["error"]
        self.assertEqual(failure["code"], "STORAGE_ERROR")
        retry = self.request("jobs", job, 409)["error"]
        self.assertEqual(retry["code"], "STAGE_RESULT_UNKNOWN")
        job_id = retry["details"]["job_id"]
        self.assertEqual(self.request("jobs/" + job_id)["state"], "result_unknown")
        audit = self.request("audit")["records"]
        self.assertEqual(next(r["state"] for r in audit if r["job_id"] == job_id), "result_unknown")

    def test_stage_size_failure_does_not_reserve_key(self):
        job = {**HALL, "action": "stage", "idempotency_key": "size"}
        with patch("labcontrol.api.preflight.MAX_SEQUENCE_MODULE_SETTINGS_BYTES", 16):
            error = self.request("jobs", job, 422)["error"]
        self.assertEqual(error["code"], "INVALID_MODULE_SETTINGS_PERSISTENCE")
        self.assertEqual(self.request("jobs", job)["state"], "staged")

    def test_stop_after_plan_before_run(self):
        runtime = self.runtime
        prepare = runtime.engine.prepare_plan

        async def stop_on_return(document):
            plan = await prepare(document)
            runtime._stop_sequence()
            return plan

        with (
            patch.object(runtime.engine, "prepare_plan", side_effect=stop_on_return),
            patch.object(runtime.engine, "run_plan") as run,
        ):
            state = runtime.run_sequence(SequenceDocument()).result(3)
            self.assertEqual(state, RunState.STOPPED)
            run.assert_not_awaited()
        self.assertEqual(self.request("status")["phase"], "idle")
        self.assertIsNone(runtime.instruments._control_owner)

    def test_stop_on_transition_from_apply_to_starting(self):
        runtime = self.runtime
        set_phase = runtime._set_phase

        def stop_on_start(phase):
            set_phase(phase)
            if phase.value == "starting":
                runtime.stop_sequence()

        with (
            patch.object(runtime, "_set_phase", side_effect=stop_on_start),
            patch.object(runtime.modules, "apply_settings") as apply,
            patch.object(runtime.engine, "run_plan") as run,
        ):
            result = runtime.run_sequence(
                SequenceDocument(), {"a": {}}, apply_modules=("a",)
            ).result(3)
            self.assertEqual(result, RunState.STOPPED)
            apply.assert_awaited_once()
            run.assert_not_awaited()

    def test_new_run_hidden_until_headers_are_ready(self):
        logger = self.runtime.logger
        entered, release = Future(), Future()
        opened = Entry.opened
        locks = []

        def paused(entry, handle, columns=None):
            locks.append(entry.truncation_lock.locked())
            if columns is not None:
                entered.set_result(Path(handle.name).parent.name)
                release.result(5)
            opened(entry, handle, columns)

        async def start():
            return logger.open_run("new_headers.seq", "T End Sequence")

        async def close():
            logger.close()

        with patch.object(Entry, "opened", paused):
            future = self.runtime._submit(start())
            try:
                key = entered.result(3)
                self.assertIsNone(logger.journal.active)
                self.request("runs/" + key, status=404)
                self.assertNotIn(key, [r["run_id"] for r in self.request("runs")["runs"]])
            finally:
                release.set_result(None)
                paths = future.result(3)
                self.addCleanup(lambda: self.runtime._submit(close()).result(3))
        self.assertEqual(locks, [True, True])
        self.assertEqual(logger.journal.active, paths.directory)
        files = self.request("runs/" + key)["files"]
        self.assertEqual(len(files), 2)
        self.assertTrue(all(f["generation"] == 1 and f["committed_bytes"] > 0 for f in files))
        summary = self.request(
            "runs/" + key + "/data/summary?file=" + paths.instrument_status_file.name
        )
        self.assertTrue(summary["columns"])

    def test_runtime_unavailable(self):
        with patch.object(self.runtime, "_submit", side_effect=RuntimeError("loop closed")):
            for route in ("capabilities", "status"):
                error = self.request(route, status=503)["error"]
                self.assertEqual(error["code"], "RUNTIME_UNAVAILABLE")

    def test_concurrent_stage_and_reopen(self):
        inbox = self.root / "sequences" / "inbox"
        job = {"action": "stage", "name": "retry", "sequence_text": "T Measure\nT End Sequence\n"}
        headers = {"Idempotency-Key": "stage-test-1"}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.request("jobs", job, headers=headers), range(4)))
        self.assertTrue(all(item == results[0] for item in results))
        self.assertEqual(len(list(inbox.glob("*_retry_*"))), 1)
        keyed = {**job, "idempotency_key": "stage-test-1"}
        service = ControlApiService(self.runtime)
        with patch.object(service, "_preflight", side_effect=AssertionError("must replay")):
            self.assertEqual(service.submit(keyed), results[0])
        conflict = self.request("jobs", {**keyed, "name": "other"}, 409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")
        self.request("jobs", keyed, 400, headers={"Idempotency-Key": "different"})
        self.request("jobs", {**keyed, "idempotency_key": "bad key"}, 400)
        self.assertEqual(self.request("jobs/" + results[0]["job_id"]), results[0])

    def test_lost_stage_result_does_not_publish_again(self):
        service = self.runtime.local_api.service
        job = {
            "action": "stage",
            "idempotency_key": "lost-result",
            "name": "interrupted",
            "sequence_text": "T End Sequence\n",
        }
        with patch.object(service, "record", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                service.submit(job)
        with self.assertRaises(ApiError) as unknown:
            ControlApiService(self.runtime).submit(job)
        self.assertEqual(unknown.exception.code, "STAGE_RESULT_UNKNOWN")
        job_id = unknown.exception.details["job_id"]
        self.assertEqual(service.job(job_id)["state"], "result_unknown")
        self.assertEqual(len(list((self.root / "sequences/inbox").glob("*_interrupted_*"))), 1)

    def test_nested_draft(self):
        a = self.root / "sequences/sub_a.seq"
        b = self.root / "sequences/nested/sub_b.seq"
        b.parent.mkdir(parents=True)
        a.write_text("T Call Sequence nested/sub_b.seq\nT End Sequence\n")
        b.write_text("T Measure\nT End Sequence\n")
        job = {
            "action": "stage",
            "sequence_text": "T Call Sequence sequences/sub_a.seq\nT End Sequence\n",
        }
        staged = self.request("jobs", job)
        self.assertNotEqual(staged["sequence_path"], self.request("jobs", job)["sequence_path"])
        a.unlink()
        b.unlink()
        doc = load_sequence(Path(staged["sequence_path"])).document
        result = self.runtime.run_sequence(doc, {}).result(timeout=12)
        self.assertEqual(result, RunState.COMPLETED)
        run = self.request("runs")["runs"][0]
        self.assertTrue(run["files"])
        self.request("runs/" + run["run_id"] + "/files/configuration/general.toml", status=403)

    def test_download_cap_and_history_protection(self):
        logger = self.runtime.logger

        async def fill():
            previous = logger.open_run("old.seq", "T End Sequence")
            logger.close()
            now = logger.open_run("live.seq", "T End Sequence")
            with self.assertRaisesRegex(ValueError, "another managed run"):
                logger.set_datafile(str(previous.data_file), "create", allow_external=True)
            for i in range(210):
                logger.write_system_row({}, str(i) + "x" * 5400)
            return now.directory.name

        try:
            key = self.runtime._submit(fill()).result(8)
            url = f"runs/{key}/"
            meta = self.request(url + "data/summary?file=experiment.dat&tail=200")
            self.assertEqual(meta["committed_rows"], 210)
            self.assertEqual(len(meta["tail"]), 200)
            data, h = self.request(url + "files/experiment.dat", status=206)
            self.assertEqual(len(data), 1048576)
            rest, _ = self.request(
                url + "files/experiment.dat",
                status=206,
                headers={"Range": "bytes=" + h["X-Next-Offset"] + "-", "If-Range": h["ETag"]},
            )
            self.assertEqual(len(data) + len(rest), meta["committed_bytes"])
        finally:
            logger.close()

    def test_slices(self):
        logger = self.runtime.logger

        async def create():
            logger.open_run("data.seq", "T End Sequence\n", self.runtime.module_descriptors)
            logger.set_datafile("a.dat")
            logger.write_module_row({}, "tutorial_resistance", {}, "first", raw_values=(1.0,))
            logger.set_datafile("b.dat")
            return logger.paths.directory

        async def replace():
            logger.set_datafile("a.dat", "create")
            logger.write_module_row({}, "tutorial_resistance", {}, "second", raw_values=(2.0,))

        directory = self.runtime._submit(create()).result(5)
        url = "runs/" + directory.name + "/"
        try:
            raw = "rawdata/" + next((directory / "rawdata").iterdir()).name
            info = self.request(url + "data/summary?file=a.dat&tail=1")
            self.assertEqual(info["committed_rows"], 1)
            self.assertEqual(len(info["tail"]), 1)
            data, h = self.request(url + "files/a.dat", status=206, headers={"Range": "bytes=0-7"})
            self.assertEqual(data, b"[Header]")
            self.assertEqual(h["ETag"], '"g1"')
            self.assertEqual(self.request(url + "files/" + raw)[0], b"1\n")
            self.runtime._submit(replace()).result(5)
            for name, g in [("a.dat", 2), (raw, 3)]:
                self.request(
                    url + "files/" + name,
                    status=412,
                    headers={"If-Range": '"g1"', "Range": "bytes=0-1"},
                )
                data, h = self.request(url + "files/" + name)
                self.assertEqual(int(h["X-File-Generation"]), g)
                self.assertEqual(int(h["X-Committed-Bytes"]), len(data))
            self.request(url + "files/a.dat", status=416, headers={"Range": "bytes=9000000-"})
            self.request(url + "files/%2e%2e/secret.dat", status=400)
        finally:
            logger.close()
        self.assertEqual(self.request(url + "data/summary?file=a.dat")["committed_rows"], 1)


class ApprovalTests(ApiFixture):
    mode = "approval_required"
    job = {"action": "run", "sequence_text": "T Measure\nT End Sequence\n"}

    def review(self):
        requests = [
            m.payload for m in self.runtime.drain_messages() if m.kind == "approval_request"
        ]
        self.assertEqual(len(requests), 1)
        return requests[0]

    def decide(self, review, approve=True):
        return self.runtime._submit(self.runtime.local_api.service.decide(review, approve)).result(
            12
        )

    def test_approval_after_invalid_sequence(self):
        self.fail_missing_subsequence()
        self.request("jobs", dict(self.job, idempotency_key="corrected"), 202)
        self.assertEqual(self.decide(self.review())["state"], "completed")

    def test_control_bound_to_active_run_and_replay(self):
        runtime = self.runtime
        entered, release = Event(), Future()

        async def wait_for_control(*args):
            entered.set()
            await asyncio.wait_for(asyncio.wrap_future(release), 8)

        self.request("jobs", dict(self.job, idempotency_key="controlled-run"), 202)
        review = self.review()
        with (
            patch.object(runtime.engine, "_execute_commands", side_effect=wait_for_control),
            patch.object(
                runtime.modules, "end_sequence", wraps=runtime.modules.end_sequence
            ) as end,
            patch.object(runtime.instruments, "set_target") as set_target,
            patch.object(runtime.instruments, "hold_instrument") as hold,
            patch.object(runtime.instruments, "hold_all") as hold_all,
            patch.object(runtime, "_pause_sequence", wraps=runtime._pause_sequence) as pause,
        ):
            future = runtime._submit(runtime.local_api.service.decide(review, True))
            try:
                self.assertTrue(entered.wait(5))
                status = self.request("status")
                self.assertEqual(status["job_id"], review.job_id)
                body = dict(
                    action="pause",
                    run_instance_id=status["run_instance_id"],
                    job_id=review.job_id,
                    ttl_seconds=5,
                    idempotency_key="pause",
                )
                for change in (dict(run_instance_id="other"), dict(job_id="other")):
                    error = self.request("control", {**body, **change}, 409)
                    self.assertEqual(error["error"]["code"], "RUN_TARGET_MISMATCH")
                error = self.request("control", dict(body, action="resume"), 403)
                self.assertEqual(error["error"]["code"], "WRITE_FORBIDDEN")
                self.assertIn("GUI", error["error"]["message"])
                with ThreadPoolExecutor(2) as pool:
                    results = list(pool.map(lambda _: self.request("control", body), range(2)))
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[0]["phase"], "paused")
                pause.assert_called_once()
                end.assert_not_awaited()
                self.assertEqual(self.request("jobs/" + results[0]["job_id"]), results[0])
                for change, code in (
                    (dict(action="stop"), "IDEMPOTENCY_KEY_CONFLICT"),
                    (dict(idempotency_key="again"), "INVALID_CONTROL_STATE"),
                ):
                    self.assertEqual(
                        self.request("control", {**body, **change}, 409)["error"]["code"], code
                    )
                stop = dict(action="stop", run_instance_id=body["run_instance_id"], ttl_seconds=1)
                headers = {"Idempotency-Key": "stop-control"}
                stopped = self.request("control", stop, headers=headers)
                self.assertEqual(stopped["phase"], "stopping")
                self.assertEqual(
                    self.request("control", dict(stop, idempotency_key="again"), 409)["error"][
                        "code"
                    ],
                    "INVALID_CONTROL_STATE",
                )
            finally:
                release.set_result(None)
            self.assertEqual(future.result(5)["state"], "stopped")
            self.assertEqual(self.request("control", stop, headers=headers), stopped)
            end.assert_awaited_once_with("stopped")
            for operation in (set_target, hold, hold_all):
                operation.assert_not_awaited()

    def test_control_rejected_during_sequence_cleanup(self):
        runtime = self.runtime
        entered, release = Event(), Future()
        end_sequence = runtime.modules.end_sequence

        async def wait_for_control(reason):
            entered.set()
            await asyncio.wait_for(asyncio.wrap_future(release), 8)
            return await end_sequence(reason)

        self.request("jobs", dict(self.job, idempotency_key="cleanup"), 202)
        review = self.review()
        with patch.object(runtime.modules, "end_sequence", wait_for_control):
            future = runtime._submit(runtime.local_api.service.decide(review, True))
            try:
                self.assertTrue(entered.wait(5))
                self.assertIs(runtime.phase, RuntimePhase.RUNNING)
                self.assertIs(runtime.engine.state, RunState.COMPLETED)
                for action in ("pause", "stop"):
                    body = dict(
                        action=action,
                        run_instance_id=runtime.run_instance_id,
                        ttl_seconds=5,
                        idempotency_key=f"cleanup-{action}",
                    )
                    error = self.request("control", body, 409)
                    self.assertEqual(error["error"]["code"], "INVALID_CONTROL_STATE")
            finally:
                release.set_result(None)
            self.assertEqual(future.result(5)["state"], "completed")

    def test_control_input_and_ttl(self):
        body = dict(action="pause", run_instance_id="test", ttl_seconds=1, idempotency_key="ttl")
        for change in (
            dict(ttl_seconds=True),
            dict(ttl_seconds=901),
            dict(ttl_seconds=0),
            dict(action="start"),
            dict(extra=1),
            dict(run_instance_id=""),
            dict(job_id=None),
        ):
            self.request("control", {**body, **change}, 422)
        for key in ("", "a b", "a" * 257, "\n"):
            self.request("control", dict(body, idempotency_key=key), 400)
        self.request("control", body, 400, {"Idempotency-Key": "other"})
        with patch.object(self.runtime, "_submit", side_effect=RuntimeError("loop closed")):
            error = self.request("control", body, 503)
            self.assertEqual(error["error"]["code"], "RUNTIME_UNAVAILABLE")
        with patch("labcontrol.api.server.time", monotonic=lambda: -100):
            error = self.request("control", body, 409)
        self.assertEqual(error["error"]["code"], "CONTROL_EXPIRED")

    def test_standalone_module_writes(self):
        mid = "tutorial_resistance"
        path = f"modules/{mid}/"
        runtime = self.runtime
        self.addCleanup(lambda: runtime.disable_module(mid).result(5))
        for action in ("enable", "settings", "disable"):
            job = dict(module_version="0.1.1", ttl_seconds=60)
            if action == "settings":
                job["settings"] = HALL["modules"][mid]
                error = self.request(path + action, dict(
                    idempotency_key="invalid-delay", settings={"delay_seconds": -1}
                ), 422)["error"]
                self.assertEqual(error["code"], "INVALID_MODULE_SETTINGS")
            headers = {"Idempotency-Key": "module-" + action}
            with patch.object(runtime, "approval_ui", False):
                self.request(path + action, job, 403, headers)
            first = self.request(path + action, job, 202, headers)
            self.assertEqual(self.request(path + action, job, 202, headers), first)
            review = self.review()
            preview = json.loads(dict(review.previews)["Execution plan"])
            self.assertEqual((preview["action"], preview["module_id"]), (action, mid))
            self.assertEqual(self.request("status")["phase"], "idle")
            self.request("jobs", self.job, 409, headers)
            result = self.decide(review)
            self.assertEqual(result["state"], "completed")
            self.assertIsNone(result["run_id"])
            self.assertEqual(self.request("jobs/" + review.job_id), result)
            self.assertEqual(self.request(path + action, job, headers=headers), result)
            self.assertEqual(self.request("audit")["records"][0]["action"], action)
            with self.assertRaises(ApiError):
                self.decide(review)
            record = runtime.modules.records[mid]
            self.assertEqual(record.enabled, action != "disable")
            if action == "enable":
                self.assertEqual(record.settings_state, "unapplied")
            if action == "settings":
                self.assertEqual(record.last_applied_request, job["settings"])
                self.assertEqual(
                    self.request("capabilities")["modules"][0]["saved_settings"], job["settings"]
                )

    def test_missing_settings_schema_defers_both_writes(self):
        mid = "tutorial_resistance"
        with patch.multiple(self.runtime.modules.records[mid], enabled=True, configurable=True,
                            settings_state="unapplied", settings_schema=None):
            report = self.request("jobs", dict(self.job, action="preflight", modules={mid: {}}))
            self.assertEqual(report["deferred_checks"], ["settings:" + mid])
            report = self.request(f"modules/{mid}/settings",
                                  dict(idempotency_key="no-schema", settings={}), 202)
            self.assertEqual(report["deferred_checks"], ["settings:" + mid])
            self.decide(self.review(), False)

    def test_module_guardrails(self):
        mid = "tutorial_resistance"
        path = f"modules/{mid}/"
        job = dict(idempotency_key="invalid-module")
        self.request(path + "enable", {}, 400)
        for route, args, code in (
            ("modules/missing/enable", {}, "MODULE_UNAVAILABLE"),
            (path + "disable", dict(module_version="0"), "MODULE_VERSION_MISMATCH"),
            (path + "enable", dict(settings={}), "INVALID_JOB"),
            (
                path + "settings",
                dict(settings={"bad": None}),
                "INVALID_MODULE_SETTINGS_PERSISTENCE",
            ),
            (
                path + "settings",
                dict(settings={"resource": "missing"}),
                "UNKNOWN_MEASUREMENT_RESOURCE",
            ),
        ):
            self.assertEqual(self.request(route, {**job, **args}, 422)["error"]["code"], code)
        record = self.runtime.modules.records[mid]
        with patch.multiple(
            record, enabled=True, configurable=False, settings_state="not_configurable"
        ):
            for settings in ({"param": 1}, {}):
                result = self.request(path + "settings", dict(job, settings=settings), 422)
                self.assertEqual(result["error"]["code"], "MODULE_NOT_CONFIGURABLE")
            report = self.request("jobs", dict(self.job, action="preflight", modules={mid: {}}))
            self.assertEqual(report["ordered_execution_plan"]["ordered_apply_steps"], [])
        for failure in (dict(settings_state="unknown"), dict(resource_addresses=frozenset({"X"}))):
            with patch.multiple(record, **failure):
                for route in ("enable", "disable", "settings"):
                    error = self.request(path + route, job, 409)
                    self.assertEqual(error["error"]["code"], "MANUAL_RECOVERY_REQUIRED")
                error = self.request("jobs", {**self.job, **job, "modules": {mid: {}}}, 409)
                self.assertEqual(error["error"]["code"], "MANUAL_RECOVERY_REQUIRED")

    def test_module_restart_recovery(self):
        service = self.runtime.local_api.service
        path = "modules/tutorial_resistance/enable"
        for dispatched in (False, True):
            job = {"idempotency_key": f"module-recover-{dispatched}"}
            self.request(path, job, 202)
            review = self.review()
            service.approvals.change(review, "approved")
            service.approvals.change(review, "preparing", run_instance_id="active")
            if dispatched:
                service.approvals.change(review, "dispatched")
            service.approvals.recover()
            expected = "result_unknown" if dispatched else "cancelled_on_restart"
            self.assertEqual(self.request("jobs/" + review.job_id)["state"], expected)
            self.request(path, job, 409 if dispatched else 200)
            with self.assertRaises(ApiError):
                self.decide(review)

    def test_approved_module_lease_and_stop(self):
        runtime = self.runtime
        service = runtime.local_api.service
        entered, release = Event(), Future()

        async def enable(key):
            self.assertEqual(service.audit(1)["records"][0]["state"], "dispatched")
            entered.set()
            await asyncio.wait_for(asyncio.wrap_future(release), 5)

        self.request("modules/tutorial_resistance/enable", {"idempotency_key": "blocked"}, 202)
        review = self.review()
        with patch.object(runtime.modules, "enable", side_effect=enable):
            pending = runtime._submit(service.decide(review, True))
            try:
                self.assertTrue(entered.wait(5))
                status = self.request("status")
                self.assertEqual(status["phase"], "preparing")
                self.assertEqual(runtime.instruments._control_owner, status["run_instance_id"])
                for future in (
                    runtime.run_sequence(SequenceDocument()),
                    runtime.hold_instrument("field", control="main"),
                    runtime.disable_module("tutorial_resistance"),
                ):
                    with self.assertRaises(InstrumentError) as exc:
                        future.result(2)
                    self.assertEqual(exc.exception.code, "RUNTIME_BUSY")
                body = dict(
                    run_instance_id=status["run_instance_id"],
                    ttl_seconds=30,
                    action="stop",
                    idempotency_key="stop-module",
                )
                self.assertEqual(self.request("control", body)["phase"], "stopping")
            finally:
                release.set_result(None)
            self.assertEqual(pending.result(5)["state"], "stopped")
        self.assertIsNone(runtime.instruments._control_owner)

    def test_ordered_module_writes_and_fail_stop(self):
        runtime = self.runtime
        template = runtime.module_descriptors[0]
        resources = {key: {"address": key} for key in "XYZ"}
        records = {
            key: ModuleRuntimeRecord(
                replace(template, id=key),
                enabled=True,
                state="enabled",
                configurable=True,
                settings_state="applied",
                resource_addresses=frozenset({address}),
                last_applied_request={"resource": address},
            )
            for key, address in (("a", "X"), ("b", "Y"), ("old", "Z"))
        }
        records["meter"] = ModuleRuntimeRecord(replace(template, id="meter"))
        calls = []

        async def disable(key):
            calls.append(("disable", key))
            self.assertEqual(runtime.phase, RuntimePhase.PREPARING)
            self.assertEqual(
                runtime.local_api.service.audit(1)["records"][0]["state"], "dispatched"
            )
            records[key].enabled = False
            records[key].resource_addresses = frozenset()
            records[key].reset_settings("disabled")

        async def enable(key):
            calls.append(("enable", key))
            records[key].enabled = True
            records[key].configurable = False
            records[key].reset_settings("not_configurable")

        async def apply(key, settings):
            calls.append(("apply", key))
            if fail:
                records[key].reset_settings("unknown")
                raise InstrumentError("configure failed", "CONFIGURE_FAILED")
            records[key].resource_addresses = runtime.modules._check_resource_addresses(
                records[key], settings
            )
            records[key].reset_settings("applied")

        with (
            patch.dict(runtime.modules.records, records, clear=True),
            patch.object(type(runtime.config), "resource_payload", return_value=resources),
            patch.object(runtime.modules, "disable", side_effect=disable),
            patch.object(runtime.modules, "enable", side_effect=enable),
            patch.object(runtime.modules, "apply_settings", side_effect=apply),
            patch.object(runtime.engine, "run_plan", return_value=RunState.COMPLETED) as run,
        ):
            error = self.request(
                "modules/a/settings",
                dict(idempotency_key="conflict", settings={"resource": "Y"}),
                409,
            )
            self.assertEqual(error["error"]["code"], "VISA_RESOURCE_CONFLICT")
            job = dict(
                self.job,
                idempotency_key="ordered",
                sync_disable_unspecified=True,
                modules={"a": {"resource": "Y"}, "b": {"resource": "Z"}, "meter": {}},
            )
            fail = False
            self.request("jobs", job, 202)
            result = self.decide(self.review())
            self.assertEqual(result["state"], "completed")
            self.assertEqual(
                calls, [("disable", "old"), ("enable", "meter"), ("apply", "b"), ("apply", "a")]
            )
            self.assertEqual(result["mutated_modules"], ["old", "meter", "b", "a"])
            run.assert_awaited_once()
            fail = True
            job.update(
                idempotency_key="failed-step",
                modules={"a": {"resource": "X"}, "b": {"resource": "Y"}},
            )
            self.request("jobs", job, 202)
            review = self.review()
            with self.assertRaises(InstrumentError):
                self.decide(review)
            result = self.request("jobs/" + review.job_id)
            self.assertEqual(result["state"], "failed")
            self.assertEqual(result["code"], "CONFIGURE_FAILED")
            self.assertEqual(result["completed_steps"], [dict(action="disable", module_id="meter")])
            self.assertEqual(result["failed_step"]["module_id"], "a")
            self.assertEqual(result["mutated_modules"], ["meter"])
            self.assertEqual(result["unknown_state_modules"], ["a"])
            self.assertEqual(calls[4:], [("disable", "meter"), ("apply", "a")])
            run.assert_awaited_once()

    def test_deferred_frozen_scan_is_expanded_once(self):
        mid = "tutorial_resistance"
        self.addCleanup(lambda: self.runtime.disable_module(mid).result(5))
        child = self.root / "sequences/scan.seq"
        child.parent.mkdir(exist_ok=True)
        child.write_text(
            'T Module Scan "tutorial_resistance" "scan_current" '
            '{"points":["1 mA","2 mA"],"settle_seconds":0}\n'
            "T     Measure\nT End Scan\nT End Sequence\n"
        )
        job = dict(
            self.job,
            modules=HALL["modules"],
            idempotency_key="scan",
            sequence_text="T Call Sequence sequences/scan.seq\nT End Sequence\n",
        )
        report = self.request("jobs", job, 202)
        self.assertIn(f"scan:{mid}.scan_current", report["deferred_checks"])
        apply = self.runtime.modules.apply_settings

        async def change_file(*args):
            child.unlink()
            await apply(*args)

        with (
            patch.object(self.runtime.modules, "apply_settings", side_effect=change_file),
            patch(
                "labcontrol.sequence.engine.resolve_module_scan_points",
                wraps=resolve_module_scan_points,
            ) as expand,
        ):
            result = self.decide(self.review())
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["deferred_checks"], [])
        self.assertEqual(result["scan_points"], 2)
        expand.assert_called_once()

    def test_bad_deferred_commands_and_software_limits_block_first_move(self):
        mid = "tutorial_resistance"
        runtime = self.runtime
        record = runtime.modules.records[mid]
        apply = runtime.modules.apply_settings

        async def configure(*args):
            await apply(*args)
            record.sequence_commands = tuple(
                replace(
                    spec,
                    point_unit="A",
                    scan_modes=("Linear", "List") if spec.kind == "scan" else (),
                    point_limits=ModulePointLimitSpec(
                        field="current", setting="cap", symmetric=True
                    ),
                )
                for spec in record.sequence_commands
            )
            if confirmed:
                record.confirmed_settings = {"cap": "1 mA"}
                record.settings_confirmation = "declared_effective"

        command = 'T Module Command "tutorial_resistance" "set_current" '
        scan = 'T Module Scan "tutorial_resistance" "scan_current" '
        for n, (line, confirmed, code) in enumerate(
            (
                (command + "{}", False, "INVALID_MODULE_COMMAND"),
                (
                    scan + '{"points":[],"settle_seconds":0}\nT End Scan',
                    True,
                    "INVALID_MODULE_COMMAND",
                ),
                (
                    command + '{"current":"2 mA","settle_seconds":0}',
                    False,
                    "SOFTWARE_LIMIT_UNCONFIRMED",
                ),
                (
                    scan + '{"point_mode":"List","points":["2 mA"],"settle_seconds":0}\nT End Scan',
                    True,
                    "SOFTWARE_LIMIT_EXCEEDED",
                ),
                (
                    scan + '{"point_mode":"Linear","start":"0 A","stop":"1 mA",'
                    '"steps":3,"settle_seconds":0}\nT End Scan',
                    True,
                    "SOFTWARE_LIMIT_EXCEEDED",
                ),
            )
        ):
            with (
                self.subTest(line=line),
                patch.object(runtime.modules, "apply_settings", side_effect=configure),
                patch.object(runtime.engine, "run_plan") as run,
                patch.object(runtime.instruments, "set_target") as move,
                patch("labcontrol.sequence.engine.resolve_module_scan_points",
                      return_value=["0 A", "2 mA", "1 mA"]),
            ):
                job = dict(
                    self.job,
                    modules=HALL["modules"],
                    idempotency_key=f"deferred-{n}",
                    sequence_text=f"T Set Temperature 5 K at 5 K/min\n{line}\nT End Sequence\n",
                )
                self.request("jobs", job, 202)
                review = self.review()
                try:
                    with self.assertRaises(ApiError) as error:
                        self.decide(review)
                    self.assertEqual(error.exception.code, code)
                    result = self.request("jobs/" + review.job_id)
                    self.assertEqual(result["state"], "failed")
                    self.assertEqual(result["failed_step"]["action"], "secondary_preflight")
                    self.assertEqual(result["mutated_modules"], [mid])
                    self.assertEqual(len(result["completed_steps"]), 2)
                    move.assert_not_awaited()
                    run.assert_not_awaited()
                finally:
                    runtime.disable_module(mid).result(5)

    def test_disk_error_after_apply_is_terminal(self):
        mid = "tutorial_resistance"
        runtime = self.runtime
        for standalone in (False, True):
            if standalone:
                runtime.enable_module(mid).result(10)
                path, job = f"modules/{mid}/settings", dict(settings=HALL["modules"][mid])
            else:
                path, job = "jobs", dict(self.job, modules=HALL["modules"])
            job["idempotency_key"] = f"save-error-{standalone}"
            self.request(path, job, 202)
            review = self.review()
            try:
                with (
                    patch("labcontrol.runtime.save_settings", side_effect=OSError("disk full")),
                    patch.object(runtime.engine, "run_plan") as run,
                    self.assertRaises(ApiError),
                ):
                    self.decide(review)
                run.assert_not_awaited()
                result = self.request(path, job)
                self.assertEqual(result["code"], "MODULE_SETTINGS_SAVE_FAILED")
                self.assertEqual(result["state"], "failed")
                self.assertTrue(result["hardware_applied"])
                self.assertFalse(result["disk_persisted"])
                self.assertEqual(result["mutated_modules"], [mid])
                self.assertEqual(result["failed_step"]["module_id"], mid)
                self.assertTrue(
                    any(
                        e.code == result["code"] and e.severity is Severity.ERROR
                        for e in runtime.events.recent_events(100)
                    )
                )
            finally:
                runtime.disable_module(mid).result(5)

    def test_one_local_decision_per_key(self):
        self.request("jobs", self.job, 400)
        with patch.object(self.runtime, "approval_ui", False):
            self.request("jobs", self.job, 403, {"Idempotency-Key": "no-ui"})
        with ThreadPoolExecutor(3) as pool:
            reports = list(
                pool.map(
                    lambda _: self.request("jobs", self.job, 202, {"Idempotency-Key": "reject"}),
                    range(3),
                )
            )
        self.assertEqual(len({r["job_id"] for r in reports}), 1)
        self.assertIsNone(reports[0]["run_instance_id"])
        self.assertEqual(reports[0]["state"], "awaiting_approval")
        review = self.review()
        url = "jobs/" + review.job_id
        for path in (url + "/approve", url + "/reject"):
            self.request(path, {}, 403)
        for key in ("busy", "reject"):
            self.request("jobs", dict(self.job, idempotency_key=key, name="other"), 409)
        with self.assertRaises(ApiError):
            self.decide(replace(review, nonce="wrong"))
        self.assertEqual(self.decide(review, False)["state"], "rejected")
        with self.assertRaises(ApiError):
            self.decide(review)
        self.assertEqual(self.request(url)["state"], "rejected")
        self.assertEqual(
            self.request("jobs", self.job, 200, {"Idempotency-Key": "reject"}), self.request(url)
        )

    def test_concurrent_approval_is_consumed_once(self):
        job = dict(self.job, idempotency_key="double-click")
        self.request("jobs", job, 202)
        review = self.review()
        with ThreadPoolExecutor(2) as pool, patch.object(
            self.runtime.engine, "run_plan", return_value=RunState.COMPLETED
        ) as execute:
            futures = [pool.submit(self.decide, review) for _ in range(2)]
            errors = [future.exception() for future in futures]
        self.assertEqual(errors.count(None), 1)
        self.assertEqual([e.code for e in errors if e is not None], ["APPROVAL_INVALID"])
        execute.assert_awaited_once()

    def test_expiry(self):
        service = self.runtime.local_api.service
        api = replace(service.config.api, approval_ttl_seconds=75)
        with patch.object(service, "config", replace(service.config, api=api)):
            start = time.time()
            report = self.request("jobs", dict(self.job, idempotency_key="configured-ttl"), 202)
            self.assertLessEqual(start + 75, report["expires_at"])
            self.assertLessEqual(report["expires_at"], time.time() + 75)
            self.decide(self.review(), False)
        job = dict(self.job, idempotency_key="timeout", ttl_seconds=60)
        report = self.request("jobs", job, 202)
        review = self.review()
        with patch("labcontrol.api.approvals.time.time", return_value=report["expires_at"]):
            self.assertEqual(self.decide(review)["state"], "expired")
        self.assertEqual(self.request("jobs", job)["state"], "expired")
        report = self.request("jobs", dict(job, idempotency_key="expired-poll"), 202)
        review = self.review()
        with patch("labcontrol.api.approvals.time.time", return_value=report["expires_at"]):
            self.assertEqual(self.request("jobs/" + review.job_id)["state"], "expired")
            self.assertEqual(self.decide(review, False)["state"], "expired")

    def test_subsequence_change_invalidates_review(self):
        child = self.root / "sequences/stale.seq"
        child.parent.mkdir(exist_ok=True)
        child.write_text(self.job["sequence_text"])
        job = dict(
            self.job,
            idempotency_key="drift",
            sequence_text="T Call Sequence sequences/stale.seq\nT End Sequence\n",
        )
        self.request("jobs", job, 202)
        review = self.review()
        child.write_text("T End Sequence\n")
        with patch.object(self.runtime.engine, "run_plan") as execute, self.assertRaises(ApiError):
            self.decide(review)
        execute.assert_not_called()
        self.assertEqual(self.request("jobs", job)["code"], "APPROVAL_STALE")

    def test_approved_nested_measurement_and_replay(self):
        mid = "tutorial_resistance"
        self.runtime.enable_module(mid).result(10)
        self.addCleanup(lambda: self.runtime.disable_module(mid).result(5))
        self.runtime.apply_module_settings(mid, HALL["modules"][mid]).result(5)
        child = self.root / "sequences/approved.seq"
        child.parent.mkdir(exist_ok=True)
        child.write_text(self.job["sequence_text"])
        job = dict(
            self.job,
            idempotency_key="once",
            sequence_text="T Set Datafile create approved.dat\nT Call Sequence sequences/approved.seq\nT End Sequence\n",
        )
        report = self.request("jobs", job, 202)
        review = self.review()
        original = self.runtime.engine.prepare_plan

        async def prepare(*args, **kwargs):
            child.unlink()
            return await original(*args, **kwargs)

        with patch.object(self.runtime.engine, "prepare_plan", prepare):
            result = self.decide(review)
        self.assertEqual(result["state"], "completed")
        self.assertTrue(result["run_instance_id"])
        self.assertEqual(self.request("jobs/" + report["job_id"]), result)
        self.assertEqual(self.request("jobs", job), result)
        summary = self.request("runs/" + result["run_id"] + "/data/summary?file=approved.dat")
        self.assertEqual(summary["committed_rows"], 4)
        self.assertNotIn(review.nonce, json.dumps(result))

    def test_stop_during_recheck(self):
        service = self.runtime.local_api.service
        self.request("jobs", dict(self.job, idempotency_key="stop"), 202)
        review = self.review()
        entered, release = Event(), Event()

        def wait_for_stop(_):
            entered.set()
            self.assertTrue(release.wait(5))

        with patch.object(service, "recheck", wait_for_stop), patch.object(
            self.runtime.engine, "run_plan"
        ) as execute:
            future = self.runtime._submit(service.decide(review, True))
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.request("jobs/" + review.job_id)["state"], "preparing")
                self.runtime.stop_sequence()
            finally:
                release.set()
            self.assertEqual(future.result(5)["state"], "stopped")
            execute.assert_not_called()

    def test_fatal_error_during_secondary_preflight_fails_job(self):
        runtime = self.runtime
        build_plan = runtime.engine._build_plan

        def fail_during_planning(document, stop, frozen_calls):
            runtime.inject_event(Severity.ERROR, "PLAN_FAULT", "Planning failed")
            self.assertTrue(stop.wait(5))
            return build_plan(document, stop, frozen_calls)

        self.request("jobs", dict(self.job, idempotency_key="plan-fault"), 202)
        review = self.review()
        self.addCleanup(runtime.resolve_event, "simulation", "PLAN_FAULT", "manual")
        with patch.object(runtime.engine, "_build_plan", fail_during_planning):
            with self.assertRaises(ApiError):
                self.decide(review)
        result = self.request("jobs/" + review.job_id)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["code"], "SECONDARY_PREFLIGHT_FAILED")
        self.assertEqual(result["failed_step"], {"action": "secondary_preflight"})

    def test_final_checks_block_dispatch(self):
        approvals = self.runtime.local_api.service.approvals

        def expire_before_dispatch():
            if self.runtime.phase is RuntimePhase.STARTING:
                raise ApiError("APPROVAL_EXPIRED", "Run request expired", 409)

        def fail_final_preparation():
            if self.runtime.phase is RuntimePhase.STARTING:
                raise InstrumentError("Preparation failed", "PREPARATION_ERROR")

        for code, failure in (
            ("APPROVAL_EXPIRED", patch.object(Review, "check_time", side_effect=expire_before_dispatch)),
            ("APPROVAL_STALE", patch("labcontrol.runtime.module_digest", return_value="changed")),
            ("PREPARATION_ERROR", patch.object(self.runtime, "_check_preparation", fail_final_preparation)),
        ):
            with self.subTest(code=code):
                job = dict(self.job, idempotency_key=f"final-{code}")
                self.request("jobs", job, 202)
                review = self.review()
                with (
                    failure,
                    patch.object(approvals, "change", wraps=approvals.change) as change,
                    patch.object(self.runtime.engine, "run_plan") as execute,
                    self.assertRaises((ApiError, InstrumentError)) as error,
                ):
                    self.decide(review)
                self.assertEqual(error.exception.code, code)
                self.assertNotIn("dispatched", [call.args[1] for call in change.call_args_list])
                execute.assert_not_called()
                self.assertEqual(self.request("jobs", job)["code"], code)

    def test_stop_during_dispatch_commit(self):
        approvals = self.runtime.local_api.service.approvals
        self.request("jobs", dict(self.job, idempotency_key="stop-dispatch"), 202)
        review = self.review()
        change = approvals.change

        def stop_on_dispatch(review, state, **kw):
            if state == "dispatched":
                self.runtime.stop_sequence()
            return change(review, state, **kw)

        with patch.object(approvals, "change", stop_on_dispatch), patch.object(
            self.runtime.engine, "run_plan"
        ) as execute:
            self.assertEqual(self.decide(review)["state"], "stopped")
            execute.assert_not_called()

    def test_restart_recovery_never_replays(self):
        service = self.runtime.local_api.service
        for dispatched in (False, True):
            job = dict(self.job, idempotency_key=f"restart-{dispatched}")
            self.request("jobs", job, 202)
            review = self.review()
            with self.assertRaises(sqlite3.OperationalError):
                RunApprovals(service.db)
            if dispatched:
                service.approvals.change(review, "approved")
                service.approvals.change(review, "preparing", run_instance_id="pending")
                service.approvals.change(review, "dispatched")
            service.approvals.recover()
            result = self.request("jobs/" + review.job_id)
            if dispatched:
                self.assertEqual(result["state"], "result_unknown")
                self.assertEqual(
                    self.request("jobs", job, 409)["error"]["code"], "COMMAND_RESULT_UNKNOWN"
                )
            else:
                self.assertEqual(result["state"], "cancelled_on_restart")
                self.assertEqual(self.request("jobs", job), result)
            with self.assertRaises(ApiError):
                self.decide(review)

    def test_module_change_invalidates_review(self):
        job = dict(self.job, idempotency_key="module-change")
        self.request("jobs", job, 202)
        review = self.review()
        mid = "tutorial_resistance"
        self.runtime.enable_module(mid).result(10)
        self.addCleanup(lambda: self.runtime.disable_module(mid).result(5))
        self.runtime.apply_module_settings(mid, HALL["modules"][mid]).result(5)
        with self.assertRaises(ApiError) as error:
            self.decide(review)
        self.assertEqual(error.exception.code, "APPROVAL_STALE")
        self.assertIsNone(self.request("jobs", job)["run_id"])

    def test_dispatch_commit_failure_blocks_run(self):
        service = self.runtime.local_api.service
        job = dict(self.job, idempotency_key="db-failure")
        self.request("jobs", job, 202)
        review = self.review()
        change = service.approvals.change

        def fail_dispatch(review, state, **kw):
            if state == "dispatched":
                raise sqlite3.OperationalError("cannot commit")
            return change(review, state, **kw)

        with patch.object(service.approvals, "change", fail_dispatch), patch.object(
            self.runtime.engine, "run_plan"
        ) as execute, self.assertRaises(sqlite3.OperationalError):
            self.decide(review)
        execute.assert_not_called()
        self.assertEqual(self.request("jobs", job)["state"], "failed")


class AutoRunTests(ApiFixture):
    mode = "auto_run"
    job = {"action": "run", "sequence_text": "T Measure\nT End Sequence\n"}
    mid = "tutorial_resistance"

    def finished(self, report):
        deadline = time.monotonic() + 12
        while self.request("status")["phase"] != "idle":
            self.assertLess(time.monotonic(), deadline, report)
            time.sleep(0.02)
        self.assertIsNone(self.runtime.instruments._control_owner)
        return self.request("jobs/" + report["job_id"])

    def test_system_columns_and_nested_datafiles(self):
        job = dict(self.job, action="preflight", sequence_text="F Measure\nT End Sequence")
        self.assertFalse(self.request("jobs", job)["warnings"])
        for path in ("rawdata/test.dat", "configuration/x.dat", "module_settings/x.dat", "events.dat"):
            seq = f"T Set Datafile create {path}\nT End Sequence"
            error = self.request("jobs", dict(job, sequence_text=seq), 422)["error"]
            self.assertEqual(error["code"], "DATAFILE_FORBIDDEN")
        names = [f"day1/{folder}/hall.dat" for folder in ("rawdata", "configuration", "module_settings")]
        seq = "".join(f"T Set Datafile create {name}\nT Measure\n" for name in names) + "T End Sequence"
        report = self.request("jobs", dict(job, sequence_text=seq))
        self.assertEqual([w["code"] for w in report["warnings"]], ["NO_ENABLED_MODULES"])
        result = self.finished(self.request("jobs", dict(
            self.job, sequence_text=seq, idempotency_key="nested-dat"
        ), 202))
        self.assertEqual(result["state"], "completed")
        route = "runs/" + result["run_id"]
        files = {f["path"] for f in self.request(route)["files"]}
        for name in names:
            self.assertIn(name, files)
            data, _ = self.request(route + "/files/" + name)
            self.assertIn(b"[Data]", data)
            summary = self.request(route + "/data/summary?file=" + name)
            self.assertEqual(summary["columns"], report["expected_columns"])
            self.assertEqual(summary["committed_rows"], 1)
        error = self.request(route + "/files/configuration/general.toml", status=403)["error"]
        self.assertEqual(error["code"], "FILE_FORBIDDEN")

    def test_first_enable_validates_deferred_settings_schema_before_apply(self):
        mid = "tutorial_resistance"
        cfg = self.runtime.config
        settings_path = cfg.resolve_project_path(cfg.modules.data_directory) / mid / "settings.toml"
        settings_path.unlink(missing_ok=True)
        self.assertFalse(self.runtime.modules.records[mid].enabled)
        self.addCleanup(lambda: self.runtime.disable_module(mid).result(5))
        result = self.finished(
            self.request(
                "jobs",
                dict(
                    self.job,
                    sequence_text="T Measure\nT End Sequence",
                    modules={mid: {"base_resistance": 200.0}},
                    idempotency_key="first-enable-typo",
                ),
                202,
            )
        )
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["code"], "INVALID_MODULE_SETTINGS")
        self.assertEqual(result["failed_step"]["action"], "required_apply")
        self.assertIsNone(result["run_id"])
        self.assertEqual(self.runtime.modules.records[mid].settings_state, "unapplied")
        self.assertFalse(settings_path.exists())

    def test_auto_run_after_invalid_sequence_still_checks_instrument_errors(self):
        self.runtime.events.report(Severity.ERROR, "instrument:meter", "FAULT", "meter fault")
        job = dict(self.job, idempotency_key="corrected")
        try:
            self.fail_missing_subsequence()
            self.assertEqual(self.request("jobs", job, 409)["error"]["code"], "PREPARATION_ERROR")
        finally:
            self.runtime.events.resolve("instrument:meter", "FAULT")
        self.assertEqual(self.finished(self.request("jobs", job, 202))["state"], "completed")

    def test_headless_run_orders_modules_and_rechecks_scan(self):
        runtime = self.runtime
        self.assertFalse(runtime.approval_ui)
        old = ModuleRuntimeRecord(replace(runtime.module_descriptors[0], id="old"))
        self.enterContext(patch.dict(runtime.modules.records, old=old))
        runtime.enable_module("old").result(10)
        self.addCleanup(lambda: runtime.disable_module("old").result(5))
        self.addCleanup(lambda: runtime.disable_module(self.mid).result(5))
        job = dict(
            action="run",
            idempotency_key="orchestrate",
            sync_disable_unspecified=True,
            modules=HALL["modules"],
            sequence_text=(
                'T Module Scan "tutorial_resistance" "scan_current" '
                '{"points":["1 mA","2 mA"],"settle_seconds":0}\n'
                "T     Measure\nT End Scan\nT End Sequence\n"
            ),
        )
        with patch(
            "labcontrol.sequence.engine.resolve_module_scan_points",
            wraps=resolve_module_scan_points,
        ) as expand:
            start = time.time()
            report = self.request("jobs", job, 202)
            self.assertEqual(report["state"], "preparing")
            self.assertTrue(report["run_instance_id"])
            self.assertTrue(report["approval_fingerprint"])
            self.assertLessEqual(start + 300, report["expires_at"])
            self.assertLessEqual(report["expires_at"], time.time() + 300)
            self.assertEqual(report["ordered_execution_plan"]["to_disable"], ["old"])
            self.assertIn(f"scan:{self.mid}.scan_current", report["deferred_checks"])
            for action in ("approve", "reject"):
                error = self.request(f"jobs/{report['job_id']}/{action}", {}, 403)
                self.assertEqual(error["error"]["code"], "WRITE_FORBIDDEN")
            result = self.finished(report)
            expand.assert_called_once()
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["deferred_checks"], [])
        self.assertEqual(result["scan_points"], 2)
        self.assertTrue(result["run_id"])
        self.assertEqual(
            [(step["action"], step["module_id"]) for step in result["completed_steps"]],
            [("disable", "old"), ("enable", self.mid), ("required_apply", self.mid)],
        )
        self.assertEqual(self.request("jobs", job), result)
        error = self.request("jobs", dict(job, name="another"), 409)
        self.assertEqual(error["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")
        self.assertFalse(any(m.kind == "approval_request" for m in runtime.drain_messages()))

    def test_standalone_lease_and_replay(self):
        runtime = self.runtime
        service = runtime.local_api.service
        path = f"modules/{self.mid}/"
        self.addCleanup(lambda: runtime.disable_module(self.mid).result(5))
        entered, release = Event(), Event()
        recheck = service.recheck

        def block(review):
            entered.set()
            self.assertTrue(release.wait(8))
            return recheck(review)

        enable = dict(idempotency_key="enable")
        disable = dict(idempotency_key="disable")
        api = replace(service.config.api, job_ttl_seconds=80)
        with patch.object(service, "config", replace(service.config, api=api)), patch.object(
            service, "recheck", side_effect=block
        ) as check:
            try:
                start = time.time()
                with ThreadPoolExecutor(2) as pool:
                    reports = list(
                        pool.map(lambda _: self.request(path + "enable", enable, 202), range(2))
                    )
                self.assertTrue(entered.wait(5))
                check.assert_called_once()
                first, second = reports
                self.assertLessEqual(start + 80, first["expires_at"])
                self.assertLessEqual(first["expires_at"], time.time() + 80)
                self.assertEqual(first["job_id"], second["job_id"])
                self.assertEqual(first["state"], "preparing")
                self.assertTrue(first["run_instance_id"])
                self.assertEqual(first["run_instance_id"], runtime.instruments._control_owner)
                self.assertEqual(self.request("status")["job_id"], first["job_id"])
                for url, body in (
                    ("jobs", dict(self.job, idempotency_key="busy")),
                    (path + "disable", disable),
                ):
                    error = self.request(url, body, 409)
                    self.assertEqual(error["error"]["code"], "RUNTIME_BUSY")
                for future in (
                    runtime.run_sequence(SequenceDocument()),
                    runtime.disable_module(self.mid),
                ):
                    with self.assertRaises(InstrumentError) as exc:
                        future.result(2)
                    self.assertEqual(exc.exception.code, "RUNTIME_BUSY")
            finally:
                release.set()
            self.assertEqual(self.finished(first)["state"], "completed")
        settings = dict(idempotency_key="settings", settings=HALL["modules"][self.mid])
        for action, body in (("settings", settings), ("disable", disable)):
            with patch.object(runtime, "gui_dirty_modules", frozenset({self.mid, "other"})):
                error = self.request(path + action, body, 409)["error"]
                self.assertEqual(error["code"], "GUI_UNAPPLIED_EDITS")
                self.assertEqual(error["details"], {"modules": [self.mid]})
            with patch.object(runtime, "gui_dirty_modules", frozenset({"other"})):
                report = self.request(path + action, body, 202)
                self.assertEqual(report["state"], "preparing")
                self.assertTrue(report["run_instance_id"])
                result = self.finished(report)
            self.assertEqual(result["state"], "completed", result)
            self.assertIsNone(result["run_id"])
            self.assertEqual(self.request(path + action, body), result)
            if action == "settings":
                self.assertEqual(
                    self.request("capabilities")["modules"][0]["saved_settings"], body["settings"]
                )
        self.assertFalse(runtime.modules.records[self.mid].enabled)

    def test_rejections_do_not_reserve_key_or_lease(self):
        runtime = self.runtime
        service = runtime.local_api.service
        job = dict(self.job, idempotency_key="retry")

        def rejected(code):
            error = self.request("jobs", job, 409)["error"]
            self.assertEqual(error["code"], code)
            self.assertIsNone(runtime.run_instance_id)
            self.assertIsNone(runtime.job_id)
            self.assertEqual(runtime.phase, RuntimePhase.IDLE)
            with closing(sqlite3.connect(service.db)) as db:
                self.assertIsNone(db.execute("SELECT * FROM active_run").fetchone())
                self.assertIsNone(
                    db.execute(
                        "SELECT * FROM stage_keys WHERE key_sha256=?",
                        (digest(job["idempotency_key"]),),
                    ).fetchone()
                )
            return error

        runtime.events.report(Severity.ERROR, "test", "FAULT", "fault")
        try:
            rejected("PREPARATION_ERROR")
        finally:
            runtime.events.resolve("test", "FAULT")
        with patch.object(
            runtime.instruments,
            "ensure_run_ready",
            side_effect=InstrumentError("offline", "OFFLINE"),
        ):
            rejected("OFFLINE")
        with patch.object(runtime.instruments, "_event_response_target_locks", {"target"}):
            rejected("EVENT_RESPONSE_LOCKED")
        for obj, attr, value in (
            (runtime, "_in_flight_manual_ops", 1),
            (runtime, "_closing", True),
            (runtime.instruments, "_control_owner", "manual"),
        ):
            with patch.object(obj, attr, value):
                rejected("RUNTIME_BUSY")
        with patch.object(runtime, "gui_dirty_modules", frozenset({"z", "a"})):
            self.assertEqual(rejected("GUI_UNAPPLIED_EDITS")["details"], {"modules": ["a", "z"]})
        with patch("labcontrol.api.service.module_digest", return_value="changed"):
            rejected("APPROVAL_STALE")
        with patch.object(
            Review, "check_time", side_effect=ApiError("APPROVAL_EXPIRED", "expired", 409)
        ):
            rejected("APPROVAL_EXPIRED")
        with patch.object(
            service.approvals, "admit", side_effect=ApiError("RUNTIME_BUSY", "busy", 409)
        ):
            rejected("RUNTIME_BUSY")
        self.assertIsNone(runtime.instruments._control_owner)
        report = self.request("jobs", job, 202)
        self.assertEqual(self.finished(report)["state"], "completed")

    def test_pause_resume_stop(self):
        runtime = self.runtime
        entered, release = Event(), Future()

        async def wait_for_control(*args):
            entered.set()
            await asyncio.wait_for(asyncio.wrap_future(release), 10)

        job = dict(self.job, idempotency_key="controlled")
        with patch.object(runtime.engine, "_execute_commands", side_effect=wait_for_control):
            report = self.request("jobs", job, 202)
            try:
                self.assertTrue(entered.wait(5))
                target = dict(
                    run_instance_id=report["run_instance_id"],
                    job_id=report["job_id"],
                    ttl_seconds=5,
                )
                resume = dict(target, action="resume", idempotency_key="resume")
                error = self.request("control", resume, 409)
                self.assertEqual(error["error"]["code"], "INVALID_CONTROL_STATE")
                pause = dict(target, action="pause", idempotency_key="pause")
                self.assertEqual(self.request("control", pause)["phase"], "paused")
                self.assertEqual(self.request("jobs", job, 202)["state"], "paused")
                with patch("labcontrol.api.server.time", monotonic=lambda: -100):
                    error = self.request("control", resume, 409)
                    self.assertEqual(error["error"]["code"], "CONTROL_EXPIRED")
                with patch.object(runtime.engine, "state", RunState.RUNNING):
                    error = self.request("control", resume, 409)
                    self.assertEqual(error["error"]["code"], "INVALID_CONTROL_STATE")
                error = self.request("control", dict(resume, job_id="other"), 409)
                self.assertEqual(error["error"]["code"], "RUN_TARGET_MISMATCH")
                with patch.object(runtime.engine, "resume", wraps=runtime.engine.resume) as signal:
                    result = self.request("control", resume)
                    self.assertEqual(
                        (result["action"], result["phase"], result["state"]),
                        ("resume", "running", "completed"),
                    )
                    self.assertEqual(self.request("control", resume), result)
                    signal.assert_called_once()
                error = self.request("control", dict(resume, ttl_seconds=1), 409)
                self.assertEqual(error["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")
                self.assertEqual(self.request("jobs", job, 202)["state"], "running")
                stop = dict(target, action="stop", idempotency_key="stop")
                self.assertEqual(self.request("control", stop)["phase"], "stopping")
                self.assertEqual(self.request("jobs", job, 202)["state"], "stopping")
            finally:
                release.set_result(None)
            self.assertEqual(self.finished(report)["state"], "stopped")
            self.assertEqual(self.request("control", resume), result)

    def test_stop_immediately_after_admission(self):
        service = self.runtime.local_api.service
        release = Event()
        with patch.object(service, "recheck", side_effect=lambda _: release.wait(5)), patch.object(
            self.runtime.engine, "run_plan"
        ) as run:
            report = self.request("jobs", dict(self.job, idempotency_key="early-stop"), 202)
            try:
                stop = dict(
                    action="stop",
                    ttl_seconds=5,
                    idempotency_key="early",
                    run_instance_id=report["run_instance_id"],
                )
                self.assertEqual(self.request("control", stop)["phase"], "stopping")
            finally:
                release.set()
            self.assertEqual(self.finished(report)["state"], "stopped")
            run.assert_not_awaited()

    def test_restart_recovery(self):
        service = self.runtime.local_api.service
        with self.assertRaises(sqlite3.OperationalError):
            RunApprovals(service.db)

        async def interrupt(review):
            if dispatched:
                service.approvals.change(review, "dispatched")
            self.runtime._end_sequence()

        for dispatched in (False, True):
            job = dict(self.job, idempotency_key=f"restart-{dispatched}")
            with patch.object(service, "_execute", interrupt):
                report = self.request("jobs", job, 202)
                self.finished(report)
            service.approvals.recover()
            result = self.request("jobs/" + report["job_id"])
            if dispatched:
                self.assertEqual(result["state"], "result_unknown")
                self.assertEqual(
                    self.request("jobs", job, 409)["error"]["code"], "COMMAND_RESULT_UNKNOWN"
                )
            else:
                self.assertEqual(result["state"], "cancelled_on_restart")
                self.assertEqual(self.request("jobs", job), result)

        resume = dict(
            action="resume", run_instance_id="previous", ttl_seconds=5, idempotency_key="lost"
        )
        with closing(sqlite3.connect(service.db)) as db, db:
            db.execute(
                "INSERT INTO stage_keys(key_sha256,request_sha256,job_id) VALUES(?,?,?)",
                (digest("lost"), digest(["control", resume]), "lost"),
            )
            RunApprovals.record(
                db, "lost", "dispatched", {"action": "resume", "state": "result_unknown"}
            )
        service.approvals.recover()
        self.assertEqual(service.audit(1)["records"][0]["state"], "result_unknown")
        self.assertEqual(
            self.request("control", resume, 409)["error"]["code"], "COMMAND_RESULT_UNKNOWN"
        )


class ApiPolicyTests(unittest.TestCase):
    def test_settings_schema_types_bounds_and_choices(self):
        fields = [
            dict(name="n", type="int", required=True, minimum=1, exclusive_maximum=3),
            dict(name="mode", type="choice", choices=["a", "b"]),
            dict(name="on", type="bool"), dict(name="label", type="string", choices=["test"]),
            dict(name="x", type="float", exclusive_minimum=0, maximum=1, choices=[0.5, 1.0]),
        ]
        schema = _normalize_settings_schema(dict(fields=fields))
        validate_settings("demo", dict(n=1, mode="a", on=False, label="test", x=1), schema)
        for values in ({}, dict(n=True), dict(n=1.0), dict(n=3), dict(n=1, mode="c"),
                       dict(n=2, on=1), dict(n=2, label="other"), dict(n=2, x=True),
                       dict(n=2, x=0.75), dict(n=2, x=float("nan"))):
            with self.assertRaises(ApiError) as exc:
                validate_settings("demo", values, schema)
            self.assertEqual(exc.exception.code, "INVALID_MODULE_SETTINGS")
        for field in (fields[0], dict(name="y", type="bad"), dict(name="z", type="choice"),
                      dict(name="a", type="int", default=True),
                      dict(name="a", type="int", choices=["abc"]),
                      dict(name="a", type="float", maximum=10, choices=[99])):
            with self.assertRaises(TypeError):
                _normalize_settings_schema(dict(fields=fields + [field]))
        with self.assertRaises(TypeError):
            _normalize_settings_schema(dict(fields=fields, extra=True))

    def test_review_preserves_non_ascii_module_settings(self):
        plan = Mock(
            sources={},
            modules={"demo": {"settings_confirmation": "confirmed"}},
            settings={"demo": {"label": "样品温度"}},
        )
        result = dict(
            job_id="preview",
            approval_fingerprint="fp",
            initial_state_digest="state",
            total_steps=1,
            ordered_execution_plan={"to_disable": [], "ordered_apply_steps": []},
            deferred_checks=[],
        )
        review = Review.create(ApprovalTests.job, result, plan, received=0)
        self.assertIn("样品温度", dict(review.previews)["Active modules"])

    def test_overload_disconnect_still_closes_socket(self):
        from threading import Lock

        api = Mock(lock=Lock(), clients=set(range(16)))
        client = Mock()

        def disconnect(data):
            self.assertFalse(api.lock.locked())
            raise ConnectionResetError("peer closed")

        client.sendall.side_effect = disconnect
        OpenLabLocalAPI.process_request(api, client, None)
        api.shutdown_request.assert_called_once_with(client)
        api.pool.submit.assert_not_called()

    def test_session_deleted_before_waiting_for_shutdown(self):
        from threading import Lock

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "session"
            path.write_text("test")
            api = Mock(lock=Lock(), clients=set(), session_file=path)
            api.shutdown.side_effect = lambda: self.assertFalse(path.exists())
            OpenLabLocalAPI.close(api)

    def test_defaults_and_invalid_config(self):
        with tempfile.TemporaryDirectory() as root:
            config = write_simulated_configuration(Path(root))
            api = load_config(config).api
            self.assertEqual(api.local.mode, "off")
            self.assertEqual((api.job_ttl_seconds, api.approval_ttl_seconds), (300, 900))
            original = config.read_text(encoding="utf8")
            config.write_text(
                original
                + '\n[api]\nlocal.mode="auto_run"\njob_ttl_seconds=900\napproval_ttl_seconds=1',
                encoding="utf8",
            )
            api = load_config(config).api
            self.assertEqual(api.local.mode, "auto_run")
            self.assertEqual((api.job_ttl_seconds, api.approval_ttl_seconds), (900, 1))
            for option in [
                'local.mode="invalid"',
                *(
                    f"{field}={value}"
                    for field in ("job_ttl_seconds", "approval_ttl_seconds")
                    for value in ("0", "-1", "901", "true", "2.5", '"300"')
                ),
                'local.host="0.0.0.0"',
                'local.token="abc"',
                'inbox_directory="../bad"',
                'sequence_directories=["NUL"]',
                "local.port=true",
                "local.port=65536",
            ]:
                config.write_text(original + "\n[api]\n" + option, encoding="utf8")
                with self.subTest(option=option), self.assertRaises(ConfigurationError):
                    load_config(config)

    @unittest.skipUnless(os.name == "nt", "Windows ACL")
    def test_session_token(self):
        from labcontrol.api.files import credentials, open_read

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LOCALAPPDATA=root):
            path = write_simulated_configuration(Path(root))
            with path.open("a") as f:
                f.write('\n[api.local]\nmode="preflight_only"\ntoken_env=""\n')
            cfg = load_config(path)
            token, session = credentials(cfg, 12345)
            with open_read(Path(root).resolve(), session) as f:
                self.assertEqual(json.load(f)["token"].encode(), token)
            with self.assertRaises(FileExistsError):
                credentials(cfg, 12345)
            session.unlink()
            token2, session = credentials(cfg, 12345)
            self.assertNotEqual(token2, token)

    @unittest.skipUnless(os.name == "nt", "Windows ACL")
    def test_existing_unprotected_directory_is_refused(self):
        from labcontrol.api.windows import create_private

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root).resolve() / "OpenLab"
            directory.mkdir()
            path = directory / "test.json"
            with self.assertRaises(PermissionError):
                create_private(path, b"sample")
            self.assertFalse(path.exists())

    def test_lossy_import_warns(self):
        from PySide6.QtWidgets import QApplication, QMessageBox
        from labcontrol.ui.measurement_modules import ModuleWindow
        from labcontrol.measurement.manifest import ModuleDescriptor

        app = QApplication.instance() or QApplication([])
        mid = "tutorial_resistance"
        win = ModuleWindow(ModuleDescriptor(mid, "Tutorial", "0.1.1", ROOT / "modules" / mid), None)
        self.addCleanup(win.deleteLater)
        win.load_settings({**HALL["modules"][mid], "delay_seconds": 0.0004}, mark_unapplied=True)
        app.processEvents()
        warning = win.findChild(QMessageBox)
        self.assertTrue(warning.isVisible())
        warning.accept()
        # Finish modal focus changes before another window is created on this QApplication.
        app.processEvents()
        self.assertTrue(win.has_unapplied_edits())

    def test_migrations(self):
        modules = {
            k: dict(
                enabled=True,
                settings_state="applied",
                configurable=True,
                confirmed_settings=None,
                last_applied_request={"resource": v},
                saved_settings={},
                active_resources=[v],
                failure_retained_resources=[],
            )
            for k, v in (("a", "X"), ("b", "Y"))
        }
        resources = {v: {"address": v} for v in "XYZ"}
        job = {"modules": {"a": {"resource": "Y"}, "b": {"resource": "Z"}}}
        plan, _ = plan_modules(job, modules, resources)
        self.assertEqual([s["module_id"] for s in plan["ordered_apply_steps"]], ["b", "a"])
        job["modules"]["b"]["resource"] = "X"
        with self.assertRaises(ApiError) as exc:
            plan_modules(job, modules, resources)
        self.assertEqual(exc.exception.code, "VISA_SWAP_REQUIRES_DISABLE")
        plan, _ = plan_modules(
            {"modules": {}, "sync_disable_unspecified": True}, modules, resources
        )
        self.assertEqual(plan["to_disable"], ["a", "b"])
