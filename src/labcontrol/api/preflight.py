"""Validate the effective call graph without importing or enabling a backend."""

from __future__ import annotations

import hashlib
import math
import re
import time
import tempfile
from datetime import datetime
from pathlib import Path

from .files import open_read
from .planning import ApiError, digest, plan_module_write, plan_modules
from .policy import checked, relative, run_dat
from ..datafile import DatRunLogger
from ..instruments.base import InstrumentError
from ..models import InstrumentKind
from ..measurement.settings import render_settings
from ..module_commands import (
    estimate_module_scan_points,
    parse_si_quantity,
    resolve_module_point_bounds,
    validate_module_command_parameters,
)
from ..sequence.model import CommandType as T
from ..sequence.parser import parse_sequence, serialize_sequence
from ..sequence.module_settings import (
    sequence_settings_payload,
    MAX_SEQUENCE_MODULE_SETTINGS_BYTES,
)


def module_digest(modules):
    return digest(
        [
            {
                k: m[k]
                for k in (
                    "id",
                    "enabled",
                    "configurable",
                    "settings_state",
                    "settings_confirmation",
                    "settings_revision",
                    "last_applied_request",
                    "confirmed_settings",
                    "active_resources",
                    "failure_retained_resources",
                )
            }
            for m in modules
        ]
    )


