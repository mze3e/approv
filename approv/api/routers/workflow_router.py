"""Workflow case endpoints."""

from __future__ import annotations

import json

import yaml
from fastapi import APIRouter, Depends, HTTPException

from approv import definition, settings
from approv.access import ADMIN_ROLE, actionable_tasks, can_view
from approv.api.dependencies import get_current_user, get_db
from approv.api.schemas import ActionRequest, WorkflowCreateRequest, WorkflowInstanceResponse
from approv.db import Database
from approv.engine import Case, current_version, start_case
from approv.expr import ExprError
from approv.form_spec import FormSpecBuilder
from approv.models import UserContext
from approv.validation import ValidationService

router = APIRouter()


def _load_instance(db, instance_id: int) -> dict:
    """A case with the version of the definition it runs on."""
    instance = db.execute_read_one(
        """SELECT wi.*, wd.name AS wf_def_name, v.workflow_yaml, v.form_yaml, v.number AS version
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           LEFT JOIN workflow_versions v ON v.version_id = wi.version_id
           WHERE wi.instance_id = ?""",
        (instance_id,),
    )
    if not instance:
        raise HTTPException(status_code=404, detail="Workflow instance not found")
    return instance


def _load_audit_trail(db: Database, instance_id: int) -> list[dict]:
    return db.execute_read(
        """SELECT a.status, a.action, a.description, a.created_at AS "timestamp",
                  COALESCE(u.username, 'system') AS "user", a.role_name AS "role"
           FROM audit_trail a LEFT JOIN users u ON u.user_id = a.user_id
           WHERE a.instance_id = ? ORDER BY a.audit_id""",
        (instance_id,),
    )


def _load_viewable(db: Database, instance_id: int, user: UserContext) -> dict:
    instance = _load_instance(db, instance_id)
    if not can_view(db, instance, user):
        raise HTTPException(status_code=403, detail="You do not have access to this workflow")
    return instance


def _response(db: Database, instance_id: int) -> WorkflowInstanceResponse:
    instance = _load_instance(db, instance_id)
    return WorkflowInstanceResponse(
        instance_id=instance_id,
        wf_def_name=instance["wf_def_name"],
        current_status=instance["current_status"],
        status=instance["status"],
        outcome=instance["outcome"],
        version=instance["version"],
        form_data=json.loads(instance["form_data"]),
        audit_trail=_load_audit_trail(db, instance_id),
        assigned_role=instance["assigned_role"],
        created_at=instance["created_at"],
        completed_at=instance["completed_at"],
    )


@router.post("/", response_model=WorkflowInstanceResponse)
def start_workflow(
    req: WorkflowCreateRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    wf_def = db.execute_read_one(
        "SELECT * FROM workflow_definitions WHERE wf_def_id = ? AND is_active = 1",
        (req.wf_def_id,),
    )
    if not wf_def:
        raise HTTPException(status_code=404, detail="Workflow definition not found")
    roles = current_user.roles_for(req.wf_def_id)
    try:
        # Checked and started in one transaction, so both see the same version.
        with db.transaction() as tx:
            version = current_version(tx, req.wf_def_id)
            config = definition.load(version["workflow_yaml"], version["form_yaml"])
            allowed = config["start"].get("roles") or []
            if allowed and not set(allowed) & set(roles):
                raise HTTPException(status_code=403, detail="Your role cannot start this workflow")
            role = next((r for r in roles if r in allowed), roles[0] if roles else "")
            instance_id = start_case(tx, req.wf_def_id, current_user.user_id, role)
    except (definition.DefinitionError, ExprError, ValueError) as e:
        raise HTTPException(status_code=409, detail=str(e))
    return _response(db, instance_id)


@router.get("/{instance_id}", response_model=WorkflowInstanceResponse)
def get_workflow(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    _load_viewable(db, instance_id, current_user)
    return _response(db, instance_id)


@router.post("/{instance_id}/action", response_model=WorkflowInstanceResponse)
def submit_action(
    instance_id: int,
    req: ActionRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    instance = _load_instance(db, instance_id)
    if instance["completed_at"]:
        raise HTTPException(status_code=400, detail="Workflow is already completed")
    if instance["status"] == "failed":
        raise HTTPException(status_code=409, detail="This case needs an administrator")

    # Accept only fields that this user may edit. Clients also send read-only
    # fields back, so those are dropped rather than refused.
    form_config = yaml.safe_load(instance["form_yaml"])
    builder = FormSpecBuilder(form_config)
    roles = current_user.roles_for(instance["wf_def_id"])
    values = builder.editable_values(req.field_values, roles)
    rules_path = settings.validation_rules_path()

    # The task is looked up and completed in one transaction, so two people
    # cannot both complete it.
    try:
        with db.transaction() as tx:
            mine = actionable_tasks(tx.read, tx.get("workflow_instances", instance_id), current_user)
            if req.task_id is not None:
                mine = [t for t in mine if t["task_id"] == req.task_id]
            if not mine:
                raise HTTPException(status_code=403, detail="You have no task to act on in this case")
            task = mine[0]
            allowed = json.loads(task["roles_json"])
            role = next((r for r in roles if r in allowed), roles[0] if roles else "")
            case = Case(tx, instance_id, current_user.user_id, role)
            # Only what this step lets the person change is checked and kept.
            changes = definition.editable(case.config["steps"][task["step"]], values)
            if rules_path.exists():
                errors = ValidationService(config_path=rules_path).validate_form(
                    changes, builder.get_field_validation_rules()
                )
                if errors:
                    raise HTTPException(status_code=422, detail={"validation_errors": errors})
            case.complete_task(task, req.action, changes)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return _response(db, instance_id)


@router.post("/{instance_id}/cancel", response_model=WorkflowInstanceResponse)
def cancel_workflow(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Withdraw a case. Only the person who started it, or an administrator."""
    instance = _load_instance(db, instance_id)
    if instance["started_by"] != current_user.user_id and ADMIN_ROLE not in current_user.roles:
        raise HTTPException(status_code=403, detail="Only the person who started this case can cancel it")
    try:
        with db.transaction() as tx:
            Case(tx, instance_id, current_user.user_id).cancel()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _response(db, instance_id)


@router.get("/{instance_id}/audit")
def get_audit_trail(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    _load_viewable(db, instance_id, current_user)

    return _load_audit_trail(db, instance_id)
