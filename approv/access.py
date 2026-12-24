"""Who may view or act on a workflow case."""

from __future__ import annotations

import json

ADMIN_ROLE = "ADMIN"
AUDIT_PERMISSION = "access_audit_logs"
AGENT = "agent"  # the auth_source of an account used by software


def agent_may_act(step: dict, started_by: int, user) -> bool:
    """People decide. An agent fills in its own request, or a step that lets agents in."""
    if not user.is_agent:
        return True
    if step.get("assign") == "starter" and started_by == user.user_id:
        return True
    return step.get("allow_agents") is True


def can_do_task(task: dict, wf_def_id: int, started_by: int, user) -> bool:
    """Whether the task is ``user``'s own to act on. A claimed task belongs to its claimer."""
    if task.get("claimed_by") and task["claimed_by"] != user.user_id:
        return False
    return is_eligible(task, wf_def_id, started_by, user)


def is_eligible(task: dict, wf_def_id: int, started_by: int, user) -> bool:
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


def acting_as(read, task: dict, wf_def_id: int, started_by: int, user):
    """``user`` for their own task, someone they stand in for, or None.

    Standing in never lets someone approve their own request, whatever the step
    allows the requester to do in their own right.
    """
    if can_do_task(task, wf_def_id, started_by, user):
        return None if already_approved(read, task, user.user_id) else user
    if started_by == user.user_id:
        return None
    for person in user.delegations:
        if can_do_task(task, wf_def_id, started_by, person):
            if not already_approved(read, task, user.user_id, person.user_id):
                return person
    return None


def actionable_tasks(read, instance: dict, user) -> list[dict]:
    """The open tasks of a case that ``user`` may act on. ``read`` runs a query.

    Each carries ``acting_for``: the user, or whoever they stand in for.
    """
    tasks = read(
        "SELECT * FROM tasks WHERE instance_id = ? AND status = 'open' ORDER BY task_id",
        (instance["instance_id"],),
    )
    found = []
    for task in tasks:
        principal = acting_as(read, task, instance["wf_def_id"], instance["started_by"], user)
        if principal:
            found.append({**task, "acting_for": principal})
    # Their own first, then those they cover.
    return sorted(found, key=lambda t: t["acting_for"] is not user)


def already_approved(read, task: dict, *user_ids: int) -> bool:
    """Parallel approvals of one step must come from different people."""
    people = ", ".join(str(int(i)) for i in set(user_ids))
    return bool(read(
        "SELECT 1 FROM tasks WHERE instance_id = ? AND activation = ? AND status = 'done' "
        f"AND (completed_by IN ({people}) OR on_behalf_of IN ({people})) LIMIT 1",
        (task["instance_id"], task["activation"]),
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
        roles = {r for t in mine if t["acting_for"] is user for r in json.loads(t["roles_json"] or "[]")}
        held = [r for r in user.roles_for(wf_def_id) if r in roles]
        covered = sorted({t["acting_for"].username for t in mine if t["acting_for"] is not user})
        if covered:
            reasons.append(f"Stands in for {', '.join(covered)}")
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
