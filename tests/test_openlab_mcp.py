import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from labcontrol.models import RuntimePhase
from tests.configuration_fixtures import ROOT
from tests.test_relay_server_e2e import BASE, CLIENT, LOCAL, MODULE, WAIT, RelayFixture

SCRIPT = ROOT / "tools/openlab_mcp.py"


class MCPTests(RelayFixture):
    def connect(self, url, token, *, use_file=False):
        env = {**os.environ, "OPENLAB_API_TIMEOUT": "5"}
        for key in ("TEST_AGENT", "TEST_APPROVAL", "TEST_LOCAL"):
            del env[key]
        cmd = [sys.executable, "-I", "-S", str(SCRIPT)]
        if use_file:
            file = self.root / "token"
            file.write_text(token + "\n", encoding="ascii")
            cmd.extend(["--url", url, "--token-file", str(file), "--timeout", "8"])
        else:
            env.update(OPENLAB_API_TOKEN=token, OPENLAB_API_URL=url)
        self.token = token
        self.process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        )
        self.addCleanup(self.disconnect)
        self.serial = 0

    def disconnect(self):
        with self.process as proc:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            self.assertEqual(proc.stderr.read(), b"")
            self.assertEqual(proc.stdout.read(), b"")
            self.assertEqual(proc.returncode, 0)

    def rpc(self, method, params=None, *, notification=False, error=None):
        self.serial += 1
        message = dict(jsonrpc="2.0", method=method, params=params)
        if not notification:
            message["id"] = self.serial
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()
        if notification:
            return
        raw = self.process.stdout.readline()
        self.assertNotIn(self.token.encode(), raw)
        response = json.loads(raw)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], self.serial)
        if error:
            self.assertEqual(response["error"]["code"], error)
            return
        return response["result"]

    def call(self, name, /, *, failed=False, **kwargs):
        result = self.rpc("tools/call", dict(name="openlab_" + name, arguments=kwargs))
        self.assertEqual(result["isError"], failed, result)
        self.assertEqual(result["content"][0]["type"], "text")
        return json.loads(result["content"][0]["text"])

    def exercise(self):
        init = self.rpc("initialize", dict(protocolVersion="2025-03-26"))
        self.assertEqual(
            init,
            dict(
                protocolVersion="2025-03-26",
                capabilities={"tools": {}},
                serverInfo=dict(name="openlab-mcp", version="1.0.0"),
            ),
        )
        self.rpc("notifications/initialized", notification=True)
        self.assertEqual(self.rpc("ping"), {})
        tools = self.rpc("tools/list")["tools"]
        names = {
            "get_status",
            "get_capabilities",
            "get_events",
            "get_audit",
            "get_run",
            "list_runs",
            "get_run_summary",
            "preflight_job",
            "stage_job",
            "submit_run",
            "get_job",
            "module_write",
            "control_run",
        }
        self.assertEqual(len(tools), 13)
        self.assertEqual({t["name"] for t in tools}, {"openlab_" + name for name in names})
        self.assertTrue(all(t["inputSchema"]["additionalProperties"] is False for t in tools))
        self.rpc("unknown", error=-32601)
        for name, args in (
            ("approve", {}),
            ("reject", {}),
            ("get_run", dict(run_id="../x")),
            ("get_audit", dict(limit=0)),
            ("get_audit", dict(limit=501)),
            ("submit_run", {"sequence_text": WAIT}),
            ("preflight_job", dict(sequence_text=WAIT, action="run")),
            ("get_run_summary", dict(run_id="x", file="test.dat", tail=201)),
            ("module_write", dict(module_id="demo", action="approve", idempotency_key="a")),
        ):
            self.rpc("tools/call", dict(name="openlab_" + name, arguments=args), error=-32602)
        self.assertTrue(self.call("get_status")["online"])
        self.assertEqual(self.call("get_capabilities")["mode"], "auto_run")
        self.assertIn("events", self.call("get_events", active_only=False, limit=1))
        error = self.call("get_job", job_id="missing", failed=True)
        self.assertEqual(error["error"]["code"], "JOB_NOT_FOUND")
        seq = dict(sequence_text="T Remark 测量\nT Measure\n" + WAIT, name="sample")
        self.assertEqual(self.call("preflight_job", **seq)["state"], "preflight_ok")
        stage = self.call("stage_job", **seq, idempotency_key="draft")
        self.assertEqual(stage["state"], "staged")
        self.assertEqual(
            self.call("stage_job", **seq, idempotency_key="draft")["job_id"], stage["job_id"]
        )
        self.assertEqual(self.call("list_runs")["runs"], [])
        report = self.call("submit_run", **seq, idempotency_key="run", ttl_seconds=30)
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.RUNNING)
        self.assertEqual(self.call("get_job", job_id=report["job_id"])["state"], "running")
        paths = self.runtime.logger.paths
        self.wait_for(
            lambda: paths.data_file.read_bytes().split(b"[Data]")[-1].strip().count(b"\n") >= 1
        )
        stop = self.call(
            "control_run",
            action="stop",
            run_instance_id=report["run_instance_id"],
            job_id=report["job_id"],
            idempotency_key="stop",
            ttl_seconds=10,
        )
        self.assertEqual(stop["phase"], "stopping")
        self.wait_for(lambda: self.runtime.phase is RuntimePhase.IDLE)
        self.assertEqual(self.call("get_job", job_id=report["job_id"])["state"], "stopped")

        def synced():
            runs = self.call("list_runs", limit=1)["runs"]
            return runs and any(
                f["path"] == "experiment.dat" and f.get("eof", True) for f in runs[0]["files"]
            )

        self.wait_for(synced)
        run = self.call("get_run", run_id=paths.directory.name)
        self.assertEqual(run["run_id"], paths.directory.name)
        self.assertIn("experiment.dat", [file["path"] for file in run["files"]])
        self.assertEqual(len(self.call("get_audit", limit=1)["records"]), 1)
        self.assertGreater(len(self.call("get_audit")["records"]), 1)
        summary = self.call(
            "get_run_summary", run_id=paths.directory.name, file="experiment.dat", tail=1
        )
        self.assertEqual(len(summary["tail"]), 1)
        self.assertEqual(
            self.call(
                "get_run_summary", run_id=paths.directory.name, file="experiment.dat", tail=0
            )["tail"],
            [],
        )
        enabled = self.call(
            "module_write", module_id=MODULE, action="enable", idempotency_key="enable"
        )
        self.wait_for(
            lambda: self.call("get_job", job_id=enabled["job_id"])["state"] == "completed"
        )

    def test_local_stdio(self):
        self.start(module=True, local=True)
        self.connect(f"http://127.0.0.1:{self.runtime.local_api.server_port}/api/v1", LOCAL)
        self.exercise()

    def test_relay_stdio(self):
        self.start(module=True)
        self.connect(f"http://127.0.0.1:{self.relay.server_port}{BASE}", CLIENT, use_file=True)
        self.exercise()

    def test_blank_lines_and_null_parameters(self):
        self.connect(f"http://127.0.0.1:{self.relay.server_port}{BASE}", CLIENT)
        self.process.stdin.write(b"\n \t\r\n")
        self.assertEqual(self.rpc("ping", None), {})
        result = self.rpc("tools/call", dict(name="openlab_get_status", arguments=None))
        self.assertFalse(result["isError"])
        self.assertFalse(json.loads(result["content"][0]["text"])["online"])
        self.rpc("ping", [], error=-32602)
        self.rpc("tools/call", dict(name="openlab_get_status", arguments=[]), error=-32602)

    def test_plain_http_rejects_localhost(self):
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(SCRIPT), "--url", "http://localhost:18765/api/v1"],
            env={**os.environ, "OPENLAB_API_TOKEN": LOCAL},
            input=b"",
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"127.0.0.1", result.stderr)

    def test_redirect_size_parse_and_token_redaction(self):
        paths = []
        token = 'abc"\\' * 9

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                paths.append(self.path)
                if self.path.endswith("/status"):
                    self.send_response(307)
                    self.send_header("Location", "/leak")
                    self.end_headers()
                    return
                if self.path.endswith("/capabilities"):
                    raw = b" " * 2097152 + b"{}"
                elif self.path.endswith("/events"):
                    raw = b"invalid"
                else:
                    raw = json.dumps({"message": self.headers["Authorization"]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.shutdown)
        self.connect(f"http://127.0.0.1:{server.server_port}/api/v1", token)
        self.process.stdin.write(b"{broken\n")
        self.process.stdin.flush()
        self.assertEqual(json.loads(self.process.stdout.readline())["error"]["code"], -32700)
        for name, code in (
            ("get_status", "REDIRECT_REFUSED"),
            ("get_capabilities", "INVALID_RESPONSE_SIZE"),
            ("get_events", "API_REQUEST_FAILED"),
        ):
            self.assertEqual(self.call(name, failed=True)["error"]["code"], code)
        self.assertNotIn("/leak", paths)
        self.assertEqual(self.call("list_runs")["message"], "Bearer [REDACTED]")
