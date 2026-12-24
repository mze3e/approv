"""Workflow instance endpoints."""

from __future__ import annotations

import json
import threading
from collections import defaultdict

import yaml
from fastapi import APIRouter, Depends, HTTPException, status

from approv.api.dependencies import get_current_user, get_db
from approv.api.schemas import ActionRequest, WorkflowCreateRequest, WorkflowInstanceResponse
from approv import settings
from approv.access import can_act, can_view, step_config
from approv.db import Database, now
from approv.engine import WorkflowEngine
from approv.form_spec import FormSpecBuilder
from approv.models import UserContext
from approv.validation import ValidationService

router = APIRouter()


_case_locks: defaultdict[int, threading.Lock] = defaultdict(threading.Lock)


def _load_instance(db: Database, instance_id: int) -> dict:
    """Load workflow instance and its definition."""
    instance = db.execute_read_one(
        """SELECT wi.*, wd.name as wf_def_name, wd.workflow_yaml, wd.form_yaml, wd.seed_data_json
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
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
    if not can_view(db, yaml.safe_load(instance["workflow_yaml"]), instance, user):
        raise HTTPException(status_code=403, detail="You do not have access to this workflow")
    return instance


def _insert_audit(tx, instance_id: int, user_id: int, entries: list[dict]):
    for entry in entries:
        tx.insert("audit_trail", {
            "instance_id": instance_id,
            "status": entry["status"],
            "action": entry["action"],
            "description": entry.get("description", ""),
            "user_id": user_id,
            "role_name": entry.get("role", ""),
        })


@router.post("/", response_model=WorkflowInstanceResponse)
def start_workflow(
    req: WorkflowCreateRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    # Load workflow definition
    wf_def = db.execute_read_one(
        "SELECT * FROM workflow_definitions WHERE wf_def_id = ? AND is_active = 1",
        (req.wf_def_id,),
    )
    if not wf_def:
        raise HTTPException(status_code=404, detail="Workflow definition not found")

    workflow_config = yaml.safe_load(wf_def["workflow_yaml"])
    form_config = yaml.safe_load(wf_def["form_yaml"])
    seed_data = json.loads(wf_def["seed_data_json"]) if wf_def["seed_data_json"] else {}

    start = step_config(workflow_config, "start")
    roles = current_user.roles_for(req.wf_def_id)
    if start.get("role") and not can_act(start, roles, False):
        raise HTTPException(status_code=403, detail="Your role cannot start this workflow")

    engine = WorkflowEngine(workflow_config, form_config, seed_data, [], "start")
    role = engine.acting_role(start, roles)
    try:
        engine.initiate(current_user.username, role)
        engine.advance(current_user.username, role)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    assigned_role = engine.get_next_assigned_role()

    with db.transaction() as tx:
        instance_id = tx.insert("workflow_instances", {
            "wf_def_id": req.wf_def_id,
            "current_status": engine.current_status,
            "form_data": json.dumps(engine.form_data),
            "started_by": current_user.user_id,
            "assigned_role": assigned_role,
            "completed_at": now() if engine.current_status == "stop" else None,
        })
        _insert_audit(tx, instance_id, current_user.user_id, engine.audit_trail)

    return WorkflowInstanceResponse(
        instance_id=instance_id,
        wf_def_name=wf_def["name"],
        current_status=engine.current_status,
        form_data=engine.form_data,
        audit_trail=engine.audit_trail,
        assigned_role=assigned_role,
    )


@router.get("/{instance_id}", response_model=WorkflowInstanceResponse)
def get_workflow(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    instance = _load_viewable(db, instance_id, current_user)
    audit = _load_audit_trail(db, instance_id)

    return WorkflowInstanceResponse(
        instance_id=instance["instance_id"],
        wf_def_name=instance["wf_def_name"],
        current_status=instance["current_status"],
        form_data=json.loads(instance["form_data"]),
        audit_trail=audit,
        assigned_role=instance.get("assigned_role"),
        created_at=instance.get("created_at"),
        completed_at=instance.get("completed_at"),
    )


@router.post("/{instance_id}/action", response_model=WorkflowInstanceResponse)
def submit_action(
    instance_id: int,
    req: ActionRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    # Steps can send requests, mail and texts, so actions on one case take turns.
    # This covers one API process.
    with _case_locks[instance_id]:
        return _run_action(instance_id, req, current_user, db)


def _run_action(instance_id: int, req: ActionRequest, current_user: UserContext, db: Database):
    instance = _load_instance(db, instance_id)

    if instance.get("completed_at"):
        raise HTTPException(status_code=400, detail="Workflow is already completed")

    workflow_config = yaml.safe_load(instance["workflow_yaml"])
    form_config = yaml.safe_load(instance["form_yaml"])
    form_data = json.loads(instance["form_data"])
    audit = _load_audit_trail(db, instance_id)

    # Accept only fields that this user may edit. Clients also send read-only
    # fields back, so those are dropped rather than refused.
    builder = FormSpecBuilder(form_config)
    roles = current_user.roles_for(instance["wf_def_id"])
    values = builder.editable_values(req.field_values, roles)

    rules_path = settings.validation_rules_path()
    if rules_path.exists():
        validation_service = ValidationService(config_path=rules_path)
        errors = validation_service.validate_form(values, builder.get_field_validation_rules())
        if errors:
            raise HTTPException(status_code=422, detail={"validation_errors": errors})

    # Run engine
    existing_count = len(audit)
    engine = WorkflowEngine(
        workflow_config, form_config, form_data, audit, instance["current_status"]
    )

    try:
        state = engine.process_action(
            user_roles=roles,
            username=current_user.username,
            is_starter=instance["started_by"] == current_user.user_id,
            form_data=values,
            action=req.action,
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    # Determine assigned role for next step
    assigned_role = engine.get_next_assigned_role()

    # Persist state and audit together, only if nobody else changed the case
    with db.transaction() as tx:
        case = tx.get("workflow_instances", instance_id)
        definition = tx.get("workflow_definitions", instance["wf_def_id"])
        unchanged = (
            case["current_status"] == instance["current_status"]
            and case["form_data"] == instance["form_data"]
            and case["completed_at"] is None
            and definition["workflow_yaml"] == instance["workflow_yaml"]
            and definition["form_yaml"] == instance["form_yaml"]
        )
        if not unchanged:
            raise HTTPException(status_code=409, detail="This workflow changed while you were working. Reload it.")
        tx.update("workflow_instances", instance_id, {
            "current_status": state.current_status,
            "form_data": json.dumps(state.form_data),
            "assigned_role": assigned_role,
            "completed_at": now() if state.current_status == "stop" else None,
        })
        _insert_audit(tx, instance_id, current_user.user_id, engine.audit_trail[existing_count:])

    full_audit = _load_audit_trail(db, instance_id)

    return WorkflowInstanceResponse(
        instance_id=instance_id,
        wf_def_name=instance["wf_def_name"],
        current_status=state.current_status,
        form_data=state.form_data,
        audit_trail=full_audit,
        assigned_role=assigned_role,
    )


@router.get("/{instance_id}/audit")
def get_audit_trail(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    _load_viewable(db, instance_id, current_user)

    return _load_audit_trail(db, instance_id)
