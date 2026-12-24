"""API request/response Pydantic schemas."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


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
    ai: bool = False  # whether AI features are on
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
    claimed_by: int | None = None
    claimed_by_name: str | None = None
    can_claim: bool = False
    acting_for: str | None = None  # set when standing in for someone
    step: str | None = None
    due_at: str | None = None
    wf_def_name: str
    current_status: str
    assigned_role: str | None = None
    started_by: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None


class Person(BaseModel):
    user_id: int
    username: str


class ReassignRequest(BaseModel):
    user_id: int


class DelegationRequest(BaseModel):
    delegate_id: int
    starts_at: str  # date or date and time, UTC
    ends_at: str
    user_id: int | None = None  # an administrator may set it for someone else


class Delegation(BaseModel):
    delegation_id: int
    user_id: int
    username: str
    delegate_id: int
    delegate_name: str
    starts_at: str
    ends_at: str


class CommentRequest(BaseModel):
    text: str


class Attachment(BaseModel):
    attachment_id: int
    name: str
    size: int
    sha256: str
    uploaded_by: str
    created_at: str
    can_remove: bool = False


class AgentRun(BaseModel):
    step: str
    model: str
    at: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]
    confidence: float
    reason: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


class DraftRequest(BaseModel):
    prompt: str
    model: dict[str, Any] | None = None  # the designer's choices to change


class Draft(BaseModel):
    model: dict[str, Any]
    notes: str
    workflow_yaml: str
    form_yaml: str
    path: list[str] = []
    outcome: str | None = None


class AskRequest(BaseModel):
    question: str
    as_of: date | None = None


class Answer(BaseModel):
    sql: str
    explanation: str
    model: str


class CheckRequest(BaseModel):
    workflow_yaml: str
    form_yaml: str
    values: dict[str, Any] = {}


class CheckResult(BaseModel):
    ok: bool
    error: str | None = None
    diagram: str | None = None
    path: list[str] = []
    outcome: str | None = None


class LookupList(BaseModel):
    name: str
    items: list[str]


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
    agent: bool = False  # an account for software, such as the MCP server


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


# --- Reports ---


class ReportRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=20_000)
    as_of: date | None = None
    format: Literal["json", "csv", "parquet"] = "json"


class SavedReport(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    sql: str = Field(min_length=1, max_length=20_000)


class RetentionRequest(BaseModel):
    days: int | None = Field(default=None, ge=1, le=36_500)


class RetentionRule(BaseModel):
    wf_def_id: int
    name: str
    days: int | None = None
    expired: int = 0
