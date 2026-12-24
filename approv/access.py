"""Who may view or act on a workflow case."""

from __future__ import annotations

import json

ADMIN_ROLE = "ADMIN"
AUDIT_PERMISSION = "access_audit_logs"


def can_do_task(task: dict, wf_def_id: int, started_by: int, user) -> bool:
    """A task for a person is theirs; a task for roles is open to their holders.

    The starter cannot take a task for roles unless the step allows it.
    """
    roles = json.loads(task["roles_json"] or "[]")
    if roles:
        if started_by == user.user_id and not task["allow_self"]:
            if task["assignee_id"] != user.user_id:
                return False
        if any(role in roles for role in user.roles_for(wf_def_id)):
            return True
    return task["assignee_id"] == user.user_id


def actionable_tasks(read, instance: dict, user) -> list[dict]:
    """The open tasks of a case that ``user`` may act on. ``read`` runs a query."""
    tasks = read(
        "SELECT * FROM tasks WHERE instance_id = ? AND status = 'open' ORDER BY task_id",
        (instance["instance_id"],),
    )
    return [
        t for t in tasks
        if can_do_task(t, instance["wf_def_id"], instance["started_by"], user)
        and not _already_approved(read, t, user.user_id)
    ]


def _already_approved(read, task: dict, user_id: int) -> bool:
    """Parallel approvals of one step must come from different people."""
    return bool(read(
        "SELECT 1 FROM tasks WHERE instance_id = ? AND activation = ? AND status = 'done' "
        "AND completed_by = ? LIMIT 1",
        (task["instance_id"], task["activation"], user_id),
    ))


def view_reasons(db, instance: dict, user) -> list[str]:
    """Why ``user`` may see ``instance``; empty if they may not."""
    wf_def_id = instance["wf_def_id"]
    reasons = []
    if ADMIN_ROLE in user.roles:
        reasons.append("Administrator")
    if AUDIT_PERMISSION in user.permissions_for(wf_def_id):
        where = "system-wide" if AUDIT_PERMISSION in user.permissions else "for this workflow"
        reasons.append(f"May read audit records {where}")
    if instance["started_by"] == user.user_id:
        reasons.append("Started this case")
    mine = actionable_tasks(db.execute_read, instance, user)
    if mine:
        roles = {r for t in mine for r in json.loads(t["roles_json"] or "[]")}
        held = [r for r in user.roles_for(wf_def_id) if r in roles]
        described = [f"{r} ({'system-wide' if r in user.roles else 'this workflow'})" for r in held]
        reasons.append("Can act on it now" + (f" as {', '.join(described)}" if described else ""))
    if db.execute_read_one(
        "SELECT 1 FROM audit_trail WHERE instance_id = ? AND user_id = ? LIMIT 1",
        (instance["instance_id"], user.user_id),
    ):
        reasons.append("Has acted on it before")
    return reasons


def can_view(db, instance: dict, user) -> bool:
    return bool(view_reasons(db, instance, user))
