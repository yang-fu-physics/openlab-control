"""Capture volatile state on the runtime loop. All disk and planning work stays off it."""

from __future__ import annotations

import json
import sqlite3
import time
import tomllib
from contextlib import closing
from dataclasses import asdict
from uuid import uuid4

from .planning import ApiError, digest
from .files import open_read
from .policy import checked, relative
from .preflight import Preflight
from .runs import Runs


class ControlApiService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.config = runtime.config
        self.runs = Runs(self.config, runtime.logger.journal)
        root = self.config.project_root
        state = checked(root, root / relative(self.config.api.state_directory))
        state.mkdir(parents=True, exist_ok=True)
        self.db = checked(root, state / "journal.sqlite")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY, job_id TEXT UNIQUE, created_at REAL,
                action TEXT, state TEXT, result TEXT)"""
            )

    async def snapshot(self, status):
        runtime = self.runtime
        modules = []
        specs = {}
        for key, r in sorted(runtime.modules.records.items()):
            d = r.descriptor
            failed = r.settings_state == "unknown" or not r.enabled
            row = dict(
                id=key,
                name=d.name,
                version=d.version,
                template_id=d.template_id,
                enabled=r.enabled,
                state=r.state,
                configurable=r.configurable,
                settings_state=r.settings_state,
                settings_confirmation=r.settings_confirmation,
                settings_revision=r.settings_revision,
                active_resources=sorted(r.resource_addresses) if r.enabled else [],
                failure_retained_resources=sorted(r.resource_addresses) if failed else [],
                ready_for_run=r.enabled and r.settings_state in ("applied", "not_configurable"),
            )
            if not status:
                row.update(
                    last_applied_request=r.last_applied_request,
                    confirmed_settings=r.confirmed_settings,
                    requires_apply_before_run=r.configurable,
                    settings_schema=None,
                    columns=[asdict(col) for col in d.columns] if r.enabled else [],
                    display_columns=d.display_columns if r.enabled else [],
                    sequence_commands_available=r.enabled,
                    sequence_commands=[spec.to_payload() for spec in r.sequence_commands],
                )
                for spec in r.sequence_commands:
                    specs[key, spec.command_id] = spec
            modules.append(row)
        if not status:
            return modules, specs
        reason = runtime.instruments.control_block_reason()
        directory = runtime.logger.journal.active
        phase = runtime.engine.state.value if runtime._sequence_task else "idle"
        readings = {
            k: dict(
                current=v.current,
                unit=v.unit,
                connected=v.connected,
                target=v.target,
                stability=v.stability.value,
            )
            for k, v in runtime.instruments.latest.items()
        }
        return dict(
            online=True,
            phase=phase,
            progress=asdict(runtime.progress),
            run_instance_id=runtime.run_instance_id,
            run_id=directory.name if directory else None,
            modules=modules,
            control_ready=reason is None,
            control_block_reason=reason,
            instruments=readings,
            active_alarm_count=len(runtime.events.active_events()),
        )

    def capabilities(self):
        cfg = self.config
        modules, specs = self.runtime._submit(self.snapshot(False)).result(timeout=3)
        panels = []
        for p in cfg.panels:
            data = asdict(p)
            data["panel_id"] = data.pop("id")
            instrument = cfg.instrument(p.instrument_id)
            if p.template != "controller":
                for k in ("min_value", "max_value", "max_rate_per_minute"):
                    del data[k]
            if p.reading:
                data["reading"] = asdict(instrument.reading(p.reading))
            data["readings"] = [asdict(instrument.reading(k)) for k in p.readings]
            panels.append(data)
        resources = cfg.resource_payload("measurement")
        static = dict(
            api_version="v1",
            mode=cfg.api.local.mode,
            panels=panels,
            inbox_directory=cfg.api.inbox_directory,
            max_body_bytes=cfg.api.max_body_bytes,
            instrument_sequence_commands=[
                asdict(c) for c in self.runtime.instrument_sequence_commands
            ],
            logging=asdict(cfg.logging),
            sequence_directories=cfg.api.sequence_directories,
            allow_external_seq_paths=False,
            measurement_resources=list(resources.values()),
            modules=[{k: m[k] for k in ("id", "name", "version", "template_id")} for m in modules],
        )
        sha = digest(static)
        for m in modules:
            path = cfg.resolve_project_path(cfg.modules.data_directory) / m["id"] / "settings.toml"
            if path.exists():
                with open_read(path.parent.parent, path) as handle:
                    m["saved_settings"] = tomllib.load(handle)
            else:
                m["saved_settings"] = {}
        return {**static, "static_config_sha256": sha, "modules": modules}, specs

    def submit(self, job):
        action = job.get("action")
        key = uuid4().hex
        try:
            if action not in ("preflight", "stage"):
                raise ApiError("WRITE_FORBIDDEN", "Only preflight and stage are enabled", 403)
            caps, specs = self.capabilities()
            result = Preflight(self.runtime.engine, caps, specs).submit(job)
        except (ApiError, ValueError, TypeError, OSError, RecursionError, OverflowError) as exc:
            error = exc if isinstance(exc, ApiError) else ApiError("INVALID_JOB", str(exc))
            self.record(key, action, dict(state="failed", code=error.code))
            if error is exc:
                raise
            raise error from exc
        result["job_id"] = key
        self.record(key, action, result)
        return result

    def record(self, key, action, result):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT INTO audit(job_id,created_at,action,state,result) VALUES(?,?,?,?,?)",
                (
                    key,
                    time.time(),
                    str(action)[:32],
                    result["state"],
                    json.dumps(result, allow_nan=False),
                ),
            )
            db.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id)-5000 FROM audit)")

    def audit(self, limit):
        with closing(sqlite3.connect(self.db)) as db:
            db.row_factory = sqlite3.Row
            return {
                "records": [
                    dict(row)
                    for row in db.execute(
                        "SELECT job_id,created_at,action,state FROM audit ORDER BY id DESC LIMIT ?",
                        (limit,),
                    )
                ]
            }

    def job(self, key):
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT result FROM audit WHERE job_id=?", (key,)).fetchone()
            if not row:
                raise ApiError("JOB_NOT_FOUND", key, 404)
            return json.loads(row[0])
