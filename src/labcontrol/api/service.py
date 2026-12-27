"""Capture volatile state on the runtime loop. Control dispatch commits without yielding the run target."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import tomllib
from contextlib import closing, nullcontext
from dataclasses import asdict
from threading import Lock
from uuid import uuid4

from ..models import RunProgress, RunState, RuntimeMessage, RuntimePhase
from ..instruments.base import InstrumentError
from .approvals import Review, RunApprovals
from .planning import ApiError, digest
from .files import open_read
from .policy import checked, relative
from .preflight import Preflight, module_digest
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

        mode = self.config.api.local.mode
        self.auto_run = mode == "auto_run"
        self.approvals = (
            RunApprovals(self.db) if mode in ("approval_required", "auto_run") else None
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
            job_id=runtime.job_id,
            run_id=directory.name if directory else None,
            modules=modules,
            control_ready=reason is None,
            control_block_reason=reason,
            instruments=readings,
            active_alarm_count=len(runtime.events.active_events()),
        )

    def runtime_snapshot(self, status):
        return self.runtime_result(self.snapshot(status))

    def runtime_result(self, operation):
        try:
            future = self.runtime._submit(operation)
        except RuntimeError as exc:
            operation.close()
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

    @staticmethod
    def _key_hash(job):
        key = job.get("idempotency_key")
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,256}", key):
            raise ApiError(
                "INVALID_IDEMPOTENCY_KEY", "Expected 1..256 printable ASCII characters", 400
            )
        return digest(key)

    @staticmethod
    def _lookup(db, key_hash, request_hash):
        row = db.execute(
            "SELECT request_sha256,job_id,result FROM stage_keys WHERE key_sha256=?",
            (key_hash,),
        ).fetchone()
        if row:
            if row[0] != request_hash:
                raise ApiError("IDEMPOTENCY_KEY_CONFLICT", "Key already used for another job", 409)
            if row[2] is None:
                raise ApiError(
                    "STAGE_RESULT_UNKNOWN",
                    "Check inbox before retrying",
                    409,
                    {"job_id": row[1]},
                )
            previous = json.loads(row[2])
            if previous["state"] == "result_unknown":
                raise ApiError(
                    "COMMAND_RESULT_UNKNOWN",
                    "Verify the instrument state locally",
                    409,
                    {"job_id": row[1]},
                )
            return previous

    async def control(self, job, received):
        if self.approvals is None:
            raise ApiError("WRITE_FORBIDDEN", "Control disabled in this mode", 403)
        action = job.get("action")
        target = job.get("run_instance_id")
        ttl = job.get("ttl_seconds")
        if (
            set(job) - {"action", "run_instance_id", "job_id", "ttl_seconds", "idempotency_key"}
            or action not in ("pause", "resume", "stop")
            or not isinstance(target, str)
            or not target.strip()
            or ("job_id" in job and not isinstance(job["job_id"], str))
            or type(ttl) is not int
            or not 1 <= ttl <= 900
        ):
            raise ApiError("INVALID_JOB", "Invalid control request")
        key_hash = self._key_hash(job)
        if action == "resume" and not self.auto_run:
            raise ApiError(
                "WRITE_FORBIDDEN",
                "Pause keeps module outputs active. Resume requires the local GUI or auto_run mode.",
                403,
            )
        runtime = self.runtime
        request_hash = digest(["control", job])
        # No await between matching the target, committing intent and signalling the engine.
        # Bound SQLite lock contention on the runtime thread.
        with closing(sqlite3.connect(self.db, timeout=0.1)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if time.monotonic() >= received + ttl:
                    raise ApiError("CONTROL_EXPIRED", "Control request expired", 409)
                previous = self._lookup(db, key_hash, request_hash)
                if previous is not None:
                    return previous
                if target != runtime.run_instance_id or (
                    "job_id" in job and job["job_id"] != runtime.job_id
                ):
                    raise ApiError("RUN_TARGET_MISMATCH", "The active run does not match", 409)
                # The runtime phase can lag the engine during end_sequence().
                if action == "pause":
                    allowed = (
                        runtime.phase is RuntimePhase.RUNNING
                        and runtime.engine.state is RunState.RUNNING
                    )
                elif action == "resume":
                    allowed = (
                        runtime.phase is RuntimePhase.PAUSED
                        and runtime.engine.state is RunState.PAUSED
                    )
                else:
                    allowed = runtime.phase in (RuntimePhase.PREPARING, RuntimePhase.STARTING) or (
                        runtime.phase in (RuntimePhase.RUNNING, RuntimePhase.PAUSED)
                        and runtime.engine.state in (RunState.RUNNING, RunState.PAUSED)
                    )
                if not allowed:
                    raise ApiError(
                        "INVALID_CONTROL_STATE",
                        f"Cannot {action} in phase {runtime.phase.value} "
                        f"with engine state {runtime.engine.state.value}",
                        409,
                    )
                job_id = uuid4().hex
                db.execute(
                    "INSERT INTO stage_keys VALUES(?,?,?,NULL)", (key_hash, request_hash, job_id)
                )
                result = dict(
                    job_id=job_id, action=action, state="result_unknown", run_instance_id=target
                )
                RunApprovals.record(db, job_id, "dispatched", result)
            if action == "pause":
                runtime._pause_sequence()
            elif action == "resume":
                runtime._resume_sequence()
            else:
                runtime._stop_sequence()
            result.update(state="completed", phase=runtime.phase.value)
            with db:
                return RunApprovals.record(db, job_id, "completed", result)

    def _key_request(
        self, key_hash, request_hash, job_id=None, review=None, result=None, owner=None
    ):
        # A committed reservation without a result must never create a second bundle.
        with closing(sqlite3.connect(self.db, timeout=0.1 if owner else 5)) as db, db:
            if job_id is not None:
                db.execute("BEGIN IMMEDIATE")
            previous = self._lookup(db, key_hash, request_hash)
            if previous is not None:
                return previous
            if job_id is not None:
                db.execute(
                    "INSERT INTO stage_keys(key_sha256,request_sha256,job_id) VALUES(?,?,?)",
                    (key_hash, request_hash, job_id),
                )

                if review is not None:
                    self.approvals.admit(db, review, result, owner)

    def check_gui_edits(self, module_id):
        dirty = self.runtime.gui_dirty_modules
        if module_id is not None:
            dirty = dirty.intersection({module_id})
        if dirty:
            raise ApiError(
                "GUI_UNAPPLIED_EDITS",
                "Resolve unapplied edits in the GUI",
                409,
                {"modules": sorted(dirty)},
            )

    async def _check_auto_available(self, module_id):
        runtime = self.runtime
        if (
            runtime.phase is not RuntimePhase.IDLE
            or runtime._closing
            or runtime._in_flight_manual_ops
            or runtime.instruments._control_owner is not None
        ):
            raise ApiError("RUNTIME_BUSY", "The runtime is busy", 409)
        self.check_gui_edits(module_id)

    async def _admit_auto(self, key_hash, request_hash, review, result):
        # Neither check nor snapshot yields. Admit in one runtime loop turn.
        runtime = self.runtime
        await self._check_auto_available(review.module_id)
        try:
            runtime._check_preparation()
        except InstrumentError as exc:
            raise ApiError(exc.code, str(exc), 409) from exc
        review.check_time()
        modules, _ = await self.snapshot(False)
        if module_digest(modules) != review.initial_state_digest:
            raise ApiError("APPROVAL_STALE", "Module state changed before admission", 409)

        runtime._begin_sequence(RuntimePhase.PREPARING, review.job_id)
        admitted = False
        try:
            previous = self._key_request(
                key_hash, request_hash, review.job_id, review, result, runtime.run_instance_id
            )
            if previous is not None:
                return previous
            admitted = True
        finally:
            if not admitted:
                runtime._on_progress(RunProgress(RunState.IDLE))
                runtime._end_sequence()
        task = asyncio.create_task(self._execute(review))
        runtime._sequence_task = task
        task.add_done_callback(self._auto_done)

    @staticmethod
    def _auto_done(task):
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.error("Unexpected auto_run failure", exc_info=error)

    def submit(self, job, *, module_id=None, module_action=None):
        if module_id is not None:
            job = dict(job, module_id=module_id, action=module_action)
        received = time.time()
        action = job.get("action")
        job_id = uuid4().hex
        running = (action == "run" or module_id is not None) and self.approvals is not None
        keyed = running or (action == "stage" and "idempotency_key" in job)
        reserved = False
        try:
            if not running and action not in ("preflight", "stage"):
                raise ApiError("WRITE_FORBIDDEN", "Action disabled in this mode", 403)
            if keyed:
                if running and not self.auto_run and not self.runtime.approval_ui:
                    raise ApiError("APPROVAL_UI_REQUIRED", "Local operator UI required", 403)
                key_hash, request_hash = self._key_hash(job), digest(job)
                with self._stage_lock:
                    previous = self._key_request(key_hash, request_hash)
                    if previous is None and running and self.auto_run:
                        # Don't plan against partially applied settings from a busy station.
                        self.runtime_result(self._check_auto_available(module_id))
                if previous is not None:
                    return self._current(previous)

            caps, specs = self.capabilities()
            plan = Preflight(self.runtime.engine, caps, specs)
            result = plan.validate(job)
            result["job_id"] = job_id
            review = None
            if running:
                api = self.config.api
                ttl = api.job_ttl_seconds if self.auto_run else api.approval_ttl_seconds
                review = Review.create(job, result, plan, received, ttl)
                if self.auto_run:
                    with self._stage_lock:
                        # An identical submission may have won while this worker validated.
                        previous = self._key_request(key_hash, request_hash)
                        if previous is None:
                            previous = self.runtime_result(
                                self._admit_auto(key_hash, request_hash, review, result)
                            )
                    return self._current(previous) if previous is not None else result
            with self._stage_lock if keyed else nullcontext():
                if keyed:
                    previous = self._key_request(key_hash, request_hash, job_id, review, result)
                    if previous is not None:
                        return self._current(previous)
                    if running:
                        self.runtime.messages.put(RuntimeMessage("approval_request", review))
                        return result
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
            result = json.loads(row[0])
        return self._current(result)

    def _current(self, result):
        if result["state"] == "awaiting_approval" and time.time() >= result["expires_at"]:
            return RunApprovals.expire(self.db, result["job_id"])
        if result["state"] in ("preparing", "starting"):
            status = self.runtime_snapshot(True)
            if result["run_instance_id"] == status["run_instance_id"]:
                result.update(
                    state=status["phase"], run_id=status["run_id"], progress=status["progress"]
                )
        return result

    def recheck(self, review):
        review.check_time()
        try:
            plan = Preflight(self.runtime.engine, *self.capabilities())
            current = plan.validate(json.loads(review.request))
        except (OSError, ValueError, ApiError) as exc:
            raise ApiError("APPROVAL_STALE", f"Revalidation failed: {exc}", 409) from exc
        if current["approval_fingerprint"] != review.fingerprint:
            raise ApiError("APPROVAL_STALE", "Sequence or station changed. Submit again.", 409)

        return plan

    async def decide(self, review, approve):
        if not approve and time.time() >= review.expires_at:
            return await asyncio.to_thread(RunApprovals.expire, self.db, review.job_id)
        change = self.approvals.change
        decision = await asyncio.to_thread(change, review, "approved" if approve else "rejected")
        if decision["state"] != "approved":
            return decision
        return await self._execute(review)

    async def _execute(self, review):
        runtime = self.runtime
        acquired = self.auto_run
        before = runtime.logger.paths
        terminal = "interrupted"
        details = {}
        try:
            if not acquired:
                runtime._begin_sequence(RuntimePhase.PREPARING, review.job_id)
                acquired = True
            state = await runtime._run_approved(review, details)
            if state is RunState.STOPPED and runtime.progress.state is not RunState.STOPPED:
                runtime._on_progress(RunProgress(state, message="Preparation stopped"))
            elif review.action != "run":
                message = f"Completed {review.action} for {review.module_id}"
                runtime._on_progress(RunProgress(state, message=message))
            terminal = state.value
        except (ApiError, InstrumentError) as exc:
            terminal = "expired" if exc.code == "APPROVAL_EXPIRED" else "failed"
            details["code"] = exc.code
            details["message"] = str(exc)[:512]
            if not self.auto_run:
                raise
            runtime._on_progress(RunProgress(RunState.FAULTED, message=str(exc)))
        finally:
            if self.auto_run and terminal == "interrupted":
                runtime._on_progress(RunProgress(RunState.FAULTED, message="API job interrupted"))
            if terminal == "stopped":
                details["failed_step"] = None
            details["unknown_state_modules"] = sorted(
                key
                for key, record in runtime.modules.records.items()
                if record.settings_state == "unknown"
                or (not record.enabled and record.resource_addresses)
            )
            after = runtime.logger.paths
            if after is not before:
                details["run_id"] = after.directory.name
            try:
                result = await asyncio.to_thread(self.approvals.change, review, terminal, **details)
            finally:
                if acquired:
                    runtime._end_sequence()
        return result
