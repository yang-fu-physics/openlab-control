from __future__ import annotations

import asyncio
import json
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from http.client import HTTPConnection
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tests.configuration_fixtures import write_simulated_configuration
from labcontrol.config import load_config, ConfigurationError
from labcontrol.runtime import RuntimeService
from labcontrol.instruments.base import InstrumentError
from labcontrol.models import RunState, RuntimePhase, Severity
from labcontrol.sequence.model import Command, CommandType, SequenceDocument
from labcontrol.sequence.parser import load_sequence
from labcontrol.sequence.module_settings import load_sequence_module_settings
from labcontrol.api.planning import ApiError, plan_modules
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
            cls.runtime.approval_ui = True
            cls.runtime.start()
        if cls.runtime.local_api is None:
            raise RuntimeError(
                [str(m) for m in cls.runtime.messages.queue if m.kind == "startup_error"]
            )
        cls.port = cls.runtime.local_api.server_port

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
        for path in ["control", "jobs", "jobs/abc/approve", "modules/tutorial_resistance/enable"]:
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
        self.assertEqual(report, self.request("jobs/" + report["job_id"]))
        staged = self.request("jobs", {**HALL, "action": "stage"})
        self.assertEqual(staged["approval_fingerprint"], report["approval_fingerprint"])
        self.assertEqual(
            load_sequence_module_settings(Path(staged["sequence_path"])).settings, HALL["modules"]
        )
        self.assertFalse(self.runtime.modules.records["tutorial_resistance"].enabled)
        self.assertIn(staged["job_id"], [r["job_id"] for r in self.request("audit")["records"]])

    def test_invalid(self):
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

    def test_module_state_and_measurement(self):
        mid = "tutorial_resistance"
        static = self.request("capabilities")["static_config_sha256"]
        self.runtime.enable_module(mid).result(10)
        try:
            before = self.request("capabilities")["modules"][0]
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
            self.assertEqual(summary["committed_rows"], 4)
            self.assertEqual(len(summary["tail"]), 2)
        finally:
            self.runtime.disable_module(mid).result(5)
        self.assertIsNone(self.request("capabilities")["modules"][0]["last_applied_request"])

    def test_invalid_late_scan_prevents_first_apply(self):
        runtime = self.runtime
        doc = SequenceDocument(
            [
                Command(CommandType.MEASURE),
                Command(CommandType.SCAN_TEMPERATURE, {"start": 300, "stop": 10, "steps": 0}),
            ]
        )
        with patch.object(runtime.modules, "apply_settings") as apply:
            try:
                result = runtime.run_sequence(doc, {"a": {}}, apply_modules=("a",)).result(3)
                self.assertEqual(result, RunState.FAULTED)
                apply.assert_not_awaited()
                self.assertEqual(self.request("status")["phase"], "idle")
            finally:
                resolved = runtime.events.resolve(
                    "sequence", "INVALID_SEQUENCE_PARAMETER", CommandType.SCAN_TEMPERATURE.value
                )
                self.assertIsNotNone(resolved)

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
        path.write_text("invalid = [")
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
        with patch.object(service, "capabilities", side_effect=AssertionError("must replay")):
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

    def test_one_local_decision_per_key(self):
        self.request("jobs", self.job, 400)
        with patch.object(self.runtime, "approval_ui", False):
            self.request("jobs", self.job, 403, {"Idempotency-Key": "no-ui"})
        self.request("jobs", dict(HALL, action="run", idempotency_key="setup"), 409)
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
        for path in (url + "/approve", url + "/reject", "control"):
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


class ApiPolicyTests(unittest.TestCase):
    def test_review_preserves_non_ascii_module_settings(self):
        plan = Mock(
            sources={},
            modules={"demo": {"settings_confirmation": "confirmed"}},
            settings={"demo": {"label": "样品温度"}},
        )
        result = dict(job_id="preview", approval_fingerprint="fp", initial_state_digest="state", total_steps=1)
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
            self.assertEqual(load_config(config).api.local.mode, "off")
            original = config.read_text(encoding="utf8")
            for option in [
                'local.mode="auto_run"',
                'local.host="0.0.0.0"',
                'local.token="abc"',
                'inbox_directory="../bad"',
                'sequence_directories=["NUL"]',
                "local.port=true",
                "local.port=65536",
            ]:
                config.write_text(original + "\n[api]\n" + option, encoding="utf8")
                with self.assertRaises(ConfigurationError):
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
