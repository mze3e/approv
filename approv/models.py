from __future__ import annotations

from pydantic import BaseModel
from typing import Any, Optional
from datetime import datetime


class AuditEntry(BaseModel):
    status: str
    action: str
    description: str = ""
    timestamp: datetime
    user: str
    role: str = ""


class WorkflowState(BaseModel):
    instance_id: int
    current_status: str
    form_data: dict[str, Any]
    audit_trail: list[AuditEntry]


class FormFieldSpec(BaseModel):
    name: str
    title: str
    type: str
    value: Any = None
    disabled: bool = False
    options: list[Any] | None = None
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    default: Any = None
    validation: dict[str, str] | None = None  # {regex, description}
    required: bool = False
    show_if: str | None = None
    columns: dict[str, Any] | None = None  # for a table of rows
    section: str | None = None


class FormSpec(BaseModel):
    task_id: Optional[int] = None
    step_title: Optional[str] = None
    due_at: Optional[str] = None
    can_cancel: bool = False
    acting_for: Optional[str] = None
    instance_id: int
    status: str
    fields: list[FormFieldSpec]
    actions: list[dict[str, str]]  # [{key: "submit", title: "Submit"}, ...]
    data: dict[str, Any] = {}  # values show_if conditions may refer to


class FormSubmission(BaseModel):
    instance_id: int
    action: str
    field_values: dict[str, Any]


class UserContext(BaseModel):
    user_id: int
    username: str
    roles: list[str]  # held for every workflow
    permissions: list[str] = []
    is_agent: bool = False  # an account used by software, not a person
    workflow_roles: dict[int, list[str]] = {}  # held for one workflow only
    workflow_permissions: dict[int, list[str]] = {}
    delegations: list["UserContext"] = []  # people this user is standing in for

    def roles_for(self, wf_def_id: int) -> list[str]:
        extra = [r for r in self.workflow_roles.get(wf_def_id, []) if r not in self.roles]
        return self.roles + extra

    def permissions_for(self, wf_def_id: int) -> list[str]:
        return self.permissions + self.workflow_permissions.get(wf_def_id, [])
