"""Run the jobs the engine records: timers, reminders, escalations and service calls.

The worker is a thread of the API process, which is the only writer. A job is
claimed, its call is made outside any transaction, and the outcome is saved. A
server that stops mid-call runs the job again on restart, so a service may see
a request twice.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta

from approv import services
from approv.db import Database, now
from approv.engine import Case

logger = logging.getLogger(__name__)

BACKOFF_SECONDS = 30


def recover(db: Database) -> None:
    """Put back jobs that were running when the server stopped."""
    with db.transaction() as tx:
        for job in tx.read("SELECT job_id FROM jobs WHERE status = 'running'"):
            tx.update("jobs", job["job_id"], {"status": "pending"})


def run_due(db: Database, at: datetime | None = None, stop: threading.Event | None = None) -> int:
    """Run every job due at ``at`` (now by default). Returns how many ran."""
    ran = 0
    seen: set[int] = set()
    while not (stop and stop.is_set()):
        due = db.execute_read_one(
            "SELECT job_id FROM jobs WHERE status = 'pending' AND run_at <= ? "
            f"AND job_id NOT IN ({', '.join(map(str, seen)) or 0}) ORDER BY run_at, job_id LIMIT 1",
            (at or now(),),
        )
        if not due:
            break
        seen.add(due["job_id"])
        try:
            _run(db, due["job_id"])
        except Exception:
            logger.exception("Job %s could not be run", due["job_id"])
            _fail(db, due["job_id"], "Internal error; see the server log")
        ran += 1
    return ran


def _run(db: Database, job_id: int) -> None:
    with db.transaction() as tx:
        job = tx.get("jobs", job_id)
        if job["status"] != "pending":
            return
        tx.update("jobs", job_id, {"status": "running", "attempts": job["attempts"] + 1})
    if job["kind"] in ("timer", "escalate"):
        with db.transaction() as tx:
            if tx.get("jobs", job_id)["status"] != "running":
                return
            tx.update("jobs", job_id, {"status": "done", "last_error": ""})
            if job["kind"] == "timer":
                Case(tx, job["instance_id"]).job_succeeded(job)
            else:
                task = tx.get("tasks", job["task_id"])
                if task["status"] == "open":
                    Case(tx, job["instance_id"]).escalate(task)
        return
    if job["kind"] == "remind":
        _remind(db, job)
        return
    case = db.execute_read_one(
        """SELECT wi.form_data, v.workflow_yaml, v.form_yaml FROM workflow_instances wi
           JOIN workflow_versions v ON v.version_id = wi.version_id WHERE wi.instance_id = ?""",
        (job["instance_id"],),
    )
    from approv import definition

    step = definition.load(case["workflow_yaml"], case["form_yaml"])["steps"][job["step"]]
    try:
        note, result = services.run(step, json.loads(case["form_data"]), f"approv-job-{job_id}")
    except services.ServiceError as e:
        _fail(db, job_id, str(e))
        return
    with db.transaction() as tx:
        # The case may have been cancelled while the call was being made.
        if tx.get("jobs", job_id)["status"] != "running":
            return
        tx.update("jobs", job_id, {"status": "done", "last_error": ""})
        Case(tx, job["instance_id"]).job_succeeded(job, result, note)


def _fail(db: Database, job_id: int, error: str) -> None:
    try:
        _record_failure(db, job_id, error, follow_on_error=True)
    except Exception:
        # The on_error path could not be taken; keep the job for an administrator.
        logger.exception("Job %s: its on_error path failed", job_id)
        _record_failure(db, job_id, f"{error}; its on_error path failed too", follow_on_error=False)


def _record_failure(db: Database, job_id: int, error: str, follow_on_error: bool) -> None:
    with db.transaction() as tx:
        job = tx.get("jobs", job_id)
        if job["status"] != "running":
            return
        if job["attempts"] < job["max_attempts"]:
            delay = timedelta(seconds=BACKOFF_SECONDS * 2 ** (job["attempts"] - 1))
            tx.update("jobs", job_id, {"status": "pending", "run_at": now() + delay, "last_error": error})
            return
        tx.update("jobs", job_id, {"status": "failed", "last_error": error})
        if follow_on_error and job["kind"] in ("email", "sms", "http") and Case(tx, job["instance_id"]).job_gave_up(job, error):
            tx.update("jobs", job_id, {"status": "skipped"})


def _remind(db: Database, job: dict) -> None:
    task = db.execute_read_one("SELECT * FROM tasks WHERE task_id = ?", (job["task_id"],))
    if task and task["status"] == "open":
        addresses = _addresses(db, task)
        if addresses:
            try:
                services.send_mail(
                    addresses, "Reminder: a request is waiting for you",
                    f"Case #{task['instance_id']} is waiting at step '{task['step']}'.",
                )
            except Exception as e:
                _fail(db, job["job_id"], f"Reminder email failed ({type(e).__name__})")
                return
    with db.transaction() as tx:
        if tx.get("jobs", job["job_id"])["status"] != "running":
            return
        tx.update("jobs", job["job_id"], {"status": "done", "last_error": ""})
        if task and task["status"] == "open":
            Case(tx, job["instance_id"]).record(task["step"], "Reminder", system=True)


def _addresses(db: Database, task: dict) -> list[str]:
    if task["assignee_id"]:
        rows = db.execute_read(
            "SELECT email FROM users WHERE user_id = ? AND is_active = 1", (task["assignee_id"],)
        )
    else:
        roles = json.loads(task["roles_json"])
        if not roles:
            return []
        marks = ", ".join("?" * len(roles))
        rows = db.execute_read(
            f"""SELECT DISTINCT u.email FROM users u
                JOIN (SELECT user_id, role_id, 0 AS wf_def_id FROM user_roles
                      UNION ALL SELECT user_id, role_id, wf_def_id FROM scoped_roles) g
                  ON g.user_id = u.user_id
                JOIN roles r ON r.role_id = g.role_id
                WHERE u.is_active = 1 AND g.wf_def_id IN (0, ?) AND r.role_name IN ({marks})""",
            (task["wf_def_id"], *roles),
        )
    return [r["email"] for r in rows if r["email"]]


class Worker(threading.Thread):
    def __init__(self, db: Database, interval: float):
        super().__init__(name="approv-worker", daemon=True)
        self.db, self.interval = db, interval
        self.stopping = threading.Event()

    def run(self):
        while not self.stopping.wait(self.interval):
            try:
                run_due(self.db, stop=self.stopping)
            except Exception:
                logger.exception("The worker could not read its jobs; will try again")

    def stop(self):
        self.stopping.set()
        self.join(timeout=60)
