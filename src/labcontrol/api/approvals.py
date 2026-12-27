"""Single-use local operator approvals. Only digests and job reports go to SQLite."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

from .planning import ApiError, digest
from .policy import checked


@dataclass(frozen=True)
class Review:
    job_id: str
    fingerprint: str
    expires_at: float
    nonce: str
    request: str
    initial_state_digest: str
    steps: int
    previews: tuple[tuple[str, str], ...]
    action: str
    module_id: str | None
    overwrite_modules: frozenset[str]

    @classmethod
    def create(cls, job, result, plan, received, default_ttl=900):
        deadline = received + min(job.get("ttl_seconds", default_ttl), 900)
        execution = result["ordered_execution_plan"]
        overwrite = set(execution["to_disable"])
        overwrite.update(step["module_id"] for step in execution["ordered_apply_steps"])
        module_id = job.get("module_id")
        targets = {module_id} if module_id else set(plan.settings) | overwrite
        return cls(
            result["job_id"],
            result["approval_fingerprint"],
            deadline,
            secrets.token_hex(32),
            json.dumps(job, allow_nan=False),
            result["initial_state_digest"],
            result["total_steps"],
            (
                *([("Submitted SEQ", job["sequence_text"])] if "sequence_text" in job else []),
                (
                    "Execution plan",
                    json.dumps(
                        {
                            "action": job["action"],
                            "module_id": module_id,
                            "ordered_execution_plan": execution,
                            "deferred_checks": result["deferred_checks"],
                        },
                        indent=2,
                    ),
                ),
                *(
                    (path.relative_to(plan.root).as_posix(), text)
                    for path, text in plan.sources.items()
                ),
                (
                    "Active modules",
                    json.dumps(
                        {
                            key: {
                                "confirmation": plan.modules[key]["settings_confirmation"],
                                "settings": plan.settings.get(key),
                            }
                            for key in sorted(targets)
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                ),
            ),
            job["action"],
            module_id,
            frozenset(overwrite),
        )

    @property
    def binding(self):
        return digest(
            [
                self.job_id,
                self.fingerprint,
                self.nonce,
                self.expires_at,
                self.request,
                self.action,
                self.module_id,
                sorted(self.overwrite_modules),
                self.previews,
            ]
        )

    def check_time(self):
        if time.time() >= self.expires_at:
            raise ApiError("APPROVAL_EXPIRED", "Approval request expired", 409)


class RunApprovals:
    """One outstanding request per station. Terminal reports stay in the shared key registry."""

    def __init__(self, path):
        self.path = path
        # A second process must not recover the live operator's pending or dispatched job.
        lock = checked(path.parent, path.with_name("approval-owner.sqlite"))
        self.owner = sqlite3.connect(lock, timeout=0)
        try:
            self.owner.execute("BEGIN EXCLUSIVE")
            self.recover()
        except sqlite3.Error:
            self.owner.close()
            raise

    def recover(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS active_run(
                station INTEGER PRIMARY KEY CHECK(station=1),
                job_id TEXT NOT NULL, state TEXT NOT NULL, binding TEXT NOT NULL)"""
            )
            db.execute(
                "UPDATE audit SET state='result_unknown' "
                "WHERE state='dispatched' AND action IN ('pause','resume','stop')"
            )
            row = db.execute("SELECT job_id,state FROM active_run").fetchone()
            if row:
                state = "result_unknown" if row[1] == "dispatched" else "cancelled_on_restart"
                self._save(db, row[0], state)

    @staticmethod
    def _save(db, job_id, state, result=None, **changes):
        if result is None:
            (raw,) = db.execute(
                "SELECT result FROM stage_keys WHERE job_id=?", (job_id,)
            ).fetchone()
            result = json.loads(raw)
        result.update(changes)
        result["ok"] = state in (
            "awaiting_approval",
            "approved",
            "preparing",
            "dispatched",
            "completed",
        )
        if state in ("awaiting_approval", "approved", "preparing", "dispatched"):
            db.execute("UPDATE active_run SET state=? WHERE job_id=?", (state, job_id))
        else:
            db.execute("DELETE FROM active_run WHERE job_id=?", (job_id,))
        result["state"] = "starting" if state == "dispatched" else state
        return RunApprovals.record(db, job_id, state, result)

    @staticmethod
    def record(db, job_id, state, result):
        data = json.dumps(result, allow_nan=False)
        db.execute("UPDATE stage_keys SET result=? WHERE job_id=?", (data, job_id))
        db.execute(
            """INSERT OR REPLACE INTO audit(job_id,created_at,action,state,result)
                      VALUES(?,?,?,?,?)""",
            (job_id, time.time(), result.get("action", "run"), state, data),
        )
        db.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id)-5000 FROM audit)")
        return result

    def admit(self, db, review, result, owner=None):
        review.check_time()
        row = db.execute(
            """SELECT a.job_id,a.state,k.result FROM active_run a
                            JOIN stage_keys k ON k.job_id=a.job_id"""
        ).fetchone()
        if row:
            if row[1] == "awaiting_approval" and json.loads(row[2])["expires_at"] <= time.time():
                self._save(db, row[0], "expired")
            elif owner is not None:
                raise ApiError("RUNTIME_BUSY", "Another job is active", 409)
            else:
                raise ApiError("APPROVAL_BUSY", "Another approval request is outstanding", 409)
        state = "preparing" if owner is not None else "awaiting_approval"
        result.update(
            run_instance_id=owner,
            run_id=None,
            expires_at=review.expires_at,
        )
        db.execute(
            "INSERT INTO active_run VALUES(1,?,?,?)",
            (review.job_id, state, review.binding),
        )
        self._save(db, review.job_id, state, result)

    def change(self, review, state, **changes):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state FROM active_run WHERE job_id=? AND binding=?",
                (review.job_id, review.binding),
            ).fetchone()
            if state in ("approved", "rejected"):
                expected = ("awaiting_approval",)
            elif state == "preparing":
                expected = ("approved",)
            elif state == "dispatched":
                expected = ("preparing",)
            else:
                expected = ("approved", "preparing", "dispatched")
            if not row or row[0] not in expected:
                raise ApiError("APPROVAL_INVALID", "Invalid or already consumed approval", 409)
            if state == "dispatched":
                review.check_time()
            if state in ("approved", "rejected") and time.time() >= review.expires_at:
                state = "expired"
            if state == "interrupted":
                state = "result_unknown" if row[0] == "dispatched" else "failed"
            return self._save(db, review.job_id, state, **changes)

    @staticmethod
    def expire(path, job_id):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM active_run WHERE job_id=?", (job_id,)).fetchone()
            if row and row[0] == "awaiting_approval":
                return RunApprovals._save(db, job_id, "expired")
            (data,) = db.execute(
                "SELECT result FROM stage_keys WHERE job_id=?", (job_id,)
            ).fetchone()
            return json.loads(data)
