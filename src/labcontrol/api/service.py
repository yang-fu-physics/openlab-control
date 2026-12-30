"""Capture volatile state on the runtime loop. Control dispatch commits without yielding the run target."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import re
import sqlite3
import time
import tomllib
from contextlib import closing, nullcontext
from dataclasses import asdict, replace
from threading import Lock
from uuid import uuid4

from ..datafile import DatRunLogger
from ..models import RunProgress, RunState, RuntimeMessage, RuntimePhase
from ..instruments.base import InstrumentError
from .approvals import Review, RunApprovals, sign_remote_approval
from .planning import ApiError, digest
from .files import load_secret, open_read
from .policy import checked, relative
from .preflight import Preflight, module_digest
from .runs import Runs
from .sanitize import (
    sanitize_capabilities,
    sanitize_events,
    sanitize_job_report,
    sanitize_review_previews,
    sanitize_run_info,
    sanitize_status,
)


class ControlApiService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.config = runtime.config
        self.runs = Runs(self.config, runtime.logger.journal)
        root = self.config.project_root
        relay = self.config.api.relay
        self.approval_secret = None
        if relay.mode != "off":
            self.approval_secret = load_secret(
                root,
                relay.approval_secret_env,
                relay.approval_secret_file,
                required=False,
                label="Relay approval secret",
            )
        self._pending_reviews: dict[str, Review] = {}
        self._review_lock = Lock()
        state = checked(root, root / relative(self.config.api.state_directory))
        state.mkdir(parents=True, exist_ok=True)
        self.db = checked(root, state / "journal.sqlite")
        self._stage_lock = Lock()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY, job_id TEXT UNIQUE, created_at REAL,
                action TEXT, state TEXT, result TEXT, channel TEXT NOT NULL DEFAULT 'local')"""
            )
            if "channel" not in {row[1] for row in db.execute("PRAGMA table_info(audit)")}:
                db.execute("ALTER TABLE audit ADD COLUMN channel TEXT NOT NULL DEFAULT 'local'")

            columns = {row[1] for row in db.execute("PRAGMA table_info(stage_keys)")}
            migrate = columns and "channel" not in columns
            if migrate:
                db.execute("ALTER TABLE stage_keys RENAME TO local_stage_keys")
            db.execute(
                """CREATE TABLE IF NOT EXISTS stage_keys(
                channel TEXT NOT NULL DEFAULT 'local', key_sha256 TEXT NOT NULL,
                request_sha256 TEXT NOT NULL, job_id TEXT UNIQUE NOT NULL, result TEXT,
                PRIMARY KEY(channel,key_sha256))"""
            )
            if migrate:
                db.execute(
                    """INSERT INTO stage_keys(channel,key_sha256,request_sha256,job_id,result)
                       SELECT 'local',key_sha256,request_sha256,job_id,result FROM local_stage_keys"""
                )
                db.execute("DROP TABLE local_stage_keys")

        self.approvals = None
        if any(
            mode in ("approval_required", "auto_run")
            for mode in (self.config.api.local.mode, relay.mode)
        ):
            self.approvals = RunApprovals(self.db, self._resolve_review)

    def channel_mode(self, channel: str) -> str:
        if channel == "local":
            return self.config.api.local.mode
        if channel == "relay":
            return self.config.api.relay.mode
        raise ValueError("Unknown API channel")

    def _resolve_review(self, job_id):
        with self._review_lock:
            if self._pending_reviews.pop(job_id, None) is not None:
                self.runtime.messages.put(RuntimeMessage("approval_resolved", job_id))

    async def snapshot(self, status, *, for_preflight=False):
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
                    settings_schema=r.settings_schema,
                    columns=[asdict(col) for col in d.columns] if r.enabled else [],
                    display_columns=d.display_columns if r.enabled else [],
                    sequence_commands_available=r.enabled,
                    sequence_commands=[spec.to_payload() for spec in r.sequence_commands],
                )
                for spec in r.sequence_commands:
                    specs[key, spec.command_id] = spec
            modules.append(row)
        if not status:
            if for_preflight:
                descriptors = tuple(replace(d) for d in runtime.modules.enabled_descriptors())
                schemas = DatRunLogger.metric_schemas(runtime.instruments.latest)
                return modules, specs, (descriptors, schemas)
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

    def runtime_snapshot(self, status, channel="local"):
        self.channel_mode(channel)
        result = self.runtime_result(self.snapshot(status))
        if channel == "local":
            return result
        resources = self.config.resource_payload("measurement")
        if status:
            return sanitize_status(
                result, resources=resources, **self._redactions()
            )
        modules, specs = result
        caps = self._relay_capabilities(
            dict(modules=modules, measurement_resources=list(resources.values()))
        )
        return caps["modules"], specs

    def runtime_result(self, operation):
        try:
            future = self.runtime._submit(operation)
        except RuntimeError as exc:
            operation.close()
            raise ApiError("RUNTIME_UNAVAILABLE", "Runtime is not available", 503) from exc
        return future.result(timeout=3)

    def _relay_capabilities(self, caps):
        return sanitize_capabilities(
            caps,
            **self._redactions(),
            upload_raw_module_settings=self.config.api.relay.upload_raw_module_settings,
        )

    def capabilities(self, channel="local"):
        mode = self.channel_mode(channel)
        modules, specs = self.runtime_snapshot(False)
        caps = self._capabilities(modules, mode)
        return (self._relay_capabilities(caps) if channel == "relay" else caps), specs

    def _preflight(self):
        modules, specs, columns = self.runtime_result(self.snapshot(False, for_preflight=True))
        caps = self._capabilities(modules, self.config.api.local.mode)
        return Preflight(self.runtime.engine, caps, specs, columns)

    def _capabilities(self, modules, mode):
        cfg = self.config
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
                        saved = tomllib.load(handle)
                        digest(saved)
                    except (tomllib.TOMLDecodeError, UnicodeDecodeError, TypeError, ValueError) as exc:
                        raise ApiError(
                            "INVALID_SAVED_SETTINGS",
                            f"Invalid settings.toml for {m['id']}",
                            500,
                            {"module_id": m["id"]},
                        ) from exc
                m["saved_settings"] = saved
            else:
                m["saved_settings"] = {}
        return {**static, "mode": mode, "static_config_sha256": sha, "modules": modules}

    def _redactions(self):
        return dict(
            project_root=self.config.project_root,
            addresses=tuple(
                item.address
                for item in (*self.config.instrument_resources, *self.config.instrument_instances)
                if item.address
            ),
        )

    def events(self, active_only, limit, channel="local"):
        self.channel_mode(channel)
        events = self.runtime.events
        rows = events.active_events()[:limit] if active_only else events.recent_events(limit)
        data = [asdict(e) for e in rows]
        if channel == "relay":
            data = sanitize_events(data, **self._redactions())
        return {"events": data}

    def runs_listing(self, limit, cursor=None, channel="local"):
        self.channel_mode(channel)
        listing = self.runs.listing(limit, cursor)
        if channel == "relay":
            listing["runs"] = [sanitize_run_info(row) for row in listing["runs"]]
        return listing

    def run_info(self, key, channel="local"):
        self.channel_mode(channel)
        info = self.runs.info(key)
        return sanitize_run_info(info) if channel == "relay" else info

    @staticmethod
    def _key_hash(job):
        key = job.get("idempotency_key")
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,256}", key):
            raise ApiError(
                "INVALID_IDEMPOTENCY_KEY", "Expected 1..256 printable ASCII characters", 400
            )
        return digest(key)

    @staticmethod
    def _lookup(db, channel, key_hash, request_hash):
        row = db.execute(
            "SELECT request_sha256,job_id,result FROM stage_keys WHERE channel=? AND key_sha256=?",
            (channel, key_hash),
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

    async def control(self, job, received, *, channel="local"):
        mode = self.channel_mode(channel)
        if mode not in ("approval_required", "auto_run"):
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
        if action == "resume" and mode != "auto_run":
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
                previous = self._lookup(db, channel, key_hash, request_hash)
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
                    "INSERT INTO stage_keys(channel,key_sha256,request_sha256,job_id) VALUES(?,?,?,?)",
                    (channel, key_hash, request_hash, job_id),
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
        self, channel, key_hash, request_hash, job_id=None, review=None, result=None, owner=None
    ):
        # A committed reservation without a result must never create a second bundle.
        with closing(sqlite3.connect(self.db, timeout=0.1 if owner else 5)) as db, db:
            if job_id is not None:
                db.execute("BEGIN IMMEDIATE")
            previous = self._lookup(db, channel, key_hash, request_hash)
            if previous is not None or job_id is None:
                return previous
            db.execute(
                "INSERT INTO stage_keys(channel,key_sha256,request_sha256,job_id) VALUES(?,?,?,?)",
                (channel, key_hash, request_hash, job_id),
            )
            if review is None:
                return
            expired = self.approvals.admit(db, review, result, owner)
        if expired:
            self._resolve_review(expired)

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
                review.channel,
                key_hash,
                request_hash,
                review.job_id,
                review,
                result,
                runtime.run_instance_id,
            )
            if previous is not None:
                return previous
            admitted = True
        finally:
            if not admitted:
                runtime._on_progress(RunProgress(RunState.IDLE))
                runtime._end_sequence()
        self._start_background(review)

    def _start_background(self, review):
        task = asyncio.create_task(self._execute(review))
        self.runtime._sequence_task = task
        task.add_done_callback(self._auto_done)

    @staticmethod
    def _auto_done(task):
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.error("Unexpected background API job failure", exc_info=error)

    def submit(
        self, job, *, module_id=None, module_action=None, channel="local", received: float | None = None
    ):
        mode = self.channel_mode(channel)
        auto = mode == "auto_run"
        if module_id is not None:
            job = dict(job, module_id=module_id, action=module_action)
        if received is None:
            received = time.time()
        action = job.get("action")
        job_id = uuid4().hex
        running = action == "run" or module_id is not None
        keyed = running or (action == "stage" and "idempotency_key" in job)
        reserved = False
        try:
            if (
                mode == "off"
                or (running and mode == "preflight_only")
                or (not running and action not in ("preflight", "stage"))
            ):
                raise ApiError("WRITE_FORBIDDEN", "Action disabled in this mode", 403)
            if keyed:
                remote = channel == "relay" and self.approval_secret is not None
                if running and not auto and not (self.runtime.approval_ui or remote):
                    raise ApiError("APPROVAL_UI_REQUIRED", "Local operator UI required", 403)
                key_hash, request_hash = self._key_hash(job), digest(job)
                with self._stage_lock:
                    previous = self._key_request(channel, key_hash, request_hash)
                    if previous is None and running and auto:
                        # Don't plan against partially applied settings from a busy station.
                        self.runtime_result(self._check_auto_available(module_id))
                if previous is not None:
                    return self._report(self._current(previous), channel)

            plan = self._preflight()
            result = plan.validate(job, channel=channel)
            result["job_id"] = job_id
            review = None
            if running:
                api = self.config.api
                ttl = api.job_ttl_seconds if auto else api.approval_ttl_seconds
                review = Review.create(job, result, plan, received, ttl, channel=channel, auto=auto)
                if auto:
                    with self._stage_lock:
                        # An identical submission may have won while this worker validated.
                        previous = self._key_request(channel, key_hash, request_hash)
                        if previous is None:
                            previous = self.runtime_result(
                                self._admit_auto(key_hash, request_hash, review, result)
                            )
                    return self._report(
                        self._current(previous) if previous is not None else result, channel
                    )
            with self._stage_lock if keyed else nullcontext():
                if keyed:
                    previous = self._key_request(
                        channel, key_hash, request_hash, job_id, review, result
                    )
                    if previous is not None:
                        return self._report(self._current(previous), channel)
                    if running:
                        with self._review_lock:
                            self._pending_reviews[job_id] = review
                            if self.runtime.approval_ui:
                                self.runtime.messages.put(
                                    RuntimeMessage("approval_request", review)
                                )
                        # Headless stations may have neither a dialog timer nor a polling client.
                        # Drop the private review on expiry. SQLite expires on lookup/admission.
                        loop = self.runtime._loop
                        if loop is not None and loop.is_running():
                            try:
                                loop.call_soon_threadsafe(
                                    loop.call_later,
                                    review.expires_at - time.time(),
                                    self._resolve_review,
                                    job_id,
                                )
                            except RuntimeError:
                                logging.debug("Runtime closed before review expiry scheduling", exc_info=True)
                        return self._report(result, channel)
                    reserved = True
                if action == "stage":
                    plan.stage(job, result)
                self.record(job_id, action, result, channel)
            return self._report(result, channel)
        except OSError as exc:
            state = "result_unknown" if reserved else "failed"
            self.record(job_id, action, dict(state=state, code="STORAGE_ERROR"), channel)
            if channel == "relay":
                raise ApiError("STORAGE_ERROR", "Station file operation failed", 500) from exc
            raise
        except (ApiError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            error = exc if isinstance(exc, ApiError) else ApiError("INVALID_JOB", str(exc))
            state = "result_unknown" if reserved else "failed"
            self.record(job_id, action, dict(state=state, code=error.code), channel)
            if channel == "relay":
                raise self._relay_error(error) from exc
            if error is exc:
                raise
            raise error from exc

    def _relay_error(self, error):
        clean = sanitize_job_report(
            {"message": str(error), "details": error.details}, **self._redactions()
        )
        return ApiError(error.code, clean["message"], error.status, clean["details"])

    def _report(self, result, channel):
        return sanitize_job_report(result, **self._redactions()) if channel == "relay" else result

    def record(self, job_id, action, result, channel="local"):
        payload = json.dumps(result, allow_nan=False)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT INTO audit(job_id,created_at,action,state,result,channel) VALUES(?,?,?,?,?,?)",
                (job_id, time.time(), str(action)[:32], result["state"], payload, channel),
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
                        "SELECT job_id,channel,created_at,action,state FROM audit ORDER BY id DESC LIMIT ?",
                        (limit,),
                    )
                ]
            }

    def job(self, key, channel="local"):
        self.channel_mode(channel)
        _, result = self._stored_job(key)
        return self._report(self._current(result), channel)

    def _stored_job(self, key):
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT channel,result FROM stage_keys WHERE job_id=?", (key,)).fetchone()
            if not row:
                row = db.execute("SELECT channel,result FROM audit WHERE job_id=?", (key,)).fetchone()
            if not row:
                raise ApiError("JOB_NOT_FOUND", key, 404)
            if row[1] is None:
                return row[0], {"job_id": key, "state": "result_unknown"}
            return row[0], json.loads(row[1])

    def _current(self, result):
        if result["state"] == "awaiting_approval" and time.time() >= result["expires_at"]:
            expired = RunApprovals.expire(self.db, result["job_id"])
            self._resolve_review(result["job_id"])
            return expired
        if result["state"] in ("preparing", "starting"):
            status = self.runtime_snapshot(True)
            if result["run_instance_id"] == status["run_instance_id"]:
                result.update(
                    state=status["phase"], run_id=status["run_id"], progress=status["progress"]
                )
        return result

    def approval_review(self, job_id, channel="relay"):
        invalid = ApiError("APPROVAL_INVALID", "Approval request is no longer pending", 409)
        if channel != "relay":
            raise invalid
        with self._review_lock:
            review = self._pending_reviews.get(job_id)
        if review is not None and review.channel != "relay":
            raise invalid
        owner, result = self._stored_job(job_id)
        if owner != "relay":
            raise invalid
        report = self._report(self._current(result), channel)
        if report["state"] == "expired":
            raise ApiError("APPROVAL_EXPIRED", "Approval request expired", 409)
        if review is None or report["state"] != "awaiting_approval":
            raise invalid
        relay = self.config.api.relay
        review_body = dict(
            station_id=relay.station_id,
            job_id=job_id,
            state=report["state"],
            action=review.action,
            module_id=review.module_id,
            approval_fingerprint=review.fingerprint,
            expires_at=review.expires_at,
            sequence_bundle_sha256=report["sequence_bundle_sha256"],
            total_steps=review.steps,
            **{k: report[k] for k in ("expected_columns", "scan_points") if k in report},
            ordered_execution_plan=report["ordered_execution_plan"],
            deferred_checks=report["deferred_checks"],
            warnings=report.get("warnings", []),
            previews=sanitize_review_previews(
                review, resources=self.config.resource_payload("measurement"),
                upload_raw_module_settings=relay.upload_raw_module_settings,
                **self._redactions(),
            ),
        )
        envelope = json.dumps(
            {"status": 200, "body": review_body},
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(envelope) > self.config.api.max_body_bytes:
            raise ApiError(
                "REVIEW_TOO_LARGE",
                "Approval review exceeds relay payload limit; review locally",
                413,
            )
        return review_body

    def recheck(self, review):
        review.check_time()
        try:
            plan = self._preflight()
            current = plan.validate(json.loads(review.request), channel=review.channel)
        except (OSError, ValueError, ApiError) as exc:
            raise ApiError("APPROVAL_STALE", f"Revalidation failed: {exc}", 409) from exc
        if current["approval_fingerprint"] != review.fingerprint:
            raise ApiError("APPROVAL_STALE", "Sequence or station changed. Submit again.", 409)

        return plan

    async def remote_decide(self, payload: dict) -> dict:
        if self.channel_mode("relay") not in ("approval_required", "auto_run"):
            raise ApiError("WRITE_FORBIDDEN", "Relay approvals disabled in this mode", 403)
        if self.approval_secret is None:
            raise ApiError("REMOTE_APPROVAL_DISABLED", "No relay approval secret", 403)
        if not isinstance(payload, dict) or payload.keys() != {
            "station_id",
            "job_id",
            "decision",
            "approval_fingerprint",
            "nonce",
            "expires_at",
            "signature",
        }:
            raise ApiError("INVALID_JOB", "Invalid approval fields")
        fields = payload.copy()
        signature = fields.pop("signature")
        job_id = fields["job_id"]
        fingerprint = fields["approval_fingerprint"]
        nonce = fields["nonce"]
        expires = fields["expires_at"]
        if (
            fields["station_id"] != self.config.api.relay.station_id
            or fields["decision"] not in ("approve", "reject")
            or not isinstance(job_id, str)
            or not job_id
            or not isinstance(fingerprint, str)
            or not fingerprint
            or not isinstance(nonce, str)
            or not re.fullmatch(r"[!-~]{16,128}", nonce)
            or type(expires) not in (int, float)
            or (type(expires) is float and not math.isfinite(expires))
            or not isinstance(signature, str)
            or not re.fullmatch(r"[a-fA-F0-9]{64}", signature)
        ):
            raise ApiError("INVALID_JOB", "Invalid approval values")
        if time.time() >= expires:
            raise ApiError("APPROVAL_EXPIRED", "Approval signature expired", 409)
        try:
            expected = sign_remote_approval(self.approval_secret, **fields)
        except UnicodeEncodeError as exc:
            raise ApiError("INVALID_JOB", "Invalid approval text") from exc
        if not hmac.compare_digest(expected, signature.lower()):
            raise ApiError("INVALID_APPROVAL_SIGNATURE", "Invalid approval signature", 403)
        with self._review_lock:
            review = self._pending_reviews.get(job_id)
        if review is None or review.channel != "relay":
            raise ApiError("APPROVAL_INVALID", "No pending relay approval", 409)
        if review.fingerprint != fingerprint:
            raise ApiError("APPROVAL_FINGERPRINT_MISMATCH", "Approval fingerprint differs", 409)
        if expires > review.expires_at:
            raise ApiError("APPROVAL_EXPIRED", "Signature outlives approval", 409)
        approve = fields["decision"] == "approve"
        try:
            if approve:
                await self._check_auto_available(review.module_id)
                review.check_time()
            await asyncio.to_thread(self.approvals.consume_nonce, nonce, job_id, expires)
            if not approve:
                return self._report(await self.decide(review, False), "relay")

            # Recheck after the nonce write, then hand off the lease without yielding.
            await self._check_auto_available(review.module_id)
            runtime = self.runtime
            runtime._begin_sequence(RuntimePhase.PREPARING, job_id)
            admitted = False
            try:
                result = self.approvals.change(
                    review, "approved", prepare_owner=runtime.run_instance_id
                )
                self._resolve_review(job_id)
                if result["state"] == "preparing":
                    self._start_background(review)
                    admitted = True
            finally:
                if not admitted:
                    runtime._on_progress(RunProgress(RunState.IDLE))
                    runtime._end_sequence()
        except InstrumentError as exc:
            raise self._relay_error(ApiError(exc.code, str(exc), 409)) from exc
        except ApiError as exc:
            raise self._relay_error(exc) from exc
        return self._report(result, "relay")

    async def decide(self, review, approve):
        if not approve and time.time() >= review.expires_at:
            decision = await asyncio.to_thread(RunApprovals.expire, self.db, review.job_id)
            self._resolve_review(review.job_id)
            return decision
        decision = await asyncio.to_thread(
            self.approvals.change, review, "approved" if approve else "rejected"
        )
        self._resolve_review(review.job_id)
        if decision["state"] != "approved":
            return decision
        return await self._execute(review, background=False)

    async def _execute(self, review, *, background=True):
        runtime = self.runtime
        # Both auto-run and remote approval acquire the lease before scheduling the task.
        acquired = background
        before = runtime.logger.paths
        terminal = "interrupted"
        details = {}
        try:
            if not acquired:
                runtime._begin_sequence(RuntimePhase.PREPARING, review.job_id)
                acquired = True
            state = await runtime._run_approved(review, details, already_preparing=background)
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
            if not background:
                raise
            runtime._on_progress(RunProgress(RunState.FAULTED, message=str(exc)))
        finally:
            if background and terminal == "interrupted":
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
