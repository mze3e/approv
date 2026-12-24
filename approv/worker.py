"""Run the jobs the engine records: timers, reminders, escalations and service calls.

The worker is a thread of the API process, which is the only writer. A job is
claimed, its call is made outside any transaction, and the outcome is saved. A
server that stops mid-call runs the job again on restart, so a service may see
a request twice.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta

from approv import ai, files, services
from approv.ai import agents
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
    if job["kind"] in ("remind", "notify", "finished"):
        _tell_people(db, job)
        return
    case = db.execute_read_one(
        """SELECT wi.form_data, v.workflow_yaml, v.form_yaml FROM workflow_instances wi
           JOIN workflow_versions v ON v.version_id = wi.version_id WHERE wi.instance_id = ?""",
        (job["instance_id"],),
    )
    from approv import definition

    step = definition.load(case["workflow_yaml"], case["form_yaml"])["steps"][job["step"]]
    if job["kind"] == "agent":
        _run_agent(db, job, step, json.loads(case["form_data"]))
        return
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


def _attached(read, instance_id: int) -> list[dict]:
    return read(
        "SELECT name, size, sha256 FROM attachments WHERE instance_id = ? AND removed_at IS NULL "
        "ORDER BY attachment_id", (instance_id,),
    )


def _load_for_agent(db: Database, rows: list[dict]) -> list[tuple[str, bytes | None]]:
    """Load only the files an agent can take; the rest are named without content."""
    found, taken, size = [], 0, 0
    for row in rows:
        fits = (agents.readable(row["name"]) and taken < agents.MAX_FILES
                and size + row["size"] <= agents.MAX_FILE_BYTES)
        if fits:
            taken, size = taken + 1, size + row["size"]
        found.append((row["name"], files.load(db.path, row["sha256"], db.store.remote) if fits else None))
    return found


def _run_agent(db: Database, job: dict, step: dict, data: dict) -> None:
    job_id = job["job_id"]
    rows = []
    try:
        if step.get("attachments"):
            rows = _attached(db.execute_read, job["instance_id"])
        attached = _load_for_agent(db, rows)
    except OSError:
        _fail(db, job_id, "An attached file could not be read")
        return
    result = failure = None
    try:
        result = agents.run(step, data, attached)
    except ai.AIError as e:
        failure = e
    with db.transaction() as tx:
        reply = result["reply"] if result else failure.reply
        # Cancelled meanwhile, perhaps because the case's data was removed: keep only what it cost.
        if tx.get("jobs", job_id)["status"] != "running":
            if reply:
                _record_run(tx, job, reply)
            return
        if failure:
            refused = isinstance(failure, ai.Refused)
            if reply or refused:
                _record_run(tx, job, reply, {"inputs": failure.inputs or {}}, note=str(failure))
            if refused:
                tx.update("jobs", job_id, {"status": "done", "last_error": ""})
                Case(tx, job["instance_id"]).agent_finished(job, {}, str(failure))
                return
        else:
            tx.update("jobs", job_id, {"status": "done", "last_error": ""})
            case = Case(tx, job["instance_id"])
            sure = result["confidence"] >= step.get("confidence", agents.CONFIDENCE)
            _record_run(tx, job, reply, result, note=result["reason"])
            note = f"{reply.model}, confidence {result['confidence']:.2f}. {result['reason']}"
            sent = result["inputs"]["fields"]
            changed = any(case.data.get(name) != value for name, value in sent.items()) or (
                step.get("attachments") and _attached(tx.read, job["instance_id"]) != rows)
            if changed:
                sure, note = False, f"The request changed while the agent was working. {note}"
            # A value the agent did not find leaves what is there alone.
            values = {k: v for k, v in result["values"].items() if v is not None}
            case.agent_finished(job, values, note[:1000], sure)
            return
    _fail(db, job_id, str(failure))


def _record_run(tx, job: dict, reply, result: dict | None = None, note: str = "") -> None:
    """What an agent was given, what it answered and what that cost."""
    cost = reply.cost_usd if reply else None
    tx.insert("agent_runs", {
        "instance_id": job["instance_id"], "step": job["step"], "model": reply.model if reply else "",
        "inputs_json": json.dumps((result or {}).get("inputs", {})),
        "outputs_json": json.dumps((result or {}).get("values", {})),
        "confidence_pct": round((result or {}).get("confidence", 0) * 100), "reason": note,
        "input_tokens": reply.input_tokens if reply else 0,
        "output_tokens": reply.output_tokens if reply else 0,
        "cost_microusd": None if cost is None else round(cost * 1_000_000),
    })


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
        if not follow_on_error or job["kind"] not in ("email", "sms", "http", "agent"):
            return
        if Case(tx, job["instance_id"]).job_gave_up(job, error):
            tx.update("jobs", job_id, {"status": "skipped"})


def link(instance_id: int, task_id: int | None = None) -> str:
    base = os.environ.get("APPROV_URL") or "http://localhost:8501"
    return f"{base.rstrip('/')}/?case={instance_id}" + (f"&task={task_id}" if task_id else "")


def _tell_people(db: Database, job: dict) -> None:
    """E-mail about a waiting task (new or a reminder) or a finished case."""
    case = db.execute_read_one(
        """SELECT wi.instance_id, wi.started_by, wi.outcome, wd.name FROM workflow_instances wi
           JOIN workflow_definitions wd ON wd.wf_def_id = wi.wf_def_id WHERE wi.instance_id = ?""",
        (job["instance_id"],),
    )
    number, task, addresses = case["instance_id"], None, []
    if job["kind"] == "finished":
        addresses = _emails(db, [case["started_by"]])
        subject = f"Your request #{number} is finished: {case['outcome']}"
        body = f"{case['name']} #{number} finished: {case['outcome']}.\n\n{link(number)}"
    else:
        task = db.execute_read_one("SELECT * FROM tasks WHERE task_id = ?", (job["task_id"],))
        if task and task["status"] == "open":
            addresses = _addresses(db, task, case["started_by"])
        reminder = "Reminder: " if job["kind"] == "remind" else ""
        subject = f"{reminder}{case['name']} #{number} is waiting for you"
        body = f"Step '{job['step']}' of {case['name']} #{number} needs you.\n\n{link(number, job['task_id'])}"
    sent = set(json.loads(job["payload_json"] or "{}").get("sent", []))
    failed = None
    for address in addresses:  # one message each, so nobody sees the others
        if address in sent:
            continue
        try:
            services.send_mail([address], subject, body)
            sent.add(address)
        except Exception as e:
            failed = type(e).__name__  # the others still get theirs
    if failed:
        with db.transaction() as tx:
            # Cancelled meanwhile, perhaps because the case's data was removed.
            if tx.get("jobs", job["job_id"])["status"] == "running":
                tx.update("jobs", job["job_id"], {"payload_json": json.dumps({"sent": sorted(sent)})})
        _fail(db, job["job_id"], f"Email failed ({failed})")
        return
    with db.transaction() as tx:
        if tx.get("jobs", job["job_id"])["status"] != "running":
            return
        tx.update("jobs", job["job_id"], {"status": "done", "last_error": ""})
        if job["kind"] == "remind" and task and task["status"] == "open":
            Case(tx, job["instance_id"]).record(task["step"], "Reminder", system=True)


def _emails(db: Database, user_ids) -> list[str]:
    ids = ", ".join(str(int(i)) for i in set(user_ids)) or "0"
    rows = db.execute_read(f"SELECT email FROM users WHERE is_active = 1 AND user_id IN ({ids})")
    return sorted({r["email"] for r in rows if r["email"]})


def _addresses(db: Database, task: dict, started_by: int) -> list[str]:
    """Who can act on a task now, including those standing in for them."""
    roles = json.loads(task["roles_json"])
    if task["claimed_by"]:
        people = {task["claimed_by"]}
    else:
        people = {task["assignee_id"]} if task["assignee_id"] else set()
        if roles:
            marks = ", ".join("?" * len(roles))
            people |= {r["user_id"] for r in db.execute_read(
                f"""SELECT DISTINCT g.user_id FROM
                    (SELECT user_id, role_id, 0 AS wf_def_id FROM user_roles
                     UNION ALL SELECT user_id, role_id, wf_def_id FROM scoped_roles) g
                    JOIN roles r ON r.role_id = g.role_id
                    WHERE g.wf_def_id IN (0, ?) AND r.role_name IN ({marks})""",
                (task["wf_def_id"], *roles),
            )}
            if not task["allow_self"] and started_by != task["assignee_id"]:
                people.discard(started_by)
    # Each approval of a step comes from a different person.
    done = set()
    for row in db.execute_read(
        "SELECT completed_by, on_behalf_of FROM tasks WHERE instance_id = ? AND activation = ? AND status = 'done'",
        (task["instance_id"], task["activation"]),
    ):
        done |= {row["completed_by"], row["on_behalf_of"]}
    people -= done
    if people:
        ids = ", ".join(str(int(i)) for i in people)
        cover = db.execute_read(
            f"""SELECT d.delegate_id FROM delegations d
                JOIN users u ON u.user_id = d.user_id AND u.is_active = 1
                WHERE d.user_id IN ({ids}) AND d.starts_at <= ? AND d.ends_at > ?""",
            (now(), now()),
        )
        # Standing in never reaches the requester.
        people |= {r["delegate_id"] for r in cover} - done - {started_by}
    return _emails(db, people)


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
