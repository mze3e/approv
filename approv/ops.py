"""Running ApproV: backups, restore drills, health and retention."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from flashduck import Store
from flashduck.remote import open_remote

from approv import audit, files
from approv.db import Database, _plain, now

logger = logging.getLogger(__name__)

LAST_BACKUP = "last_backup"
BACKUP_ERROR = "backup_error"
LAST_DRILL = "last_drill"
RETENTION = "retention_days:"
# Files of cleared cases that are still to be deleted.
DOOMED = "retention_files"


def _endpoint() -> str | None:
    return os.environ.get("APPROV_S3_ENDPOINT") or None


def backup_hours() -> float:
    return float(os.environ.get("APPROV_BACKUP_HOURS") or 24)


def _setting(db: Database, name: str):
    value = db.setting(name)
    return json.loads(value) if value else None


def _keep(db: Database, name: str, value) -> None:
    with db.transaction() as tx:
        tx.set_setting(name, json.dumps(value))


def _stamp() -> str:
    return now().isoformat(" ", "seconds")


# --- Backup ---


def backup(db: Database, destination: str) -> int:
    """Write a backup and record how it went."""
    try:
        number = db.backup(destination)
    except Exception as e:
        _keep(db, BACKUP_ERROR, {"at": _stamp(), "destination": destination, "error": str(e)})
        raise
    _keep(db, LAST_BACKUP, {"at": _stamp(), "copy": number, "destination": destination})
    _keep(db, BACKUP_ERROR, None)
    return number


def backup_due(db: Database) -> bool:
    """Whether a scheduled backup is owed. A restart does not reset the clock."""
    destination = os.environ.get("APPROV_BACKUP")
    if not destination:
        return False
    last = _setting(db, LAST_BACKUP)
    if not last or last["destination"] != destination:
        return True
    return now() - datetime.fromisoformat(last["at"]) >= timedelta(hours=backup_hours())


# --- Restore ---


def restore_into(path: Path, origin: str, copy: int | None = None, target: str | None = None) -> Path:
    """Rebuild a data folder at ``path`` from a backup, and check its attached files."""
    endpoint = _endpoint()
    path = Store.restore(path, origin, copy=copy, remote=target, endpoint_url=endpoint)
    files.copy_in(path, open_remote(origin, endpoint))
    if target is not None:
        files.copy_out(path, open_remote(target, endpoint))
    if target is None:
        # FlashDuck would otherwise keep writing to the backup it came from.
        (path / "flashduck.json").write_text(json.dumps({"remote": None, "endpoint_url": endpoint}))
    damaged = files.missing(path)
    if damaged:
        raise OSError(
            f"The data is restored into {path}, but these attached files are missing or "
            f"damaged in the backup: {', '.join(damaged)}"
        )
    return path


def check_backup(source: str) -> dict:
    """Restore ``source`` into a temporary folder and read it. Changes nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        path = restore_into(Path(tmp) / "data", source)
        with Store.open(path, read_only=True) as store:
            chain = audit.check(lambda sql: _plain(store.query(sql)))
            counts = store.query("""SELECT (SELECT count(*) FROM users) AS users,
                (SELECT count(*) FROM workflow_definitions) AS workflows,
                (SELECT count(*) FROM workflow_instances) AS cases,
                (SELECT max(created_at) FROM audit_trail) AS newest_entry""")[0]
    if not chain["ok"]:
        raise ValueError("The backup restores, but its audit trail does not verify")
    return _plain([counts])[0]


def drill(db: Database, source: str) -> dict:
    """Run a restore drill and record the result."""
    try:
        result = {"ok": True, **check_backup(source)}
    except Exception as e:
        logger.warning("Restore drill failed", exc_info=True)
        result = {"ok": False, "error": str(e)}
    result = {"at": _stamp(), "source": source, **result}
    _keep(db, LAST_DRILL, result)
    return result


# --- Health ---


def health(db: Database, worker_alive: bool | None) -> dict:
    """What an administrator needs to know; ``worker_alive`` is None if it is off."""
    jobs = {r["status"]: r["n"] for r in db.execute_read("SELECT status, count(*) AS n FROM jobs GROUP BY status")}
    cases = {
        r["status"]: r["n"]
        for r in db.execute_read("SELECT status, count(*) AS n FROM workflow_instances GROUP BY status")
    }
    late_jobs = db.execute_read_one(
        "SELECT count(*) AS n FROM jobs WHERE status = 'pending' AND run_at < ?",
        (now() - timedelta(minutes=10),),
    )["n"]
    chain = audit.check(db.execute_read)
    try:
        release = version("approv")
    except PackageNotFoundError:
        release = "unknown"
    destination = os.environ.get("APPROV_BACKUP") or None
    result = {
        "version": release,
        "storage": db.remote_url,
        "unconfirmed": db.unconfirmed,
        "data_bytes": sum(p.stat().st_size for p in db.path.rglob("*") if p.is_file()),
        "worker_alive": worker_alive,
        "jobs": jobs,
        "cases": cases,
        "audit": chain,
        "backup": {
            "destination": destination, "every_hours": backup_hours(),
            "last": _setting(db, LAST_BACKUP), "error": _setting(db, BACKUP_ERROR),
        },
        "drill": _setting(db, LAST_DRILL),
    }
    result["warnings"] = _warnings(result, late_jobs)
    return result


