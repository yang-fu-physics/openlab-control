"""Optional OpenLab MCP stdio bridge for a local API or one relay station."""

import argparse
import http.client
import json
import math
import os
import re
import ssl
import sys
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

TEXT = {"type": "string"}
OBJECT = {"type": "object"}
TTL = {"type": "integer", "minimum": 1, "maximum": 900}
SEQUENCE = dict(
    sequence_text=TEXT,
    name=TEXT,
    modules=OBJECT,
    module_versions=OBJECT,
    sync_disable_unspecified={"type": "boolean"},
)
JOBS = {"preflight_job": "preflight", "stage_job": "stage", "submit_run": "run"}


def tool(suffix, description, required=(), **properties):
    return dict(
        name="openlab_" + suffix,
        description=description,
        inputSchema=dict(
            type="object",
            properties=properties,
            required=list(required),
            additionalProperties=False,
        ),
    )


TOOLS = [
    tool("get_status", "Read station status, including online state and run instance."),
    tool("get_capabilities", "Read station mode, instruments and module capabilities."),
    tool(
        "get_audit",
        "Read recent API audit records.",
        limit={"type": "integer", "minimum": 1, "maximum": 500},
    ),
    tool(
        "get_events",
        "Read recent station events.",
        active_only={"type": "boolean"},
        limit={"type": "integer", "minimum": 1, "maximum": 500},
    ),
    tool(
        "list_runs",
        "List runs and managed files, newest first.",
        cursor=TEXT,
        limit={"type": "integer", "minimum": 1, "maximum": 100},
    ),
    tool("get_run", "Read one run and its managed files.", ("run_id",), run_id=TEXT),
    tool(
        "get_run_summary",
        "Read DAT columns, committed counts and up to 200 trailing rows.",
        ("run_id", "file"),
        run_id=TEXT,
        file=TEXT,
        tail={"type": "integer", "minimum": 0, "maximum": 200},
    ),
    tool("preflight_job", "Validate SEQ and review the plan.", ("sequence_text",), **SEQUENCE),
    tool(
        "stage_job",
        "Save a SEQ draft for review.",
        ("sequence_text",),
        **SEQUENCE,
        idempotency_key=TEXT,
    ),
    tool(
        "submit_run",
        "Submit SEQ for approval or execution. May operate hardware.",
        ("sequence_text", "idempotency_key"),
        **SEQUENCE,
        idempotency_key=TEXT,
        ttl_seconds=TTL,
    ),
    tool("get_job", "Read a job report.", ("job_id",), job_id=TEXT),
    tool(
        "module_write",
        "Enable, disable or apply settings to a module. May operate hardware.",
        ("module_id", "action", "idempotency_key"),
        module_id=TEXT,
        action={"type": "string", "enum": ["enable", "disable", "settings"]},
        idempotency_key=TEXT,
        settings=OBJECT,
        module_version=TEXT,
        ttl_seconds=TTL,
    ),
    tool(
        "control_run",
        "Pause, resume or stop the specified run instance.",
        ("action", "run_instance_id", "ttl_seconds", "idempotency_key"),
        action={"type": "string", "enum": ["pause", "resume", "stop"]},
        run_instance_id=TEXT,
        ttl_seconds=TTL,
        idempotency_key=TEXT,
        job_id=TEXT,
    ),
]


def endpoint(name, arguments):
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if (
        not schema
        or not isinstance(arguments, dict)
        or not arguments.keys() >= set(schema["required"])
    ):
        raise ValueError("Unknown tool or missing arguments")
    types = {"string": str, "boolean": bool, "integer": int, "object": dict}
    for key, value in arguments.items():
        spec = schema["properties"].get(key)
        if (
            not spec
            or type(value) is not types[spec["type"]]
            or ("enum" in spec and value not in spec["enum"])
            or ("minimum" in spec and not spec["minimum"] <= value <= spec["maximum"])
        ):
            raise ValueError("Invalid tool argument")
        if key in ("job_id", "module_id", "run_id") and (
            not value or value in (".", "..") or "/" in value or "\\" in value
        ):
            raise ValueError("Invalid path segment")
    args = arguments.copy()
    action = name.removeprefix("openlab_")
    if action in JOBS:
        return "/jobs", dict(action=JOBS[action], **args)
    if action == "control_run":
        return "/control", args
    if action == "module_write":
        return f'/modules/{quote(args.pop("module_id"), safe="")}/{args.pop("action")}', args
    if action == "get_job":
        return "/jobs/" + quote(args["job_id"], safe=""), None
    if action == "get_run":
        return "/runs/" + quote(args["run_id"], safe=""), None
    if action == "get_run_summary":
        path = f'/runs/{quote(args.pop("run_id"), safe="")}/data/summary'
    else:
        path = {
            "get_status": "/status",
            "get_capabilities": "/capabilities",
            "get_events": "/events",
            "get_audit": "/audit",
            "list_runs": "/runs",
        }[action]
    if "active_only" in args:
        args["active_only"] = str(args["active_only"]).lower()
    return path + ("?" + urlencode(args) if args else ""), None


