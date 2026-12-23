"""
Workflow engine - decoupled from any UI framework.

Manages workflow state machine execution, audit trail, and permission checking.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from approv.access import can_act, step_config as get_step

from approv.models import AuditEntry, WorkflowState
from approv.steps import STEP_REGISTRY, evaluate_condition

logger = logging.getLogger(__name__)


class WorkflowEngine:
    def __init__(
        self,
        workflow_config: dict,
        form_config: dict,
        form_data: dict,
        audit_trail: list[dict],
        current_status: str = "start",
    ):
        self.config = workflow_config
        self.form_config = form_config
        self.form_data = form_data
        self.audit_trail = audit_trail
        self.current_status = current_status

    def audit(self, action: str, user: str, role: str = "", description: str = ""):
        entry = {
            "status": self.current_status,
            "action": action,
            "description": description,
            "timestamp": datetime.now().isoformat(),
            "user": user,
            "role": role,
        }
        self.audit_trail.append(entry)

    def initiate(self, user: str, role: str = "") -> WorkflowState:
        self.current_status = "start"
        self.audit("Workflow Initiated", user, role)
        return self._build_state(0)

    def cancel(self, user: str, role: str = "") -> WorkflowState:
        self.current_status = "stop"
        self.audit("Workflow Cancelled", user, role)
        return self._build_state(0)

    def process_action(
        self,
        user_roles: list[str],
        username: str,
        is_starter: bool,
        form_data: dict,
        action: str,
    ) -> WorkflowState:
        """
        Process a user action on the current step.
        Merges submitted form_data, logs comments, then advances the state machine.
        Raises PermissionError or ValueError without changing anything.
        """
        step = get_step(self.config, self.current_status)
        if not step.get("require_user_action", False):
            raise ValueError(f"Step '{self.current_status}' is not waiting for a user")
        if not can_act(step, user_roles, is_starter):
            raise PermissionError(f"You do not have permission for step '{self.current_status}'")

        actions = self.form_config.get("form", {}).get("actions", {})
        if action not in actions:
            raise ValueError(f"Unknown action: {action}")
        reject_target = step.get("on_reject")
        submitted = {**self.form_data, **form_data, "action": action}
        if action == "reject" and not reject_target and not self._matches_action(step, submitted):
            raise ValueError(f"Step '{self.current_status}' has no reject path")

        role = self.acting_role(step, user_roles)
        self.form_data.update(form_data)
        self.form_data["action"] = action

        comments = self.form_data.get("comments", "")
        if comments:
            self.audit("Commented", username, role, comments)
            self.form_data["comments"] = ""

        if action == "save":
            self.audit("Saved", username, role)
        elif action == "reject" and reject_target:
            self.audit("Rejected", username, role)
            self.current_status = reject_target
            self.form_data["status"] = self.current_status
            self.advance(username, role)
        else:
            self._run_step(step, username, role)
            self.advance(username, role)

        return self._build_state(0)

    def advance(self, username: str, role: str = ""):
        """Run steps until one waits for a user or the workflow stops."""
        # A definition cannot need more automatic steps than it has steps.
        for _ in range(len(self.config["workflow"]) + 1):
            if self.current_status == "stop":
                return
            step = get_step(self.config, self.current_status)
            if step.get("require_user_action", False):
                return
            self._run_step(step, username, role)
        raise ValueError("Workflow definition loops without waiting for a user")

    def _run_step(self, step: dict, username: str, role: str):
        step_cls = STEP_REGISTRY.get(step.get("class"))
        if not step_cls:
            raise ValueError(f"Unknown step: '{self.current_status}' ({step.get('class')})")
        next_status, decision = step_cls(step).process(self.form_data)
        self.current_status = next_status or "stop"
        self.audit(decision, username, role)
        self.form_data["status"] = self.current_status

    @staticmethod
    def acting_role(step: dict, user_roles: list[str]) -> str:
        """The role that let the user act, for the audit trail."""
        allowed = step.get("role") or []
        matched = [r for r in user_roles if r in allowed]
        return (matched or user_roles or [""])[0]

    @staticmethod
    def _matches_action(step: dict, data: dict) -> bool:
        """Whether the branch that would run for ``data`` depends on the action."""

        def holds(c: dict) -> bool:
            return evaluate_condition(c["operator"], data.get(c["attribute"]), c["value"])

        if step.get("class") in ("MultiChoice", "MutexChoice"):
            combine = all if step["class"] == "MultiChoice" else any
            for group in step.get("condition_groups", {}).values():
                conditions = group.get("conditions", [])
                if combine(holds(c) for c in conditions):
                    return any(c["attribute"] == "action" and holds(c) for c in conditions)
        elif step.get("class") == "ExclusiveChoice":
            for name, c in step.get("conditions", {}).items():
                if name != "default" and holds(c):
                    return c["attribute"] == "action"
        return False

    def get_next_assigned_role(self) -> str | None:
        """Determine which role needs to act on the current step."""
        if self.current_status == "stop":
            return None
        step_config = self.config["workflow"].get(self.current_status, {})
        roles = step_config.get("role", [])
        if roles:
            return roles[0]  # Primary assigned role
        # Check user field for backward compat
        users = step_config.get("user", [])
        if users:
            return users[0] if users[0] else None
        return None

    def _build_state(self, instance_id: int) -> WorkflowState:
        return WorkflowState(
            instance_id=instance_id,
            current_status=self.current_status,
            form_data=self.form_data,
            audit_trail=[
                AuditEntry(
                    status=e["status"],
                    action=e["action"],
                    description=e.get("description", ""),
                    timestamp=datetime.fromisoformat(e["timestamp"]),
                    user=e["user"],
                    role=e.get("role", ""),
                )
                for e in self.audit_trail
            ],
        )
