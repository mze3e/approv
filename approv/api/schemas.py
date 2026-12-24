"""API request/response Pydantic schemas."""

from __future__ import annotations

from pydantic import BaseModel
from typing import Any, Optional


class WorkflowRole(BaseModel):
    role_id: int
    wf_def_id: int


class WorkflowRolesRequest(BaseModel):
    assignments: list[WorkflowRole]


class RoleMappingRequest(BaseModel):
    value: str
    role_id: int
    wf_def_id: int = 0  # 0: every workflow


class RoleMapping(RoleMappingRequest):
    mapping_id: int


class AccessExplanation(BaseModel):
    username: str
    can_view: bool
    can_act: bool
    reasons: list[str]


# --- Auth ---

class LoginRequest(BaseModel):
    username: str
    password: str


class SsoRequest(BaseModel):
    id_token: str


class UserInfo(BaseModel):
    user_id: int
    username: str
    email: str | None = None
    roles: list[str]
    permissions: list[str] = []
    auth_source: str = "local"
    workflow_roles: list[WorkflowRole] = []


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserInfo


# --- Workflows ---

class WorkflowCreateRequest(BaseModel):
    wf_def_id: int


class ActionRequest(BaseModel):
    action: str
    field_values: dict[str, Any]
    task_id: int | None = None  # needed only with more than one task on a case


class WorkflowInstanceResponse(BaseModel):
    instance_id: int
    wf_def_name: str | None = None
    current_status: str
    status: str | None = None  # running, completed, cancelled or failed
    outcome: str | None = None
    version: int | None = None
    form_data: dict[str, Any]
    audit_trail: list[dict[str, Any]]
    assigned_role: str | None = None
    created_at: str | None = None
    completed_at: str | None = None


# --- Tasks ---

class TaskItem(BaseModel):
    instance_id: int
    task_id: int | None = None
    step: str | None = None
    due_at: str | None = None
    wf_def_name: str
    current_status: str
    assigned_role: str | None = None
    started_by: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None


# --- Admin ---


class JobItem(BaseModel):
    job_id: int
    instance_id: int
    wf_def_name: str
    step: str
    kind: str
    status: str
    attempts: int
    run_at: str | None = None
    last_error: str | None = None


class TemplateItem(BaseModel):
    key: str
    name: str
    description: str = ""
    installed: bool

class WorkflowDefinitionResponse(BaseModel):
    wf_def_id: int
    name: str
    description: str | None = None
    is_active: bool = True


class WorkflowDefinitionDetail(BaseModel):
    wf_def_id: int
    name: str
    description: str | None = None
    workflow_yaml: str
    form_yaml: str
    seed_data_json: str | None = None
    is_active: bool = True


class WorkflowDefinitionCreateRequest(BaseModel):
    name: str
    description: str | None = None
    workflow_yaml: str
    form_yaml: str
    seed_data_json: str | None = None


class WorkflowDefinitionUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    workflow_yaml: str | None = None
    form_yaml: str | None = None
    seed_data_json: str | None = None
    is_active: bool | None = None


class UserCreateRequest(BaseModel):
    username: str
    email: str | None = None
    phone: str | None = None
    password: str
    role_ids: list[int] = []


class UserUpdateRequest(BaseModel):
    email: str | None = None
    phone: str | None = None
    is_active: bool | None = None
    role_ids: list[int] | None = None
    password: str | None = None


class RoleCreateRequest(BaseModel):
    role_name: str
    description: str | None = None
    permission_ids: list[int] = []


class RoleResponse(BaseModel):
    role_id: int
    role_name: str
    description: str | None = None
    permissions: list[str] = []
