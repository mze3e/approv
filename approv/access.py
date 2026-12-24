"""Who may view or act on a workflow instance."""

from __future__ import annotations

ADMIN_ROLE = "ADMIN"
AUDIT_PERMISSION = "access_audit_logs"


def step_config(workflow_config: dict, status: str) -> dict:
    return workflow_config.get("workflow", {}).get(status) or {}


def self_approval_allowed(workflow_config: dict, step: dict) -> bool:
    """Whether the person who started a case may act on a step that names roles."""
    return step.get("allow_self_approval", workflow_config.get("allow_self_approval", False)) is True


def can_act(step: dict, user_roles: list[str], is_starter: bool, allow_self: bool = False) -> bool:
    """A step with roles accepts any of them; without roles, only the starter.

    The starter cannot act on a step with roles unless ``allow_self`` is set.
    """
    roles = step.get("role")
    if roles is None:
        roles = []
    if not isinstance(roles, list):
        return False  # malformed: nobody may act until the definition is fixed
    if roles:
        if is_starter and not allow_self:
            return False
        return any(role in roles for role in user_roles)
    return is_starter


def _waiting_step(workflow_config: dict, instance: dict) -> dict | None:
    if instance.get("completed_at"):
        return None
    step = step_config(workflow_config, instance["current_status"])
    return step if step.get("require_user_action", False) else None


def can_act_on_instance(workflow_config: dict, instance: dict, user) -> bool:
    step = _waiting_step(workflow_config, instance)
    if step is None:
        return False
    return can_act(
        step,
        user.roles_for(instance["wf_def_id"]),
        instance["started_by"] == user.user_id,
        self_approval_allowed(workflow_config, step),
    )


def view_reasons(db, workflow_config: dict, instance: dict, user) -> list[str]:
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
    if can_act_on_instance(workflow_config, instance, user):
        roles = _waiting_step(workflow_config, instance).get("role") or []
        held = [r for r in user.roles_for(wf_def_id) if r in roles]
        described = [f"{r} ({'system-wide' if r in user.roles else 'this workflow'})" for r in held]
        reasons.append("Can act on it now" + (f" as {', '.join(described)}" if described else ""))
    if db.execute_read_one(
        "SELECT 1 FROM audit_trail WHERE instance_id = ? AND user_id = ? LIMIT 1",
        (instance["instance_id"], user.user_id),
    ):
        reasons.append("Has acted on it before")
    return reasons


def can_view(db, workflow_config: dict, instance: dict, user) -> bool:
    return bool(view_reasons(db, workflow_config, instance, user))
