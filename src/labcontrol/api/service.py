"""Capture volatile state on the runtime loop. All disk and planning work stays off it."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import tomllib
from contextlib import closing, nullcontext
from dataclasses import asdict
from threading import Lock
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
        self._stage_lock = Lock()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY, job_id TEXT UNIQUE, created_at REAL,
                action TEXT, state TEXT, result TEXT)"""
            )

            db.execute(
                """CREATE TABLE IF NOT EXISTS stage_keys(
                key_sha256 TEXT PRIMARY KEY, request_sha256 TEXT NOT NULL,
                job_id TEXT UNIQUE NOT NULL, result TEXT)"""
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
            phase=runtime.phase.value,
            progress=asdict(runtime.progress),
            run_instance_id=runtime.run_instance_id,
            run_id=directory.name if directory else None,
            modules=modules,
            control_ready=reason is None,
            control_block_reason=reason,
            instruments=readings,
            active_alarm_count=len(runtime.events.active_events()),
        )

    def runtime_snapshot(self, status):
        snapshot = self.snapshot(status)
        try:
            future = self.runtime._submit(snapshot)
        except RuntimeError as exc:
            snapshot.close()
            raise ApiError("RUNTIME_UNAVAILABLE", "Runtime is not available", 503) from exc
        return future.result(timeout=3)

    def capabilities(self):
        cfg = self.config
        modules, specs = self.runtime_snapshot(False)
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
                    try:
                        m["saved_settings"] = tomllib.load(handle)
                    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
                        raise ApiError(
                            "INVALID_SAVED_SETTINGS",
                            f"Invalid settings.toml for {m['id']}",
                            500,
                            {"module_id": m["id"]},
                        ) from exc
            else:
                m["saved_settings"] = {}
        return {**static, "static_config_sha256": sha, "modules": modules}, specs

    def _stage_request(self, key_hash, request_hash, job_id=None):
        # A committed reservation without a result must never create a second bundle.
        with closing(sqlite3.connect(self.db)) as db, db:
            if job_id is not None:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT request_sha256,job_id,result FROM stage_keys WHERE key_sha256=?",
                (key_hash,),
            ).fetchone()
            if row:
                if row[0] != request_hash:
                    raise ApiError(
                        "IDEMPOTENCY_KEY_CONFLICT", "Key already used for another draft", 409
                    )
                if row[2] is None:
                    raise ApiError(
                        "STAGE_RESULT_UNKNOWN",
                        "Check inbox before retrying",
                        409,
                        {"job_id": row[1]},
                    )
                return json.loads(row[2])
            if job_id is not None:
                db.execute(
                    "INSERT INTO stage_keys(key_sha256,request_sha256,job_id) VALUES(?,?,?)",
                    (key_hash, request_hash, job_id),
                )

    def submit(self, job):
        action = job.get("action")
        job_id = uuid4().hex
        keyed = action == "stage" and "idempotency_key" in job
        reserved = False
        try:
            if action not in ("preflight", "stage"):
                raise ApiError("WRITE_FORBIDDEN", "Only preflight and stage are enabled", 403)
            if keyed:
                key = job["idempotency_key"]
                if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,256}", key):
                    raise ApiError(
                        "INVALID_IDEMPOTENCY_KEY", "Expected 1..256 printable ASCII characters", 400
                    )
                key_hash, request_hash = digest(key), digest(job)
                with self._stage_lock:
                    previous = self._stage_request(key_hash, request_hash)
                if previous is not None:
                    return previous

            caps, specs = self.capabilities()
            plan = Preflight(self.runtime.engine, caps, specs)
            result = plan.validate(job)
            result["job_id"] = job_id
            # Validation can run concurrently. Only publication of keyed drafts is serialized.
            with self._stage_lock if keyed else nullcontext():
                if keyed:
                    previous = self._stage_request(key_hash, request_hash, job_id)
                    if previous is not None:
                        return previous
                    reserved = True
                if action == "stage":
                    plan.stage(job, result)
                self.record(job_id, action, result)
            return result
        except OSError:
            state = "result_unknown" if reserved else "failed"
            self.record(job_id, action, dict(state=state, code="STORAGE_ERROR"))
            raise
        except (ApiError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            error = exc if isinstance(exc, ApiError) else ApiError("INVALID_JOB", str(exc))
            state = "result_unknown" if reserved else "failed"
            self.record(job_id, action, dict(state=state, code=error.code))
            if error is exc:
                raise
            raise error from exc

    def record(self, job_id, action, result):
        payload = json.dumps(result, allow_nan=False)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT INTO audit(job_id,created_at,action,state,result) VALUES(?,?,?,?,?)",
                (job_id, time.time(), str(action)[:32], result["state"], payload),
            )
            if result["state"] == "staged":
                db.execute("UPDATE stage_keys SET result=? WHERE job_id=?", (payload, job_id))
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
            row = db.execute("SELECT result FROM stage_keys WHERE job_id=?", (key,)).fetchone()
            if not row:
                row = db.execute("SELECT result FROM audit WHERE job_id=?", (key,)).fetchone()
            if not row:
                raise ApiError("JOB_NOT_FOUND", key, 404)
            if row[0] is None:
                return {"job_id": key, "state": "result_unknown"}
            return json.loads(row[0])
