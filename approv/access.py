"""Who may view or act on a workflow instance."""

from __future__ import annotations

ADMIN_ROLE = "ADMIN"
AUDIT_PERMISSION = "access_audit_logs"


def step_config(workflow_config: dict, status: str) -> dict:
    return workflow_config.get("workflow", {}).get(status) or {}


def can_act(step: dict, user_roles: list[str], is_starter: bool) -> bool:
    """A step with roles accepts any of them; without roles, only the starter."""
    roles = step.get("role")
    if roles is None:
        roles = []
    if not isinstance(roles, list):
        return False  # malformed: nobody may act until the definition is fixed
    if roles:
        return any(role in roles for role in user_roles)
    return is_starter


def can_act_on_instance(workflow_config: dict, instance: dict, user) -> bool:
    if instance.get("completed_at"):
        return False
    step = step_config(workflow_config, instance["current_status"])
    if not step.get("require_user_action", False):
        return False
    return can_act(step, user.roles, instance["started_by"] == user.user_id)


def can_view(db, workflow_config: dict, instance: dict, user) -> bool:
    if ADMIN_ROLE in user.roles or AUDIT_PERMISSION in user.permissions:
        return True
    if instance["started_by"] == user.user_id:
        return True
    if can_act_on_instance(workflow_config, instance, user):
        return True
    return db.execute_read_one(
        "SELECT 1 FROM audit_trail WHERE instance_id = ? AND user_id = ? LIMIT 1",
        (instance["instance_id"], user.user_id),
    ) is not None
