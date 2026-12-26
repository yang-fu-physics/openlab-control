from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from http.client import HTTPConnection
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tests.configuration_fixtures import write_simulated_configuration
from labcontrol.config import load_config, ConfigurationError
from labcontrol.runtime import RuntimeService
from labcontrol.models import RunState
from labcontrol.sequence.parser import load_sequence
from labcontrol.sequence.module_settings import load_sequence_module_settings
from labcontrol.api.planning import ApiError, plan_modules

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


class LocalApiTests(unittest.TestCase):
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
            f.write(
                '\n[api.local]\nmode="preflight_only"\nport=0\ntoken_env="OPENLAB_TEST_TOKEN"\n'
            )
        with patch.dict(os.environ, OPENLAB_TEST_TOKEN=TOKEN):
            cls.runtime = RuntimeService(load_config(config))
            cls.addClassCleanup(cls.runtime.shutdown)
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


class ApiPolicyTests(unittest.TestCase):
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
        warning = win.findChild(QMessageBox)
        self.assertTrue(warning.isVisible())
        warning.accept()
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