class Bridge:
    def __init__(self, url, token, timeout):
        self.url = urlsplit(url)
        if (
            not self.url.hostname
            or self.url.username is not None
            or self.url.query
            or self.url.fragment
            or self.url.port == 0
            or re.search(r"[\s\\]", url)
            or not (
                self.url.scheme == "https"
                or (self.url.scheme == "http" and self.url.hostname in ("127.0.0.1", "::1"))
            )
        ):
            raise ValueError("Expected HTTPS or numeric loopback HTTP API URL")
        if not re.fullmatch(r"[!-~]{32,256}", token):
            raise ValueError("Invalid API token")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid API timeout")
        self.token, self.timeout = token, timeout
        if self.url.scheme == "https":
            self.context = ssl.create_default_context()
            self.context.minimum_version = ssl.TLSVersion.TLSv1_2

    def request(self, path, body):
        url = self.url
        if url.scheme == "https":
            conn = http.client.HTTPSConnection(
                url.hostname, url.port, timeout=self.timeout, context=self.context
            )
        else:
            conn = http.client.HTTPConnection(url.hostname, url.port, timeout=self.timeout)
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        try:
            payload = (
                None
                if body is None
                else json.dumps(body, allow_nan=False, ensure_ascii=False).encode()
            )
            conn.request(
                "GET" if body is None else "POST", url.path.rstrip("/") + path, payload, headers
            )
            with conn.getresponse() as response:
                if 300 <= response.status < 400:
                    return True, {"error": {"code": "REDIRECT_REFUSED", "status": response.status}}
                limit = 2 * 1024 * 1024
                raw = response.read(limit + 1)
                if len(raw) > limit or response.length:
                    return True, {"error": {"code": "INVALID_RESPONSE_SIZE"}}
                return response.status >= 400, json.loads(raw.decode())
        finally:
            conn.close()

    def call(self, name, arguments):
        path, body = endpoint(name, arguments)
        try:
            failed, result = self.request(path, body)
            text = json.dumps(result, ensure_ascii=False, allow_nan=False)
            # Scrub even quotes and backslashes escaped inside a JSON string.
            text = text.replace(json.dumps(self.token)[1:-1], "[REDACTED]")
        except (http.client.HTTPException, OSError, ValueError, RecursionError, OverflowError):
            failed, text = True, '{"error":{"code":"API_REQUEST_FAILED"}}'
        return dict(content=[dict(type="text", text=text)], isError=failed)

    def handle(self, message):
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str)
            or type(message.get("id")) not in (str, int, type(None))
        ):
            return failure(None, -32600, "Invalid Request")
        if "id" not in message:
            return None
        key = message["id"]
        if self.token in str(key):
            return failure(None, -32600, "Invalid Request")
        params = {} if message.get("params") is None else message["params"]
        if not isinstance(params, dict):
            return failure(key, -32602, "Invalid params")
        match message["method"]:
            case "initialize":
                version = params.get("protocolVersion")
                if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                    version = "2025-06-18"
                result = dict(
                    protocolVersion=version,
                    capabilities={"tools": {}},
                    serverInfo=dict(name="openlab-mcp", version="1.0.0"),
                )
            case "ping":
                result = {}
            case "tools/list":
                result = {"tools": TOOLS}
            case "tools/call":
                arguments = {} if params.get("arguments") is None else params["arguments"]
                try:
                    result = self.call(params.get("name"), arguments)
                except ValueError:
                    return failure(key, -32602, "Invalid tool name or arguments")
            case _:
                return failure(key, -32601, "Method not found")
        return dict(jsonrpc="2.0", id=key, result=result)


def failure(key, code, message):
    return dict(jsonrpc="2.0", id=key, error=dict(code=code, message=message))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("OPENLAB_API_URL"))
    tokens = parser.add_mutually_exclusive_group()
    tokens.add_argument("--token-env", default="OPENLAB_API_TOKEN")
    tokens.add_argument("--token-file", type=Path)
    parser.add_argument(
        "--timeout", type=float, default=os.environ.get("OPENLAB_API_TIMEOUT", "35")
    )
    args = parser.parse_args(argv)
    if not args.url:
        parser.error("Set OPENLAB_API_URL or --url")
    try:
        token = (
            args.token_file.read_text("ascii").removesuffix("\n")
            if args.token_file
            else os.environ[args.token_env]
        )
        bridge = Bridge(args.url, token, args.timeout)
    except (ValueError, OSError, KeyError):
        parser.error("Invalid API URL, timeout or token source. HTTP requires 127.0.0.1 or [::1]")
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode())
        except (ValueError, RecursionError):
            reply = failure(None, -32700, "Parse error")
        else:
            reply = bridge.handle(message)
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply, allow_nan=False).encode() + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