def _warnings(state: dict, late_jobs: int) -> list[str]:
    found = []
    if state["storage"] is None:
        found.append("Data is only on this server. Set a storage location.")
    if state["unconfirmed"]:
        found.append("The latest changes are not yet copied to storage.")
    if state["worker_alive"] is False:
        found.append("The worker is not running; timers and e-mail are on hold.")
    if late_jobs:
        found.append(f"{late_jobs} jobs are more than ten minutes late.")
    if state["jobs"].get("failed"):
        found.append(f"{state['jobs']['failed']} jobs failed. See Workflow Admin, Jobs.")
    if state["cases"].get("failed"):
        found.append(f"{state['cases']['failed']} cases need attention.")
    if not state["audit"]["ok"]:
        found.append("The audit trail does not verify: it was altered.")
    saved = state["backup"]
    if not saved["destination"]:
        found.append("No scheduled backup. Set APPROV_BACKUP.")
    elif saved["error"]:
        found.append(f"The last backup failed: {saved['error']['error']}")
    elif not saved["last"]:
        found.append("No backup has been written yet.")
    elif now() - datetime.fromisoformat(saved["last"]["at"]) > timedelta(
        hours=2 * saved["every_hours"]
    ):
        found.append("The last backup is older than it should be.")
    if state["drill"] is None:
        found.append("No backup has been test-restored yet.")
    elif not state["drill"]["ok"]:
        found.append("The last restore drill failed.")
    return found


# --- Retention ---


def retention_days(db: Database, wf_def_id: int) -> int | None:
    return _setting(db, f"{RETENTION}{wf_def_id}")


def set_retention(db: Database, wf_def_id: int, days: int | None) -> None:
    _keep(db, f"{RETENTION}{wf_def_id}", days)


def expired(read, wf_def_id: int, days: int) -> list[int]:
    """Finished cases older than ``days`` whose data is still there."""
    rows = read(
        "SELECT instance_id FROM workflow_instances WHERE wf_def_id = ? AND purged_at IS NULL "
        "AND status IN ('completed', 'cancelled') AND completed_at < ? ORDER BY instance_id",
        (wf_def_id, now() - timedelta(days=days)),
    )
    return [r["instance_id"] for r in rows]


def apply_retention(db: Database) -> int:
    """Remove the data of expired cases. Returns how many cases were cleared.

    Answers, attached files and queued messages go. The audit trail stays, so it
    still shows who did what and when, including any comments.
    """
    _delete_doomed(db)  # left over from a run where storage failed
    cleared = 0
    for row in db.execute_read("SELECT wf_def_id FROM workflow_definitions"):
        days = retention_days(db, row["wf_def_id"])
        if not days:
            continue
        for instance_id in expired(db.execute_read, row["wf_def_id"], days):
            _clear(db, instance_id, days)
            cleared += 1
    _delete_doomed(db)
    return cleared


def _clear(db: Database, instance_id: int, days: int) -> None:
    with db.files_lock, db.transaction() as tx:
        case = tx.get("workflow_instances", instance_id)
        tx.update("workflow_instances", instance_id, {"form_data": "{}", "purged_at": now()})
        for job in tx.read("SELECT job_id, status FROM jobs WHERE instance_id = ?", (instance_id,)):
            changes = {"payload_json": None, "last_error": None}
            # Nothing about a cleared case is sent or retried.
            if job["status"] in ("pending", "running", "failed"):
                changes["status"] = "cancelled"
            tx.update("jobs", job["job_id"], changes)
        # The record of what an agent was given and answered is case data too.
        for run in tx.read("SELECT run_id FROM agent_runs WHERE instance_id = ?", (instance_id,)):
            tx.update("agent_runs", run["run_id"], {"inputs_json": "{}", "outputs_json": "{}", "reason": ""})
        attached = tx.read(
            "SELECT attachment_id, sha256 FROM attachments WHERE instance_id = ?", (instance_id,)
        )
        for item in attached:
            tx.update("attachments", item["attachment_id"], {"removed_at": now()})
        if attached:
            row = tx.get("settings", DOOMED)
            waiting = set(json.loads(row["value"]) if row else [])
            tx.set_setting(DOOMED, json.dumps(sorted(waiting | {item["sha256"] for item in attached})))
        tx.insert("audit_trail", {
            "instance_id": instance_id, "status": case["current_status"], "action": "Data removed",
            "description": f"Answers and files removed {days} days after the case finished",
            "user_id": None, "role_name": "",
        })


def _delete_doomed(db: Database) -> None:
    """Delete the files of cleared cases; what fails is tried again next time."""
    with db.files_lock:
        waiting = _setting(db, DOOMED) or []
        left = []
        for digest in waiting:
            # Identical files are stored once, so keep any that another case still uses.
            if db.execute_read_one(
                "SELECT 1 FROM attachments WHERE sha256 = ? AND removed_at IS NULL LIMIT 1", (digest,)
            ):
                continue
            try:
                files.delete(db.path, digest, db.store.remote)
            except Exception:
                logger.warning("Could not delete an expired file; will try again", exc_info=True)
                left.append(digest)
        if waiting != left:
            _keep(db, DOOMED, left)