class Preflight:
    def __init__(self, engine, capabilities, specs, column_snapshot=None):
        self.engine = engine
        self.config = engine.config
        self.root = self.config.project_root
        self.allowed = [self.root / relative(d) for d in self.config.api.sequence_directories]
        self.caps = capabilities
        self.modules = {m["id"]: m for m in capabilities["modules"]}
        self.specs = specs
        self.column_snapshot = column_snapshot
        self.deadline = time.monotonic() + 5
        self.files = {}
        self.calls = {}
        self.sources = {}
        self.hashes = {}
        self.created = set()
        self.deferred = set()
        self.has_measure = False
        self.frozen = False
        self.generated_limits = {}
        self.total_bytes = self.steps = self.points = 0
        self.call_count = 0

    def check_budget(self):
        if self.points > 100000 or self.steps > 200000 or time.monotonic() > self.deadline:
            raise ApiError("SEQUENCE_BUDGET_EXCEEDED", "Preflight work limit exceeded")

    def validate(self, job, *, channel="local"):
        self.channel = channel
        if "ttl_seconds" in job and (
            type(job["ttl_seconds"]) is not int or job["ttl_seconds"] <= 0
        ):
            raise ApiError("INVALID_JOB", "ttl_seconds must be a positive integer")
        if job["action"] in ("enable", "disable", "settings"):
            fields = {"action", "module_id", "module_version", "idempotency_key", "ttl_seconds"}
            if job["action"] == "settings":
                fields.add("settings")
            if set(job) - fields:
                raise ApiError("INVALID_JOB", "Unknown module request fields")
            self.plan, self.settings = plan_module_write(
                job, self.modules, self.config.resource_payload("measurement")
            )
            return self.report(job)
        if set(job) - {
            "name",
            "sequence_text",
            "action",
            "modules",
            "module_versions",
            "ttl_seconds",
            "sync_disable_unspecified",
            "idempotency_key",
        }:
            raise ApiError("INVALID_JOB", "Unknown job fields")
        text = job.get("sequence_text")
        name = job.get("name", "sequence")
        if not isinstance(text, str) or not isinstance(name, str) or len(name) > 128:
            raise ApiError("INVALID_JOB", "Expected sequence_text and an optional name")
        self.plan, self.settings = plan_modules(
            job, self.modules, self.config.resource_payload("measurement")
        )
        self.running = job["action"] == "run"
        if self.running:
            for key, module in self.modules.items():
                if module["failure_retained_resources"] or module["settings_state"] == "unknown":
                    raise ApiError("MANUAL_RECOVERY_REQUIRED", key, 409)
        self.deferred.update(
            "configure:" + mid
            for mid in self.plan["to_enable"]
            if self.modules[mid]["configurable"] is None
        )
        try:
            self.document, _ = self.parse(text, None, (), 1, 0)
            self.document.name = "api_" + re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:48] + ".seq"
        except InstrumentError as exc:
            raise ApiError(exc.code, str(exc)) from exc
        if job.get("modules") is not None:
            versions = {k: self.modules[k]["version"] for k in self.settings}
            try:
                payload = sequence_settings_payload(self.settings, versions)
                sidecar = render_settings(payload)
            except (ValueError, TypeError) as exc:
                raise ApiError("INVALID_MODULE_SETTINGS_PERSISTENCE", str(exc)) from exc
            if len(sidecar.encode()) > MAX_SEQUENCE_MODULE_SETTINGS_BYTES:
                raise ApiError(
                    "INVALID_MODULE_SETTINGS_PERSISTENCE", "Settings exceed GUI import limit"
                )
            self.files["sequence.modules.toml"] = sidecar
        self.check_budget()
        return self.report(job)

    def report(self, job):
        for step in self.plan["ordered_apply_steps"]:
            mid = step["module_id"]
            if self.modules[mid].get("settings_schema") is None and "configure:" + mid not in self.deferred:
                self.deferred.add("settings:" + mid)
        initial = module_digest(self.modules.values())
        static = self.caps["static_config_sha256"]
        bundle = digest(self.hashes)
        fingerprint = digest([static, bundle, initial, self.plan])
        response = dict(
            state="preflight_ok",
            ok=True,
            ordered_execution_plan=self.plan,
            approval_fingerprint=fingerprint,
            initial_state_digest=initial,
            static_config_sha256=static,
            sequence_bundle_sha256=bundle,
            total_steps=self.steps,
            scan_points=self.points,
            deferred_checks=sorted(self.deferred),
        )
        if "module_id" in job:
            response.update(module_id=job["module_id"], action=job["action"])
        if "sequence_text" in job:
            enabled = self.plan["final_enabled"]
            warnings = []
            if self.has_measure and not enabled:
                warnings.append({
                    "code": "NO_ENABLED_MODULES",
                    "message": "Sequence contains Measure with no enabled measurement modules; "
                               "DAT will record system columns only.",
                })
            columns = None
            if not self.plan["to_enable"] and self.column_snapshot is not None:
                descriptors, schemas = self.column_snapshot
                columns = DatRunLogger.build_columns(
                    self.config,
                    tuple(d for d in descriptors if d.id in enabled),
                    schemas,
                )
            response.update(warnings=warnings, expected_columns=columns)
        return response

    def stage(self, job, response):
        name = job.get("name", "sequence")
        fingerprint = response["approval_fingerprint"]
        inbox = checked(self.root, self.root / relative(self.config.api.inbox_directory))
        inbox.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:48]
        prefix = f"{datetime.now():%Y%m%d_%H%M%S}_{safe}_{fingerprint[:8]}_"
        with tempfile.TemporaryDirectory(dir=inbox) as temp:
            folder = Path(temp)
            if self.sources:
                (folder / "subsequences").mkdir()
            for path, contents in self.files.items():
                (folder / path).write_text(contents, encoding="utf8", newline="\n")
            destination = inbox / (prefix + folder.name)
            checked(self.root, destination)
            folder.rename(destination)
        response.update(
            state="staged",
            bundle_directory=str(destination),
            sequence_path=str(destination / "sequence.seq"),
        )

    def parse(self, text, source, stack, weight, depth):
        self.total_bytes += len(text.encode())
        if self.total_bytes > 2097152 or len(text.splitlines()) > 5000:
            raise ApiError("SEQUENCE_TOO_LARGE", "Sequence size exceeds the preflight limit")
        result = parse_sequence(text, instrument_commands=self.engine.instrument_sequence_commands)
        for issue in result.issues:
            if issue.level == "error" or issue.line_number == 0:
                message = (
                    "Invalid subsequence command"
                    if source is not None and self.channel == "relay"
                    else issue.message
                )
                raise ApiError("SEQUENCE_PARSE_ERROR", f"Line {issue.line_number}: {message}")
        key = source.relative_to(self.root).as_posix() if source else "<root>"
        self.hashes[key] = hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()
        target = "subsequences/" + digest(key)[:16] + ".seq" if source else "sequence.seq"
        self.visit(result.document.commands, stack, weight, depth)
        if not self.running:
            self.files[target] = serialize_sequence(result.document)
        return result.document, target

    def visit(self, commands, stack, weight, depth):
        if depth > 8:
            raise ApiError("SEQUENCE_DEPTH", "Too many nested scans")
        for cmd in commands:
            kind, p = cmd.type, cmd.params
            if not cmd.enabled or not weight:
                if cmd.children:
                    self.visit(cmd.children, stack, 0, depth + 1)
                continue
            self.steps += weight
            self.check_budget()
            if kind in (T.UNKNOWN, T.INJECT_ERROR, T.INJECT_WARNING):
                raise ApiError("UNSAFE_COMMAND", f"Line {cmd.source_line}: unsupported command")
            if kind is T.MEASURE:
                self.has_measure = True
                if not self.created:
                    self.created.add(self.config.logging.data_file_name.casefold())
            if kind is T.REMARK and len(p["text"].encode()) > 4096:
                raise ApiError("REMARK_TOO_LONG", "Remark exceeds 4 KiB")
            if kind is T.CALL_SEQUENCE:
                if self.frozen:
                    self.visit(self.calls[cmd.id].commands, stack, weight, depth)
                    continue
                parent = stack[-1].parent if stack else self.root
                source = parent / relative(p["path"])
                if source.suffix.lower() != ".seq" or not any(
                    source.is_relative_to(d) for d in self.allowed
                ):
                    raise ApiError(
                        "SEQUENCE_PATH_FORBIDDEN", "Subsequence is outside allowed directories"
                    )
                self.call_count += 1
                if self.call_count > 16 or source in stack or len(stack) >= 8:
                    raise ApiError("SEQUENCE_CALL_LIMIT", "Circular or excessive subsequence calls")
                if source not in self.sources:
                    with open_read(self.root, source) as f:
                        data = f.read(2097153 - self.total_bytes)
                    if len(data) + self.total_bytes > 2097152:
                        raise ApiError("SEQUENCE_TOO_LARGE", "Subsequence budget exceeded")
                    self.sources[source] = data.decode("utf-8-sig")
                sub, target = self.parse(
                    self.sources[source], source, stack + (source,), weight, depth
                )
                if self.running:
                    sub.name = source.name
                    self.calls[cmd.id] = sub
                else:
                    cmd.update_params({"path": Path(target).name if stack else target})
            elif kind is T.SET_DATAFILE:
                rel = relative(p["path"])
                path = rel.as_posix().casefold()
                log = self.config.logging
                if (
                    not run_dat(rel)
                    or p["path_scope"] == "Custom folder"
                    or rel.parts[0].casefold()
                    in {
                        "sequence.seq",
                        "events.dat",
                        "instrument_status.dat",
                        log.event_file_name.casefold(),
                        log.instrument_status_file_name.casefold(),
                    }
                ):
                    raise ApiError("DATAFILE_FORBIDDEN", path)
                if p["mode"] == "open" and path not in self.created:
                    raise ApiError("DATAFILE_NOT_CREATED", path)
                self.created.add(path)
            elif kind in (T.SET_TEMPERATURE, T.SET_FIELD):
                panel, target, rate = self.engine._set_parameters(cmd)
                self.engine.instruments.validate_target(
                    panel.instrument_id, target, rate, control=panel.control_id
                )
            elif kind is T.WAIT:
                self.engine._wait_panels(cmd)
            elif kind is T.INSTRUMENT_COMMAND:
                if not self.engine.instruments.has_sequence_command(
                    cmd.instrument_id, cmd.instrument_command_id
                ):
                    raise ApiError("UNKNOWN_INSTRUMENT_COMMAND", cmd.instrument_command_id)
            elif kind is T.MODULE_COMMAND:
                self.module_command(cmd, weight)
            elif kind.is_container:
                if kind is T.MODULE_SCAN:
                    count = self.module_command(cmd, weight)
                else:
                    count = int(p.get("steps", 1))
                    if count > 100000 or count < 1:
                        raise ApiError("INVALID_SCAN_SIZE", "Scan size outside 1..100000")
                    if kind in (T.SCAN_FIELD, T.SCAN_TEMPERATURE):
                        control = (
                            InstrumentKind.FIELD
                            if kind is T.SCAN_FIELD
                            else InstrumentKind.TEMPERATURE
                        )
                        panel, rate, points = self.engine._scan_parameters(cmd, control)
                        count = len(points)
                        if self.points + count * weight > 100000:
                            raise ApiError("SEQUENCE_BUDGET_EXCEEDED", "Scan point budget exceeded")
                        self.engine._validate_scan_points(cmd, panel, rate, points)
                        if control is InstrumentKind.FIELD and p.get("nearest_polarity"):
                            self.engine._validate_scan_points(
                                cmd, panel, rate, [-v for v in points]
                            )
                self.points += count * weight
                self.check_budget()
                self.visit(cmd.children, stack, weight * count, depth + 1)

    def verify_modules(self, modules, specs):
        # Only traverse the reviewed documents. Recount nested scans with live declarations.
        self.modules = {m["id"]: m for m in modules}
        self.specs = specs
        for key in self.plan["final_enabled"]:
            module = self.modules[key]
            if (
                not module["enabled"]
                or module["settings_state"] in ("unknown", "unapplied")
                or not module["ready_for_run"]
            ):
                raise ApiError("MODULE_NOT_READY", key, 409)
        self.frozen = True
        self.deadline = time.monotonic() + 5
        self.points = self.steps = 0
        self.created.clear()
        self.deferred.clear()
        self.visit(self.document.commands, (), 1, 0)
        self.check_budget()

    def module_command(self, cmd, weight):
        key = cmd.module_id
        if key not in self.plan["final_enabled"]:
            raise ApiError("MODULE_DISABLED", key)
        if not self.frozen and key in self.plan["to_enable"]:
            kind = "scan" if cmd.type is T.MODULE_SCAN else "command"
            self.deferred.add(f"{kind}:{key}.{cmd.module_command_id}")
            # One iteration keeps child validation active until the actual count is known.
            return 1
        spec = self.specs.get((key, cmd.module_command_id))
        if not spec or spec.command_type is not cmd.type:
            raise ApiError("UNKNOWN_MODULE_COMMAND", cmd.module_command_id)
        p = cmd.params
        count = 1
        if spec.kind == "scan":
            count = estimate_module_scan_points(spec, p)
            if count * weight + self.points > 100000 or (
                not spec.omit_scan_points_on_execute
                and isinstance(p.get(spec.points_field), list)
                and count > 1000
            ):
                raise ApiError("INVALID_SCAN_SIZE", "Module scan exceeds budget")
        issues = validate_module_command_parameters(spec, p)
        if issues:
            raise ApiError("INVALID_MODULE_COMMAND", " / ".join(issues))
        limits = spec.point_limits
        if limits:
            settings = self.modules[key]["confirmed_settings"]
            if limits.setting:
                if not self.frozen and any(
                    step["module_id"] == key for step in self.plan["ordered_apply_steps"]
                ):
                    self.deferred.add(f"limit:{key}.{limits.setting}")
                    return count
                if not settings or limits.setting not in settings:
                    raise ApiError("SOFTWARE_LIMIT_UNCONFIRMED", limits.setting)
                try:
                    cap = float(parse_si_quantity(settings[limits.setting], spec.point_unit))
                except ValueError as exc:
                    raise ApiError("SOFTWARE_LIMIT_UNCONFIRMED", limits.setting) from exc
                if not math.isfinite(cap) or cap <= 0:
                    raise ApiError("SOFTWARE_LIMIT_UNCONFIRMED", limits.setting)
            low, high, _ = resolve_module_point_bounds(spec, settings)
            if spec.kind != "scan" and limits.field not in p:
                raise ApiError("SOFTWARE_LIMIT_UNCONFIRMED", limits.setting)
            if spec.kind != "scan":
                values = [p[limits.field]]
            elif spec.points_field in p:
                values = p[spec.points_field]
            else:
                # Preview endpoints, then check the exact rounded points from the engine.
                values = [p["start"]] if count == 1 else [p["start"], p["stop"]]
                if self.frozen:
                    self.generated_limits[cmd.id] = (key, spec.point_unit, low, high)
            self.check_points(values, key, spec.point_unit, low, high)
        return count

    @staticmethod
    def check_points(values, key, unit, low, high):
        for value in values:
            point = float(parse_si_quantity(value, unit))
            if (low is not None and point < low) or (high is not None and point > high):
                raise ApiError("SOFTWARE_LIMIT_EXCEEDED", key)

    def verify_generated_points(self, plan):
        for command_id, limits in self.generated_limits.items():
            self.check_points(plan.module_points[command_id], *limits)
