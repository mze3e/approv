"""Workflow instance endpoints."""

from __future__ import annotations

import json
import os
import threading
from collections import defaultdict

import yaml
from fastapi import APIRouter, Depends, HTTPException, status

from api.dependencies import get_current_user, get_db
from api.schemas import ActionRequest, WorkflowCreateRequest, WorkflowInstanceResponse
from approv.access import can_act, can_view, step_config
from approv.db import DatabaseManager
from approv.engine import WorkflowEngine
from approv.form_spec import FormSpecBuilder
from approv.models import UserContext
from approv.validation import ValidationService

router = APIRouter()


_case_locks: defaultdict[int, threading.Lock] = defaultdict(threading.Lock)


def _load_instance(db: DatabaseManager, instance_id: int) -> dict:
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


def _load_audit_trail(db: DatabaseManager, instance_id: int) -> list[dict]:
    return db.execute_read(
        """SELECT status, action, description, created_at as timestamp,
                  COALESCE((SELECT username FROM users WHERE user_id = at.user_id), 'system') as user,
                  role_name as role
           FROM audit_trail at WHERE instance_id = ? ORDER BY audit_id""",
        (instance_id,),
    )


def _load_viewable(db: DatabaseManager, instance_id: int, user: UserContext) -> dict:
    instance = _load_instance(db, instance_id)
    if not can_view(db, yaml.safe_load(instance["workflow_yaml"]), instance, user):
        raise HTTPException(status_code=403, detail="You do not have access to this workflow")
    return instance


def _insert_audit(conn, instance_id: int, user_id: int, entries: list[dict]):
    for entry in entries:
        conn.execute(
            "INSERT INTO audit_trail (instance_id, status, action, description, user_id, role_name) VALUES (?, ?, ?, ?, ?, ?)",
            (instance_id, entry["status"], entry["action"], entry.get("description", ""), user_id, entry.get("role", "")),
        )


@router.post("/", response_model=WorkflowInstanceResponse)
def start_workflow(
    req: WorkflowCreateRequest,
    current_user: UserContext = Depends(get_current_user),
    db: DatabaseManager = Depends(get_db),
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
    if start.get("role") and not can_act(start, current_user.roles, False):
        raise HTTPException(status_code=403, detail="Your role cannot start this workflow")

    engine = WorkflowEngine(workflow_config, form_config, seed_data, [], "start")
    role = engine.acting_role(start, current_user.roles)
    try:
        engine.initiate(current_user.username, role)
        engine.advance(current_user.username, role)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    assigned_role = engine.get_next_assigned_role()

    with db.transaction() as conn:
        instance_id = conn.execute(
            """INSERT INTO workflow_instances
                   (wf_def_id, current_status, form_data, started_by, assigned_role, completed_at)
               VALUES (?, ?, ?, ?, ?, CASE WHEN ? = 'stop' THEN datetime('now') END)""",
            (req.wf_def_id, engine.current_status, json.dumps(engine.form_data),
             current_user.user_id, assigned_role, engine.current_status),
        ).lastrowid
        _insert_audit(conn, instance_id, current_user.user_id, engine.audit_trail)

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
    db: DatabaseManager = Depends(get_db),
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
    db: DatabaseManager = Depends(get_db),
):
    # Steps can send requests, mail and texts, so actions on one case take turns.
    # This covers one API process.
    with _case_locks[instance_id]:
        return _run_action(instance_id, req, current_user, db)


def _run_action(instance_id: int, req: ActionRequest, current_user: UserContext, db: DatabaseManager):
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
    values = builder.editable_values(req.field_values, current_user.roles)

    config_dir = os.environ.get("APPROV_CONFIG_DIR", "config")
    validation_config_path = os.path.join(config_dir, "type_validation.yaml")
    if os.path.exists(validation_config_path):
        validation_service = ValidationService(config_path=validation_config_path)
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
            user_roles=current_user.roles,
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
    with db.transaction() as conn:
        updated = conn.execute(
            """UPDATE workflow_instances
               SET current_status = ?, form_data = ?, assigned_role = ?, updated_at = datetime('now'),
                   completed_at = CASE WHEN ? = 'stop' THEN datetime('now') END
               WHERE instance_id = ? AND current_status = ? AND form_data = ? AND completed_at IS NULL
                 AND EXISTS (SELECT 1 FROM workflow_definitions d
                             WHERE d.wf_def_id = workflow_instances.wf_def_id
                               AND d.workflow_yaml = ? AND d.form_yaml = ?)""",
            (state.current_status, json.dumps(state.form_data), assigned_role, state.current_status,
             instance_id, instance["current_status"], instance["form_data"],
             instance["workflow_yaml"], instance["form_yaml"]),
        )
        if updated.rowcount != 1:
            raise HTTPException(status_code=409, detail="This workflow changed while you were working. Reload it.")
        _insert_audit(conn, instance_id, current_user.user_id, engine.audit_trail[existing_count:])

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
    db: DatabaseManager = Depends(get_db),
):
    _load_viewable(db, instance_id, current_user)

    return _load_audit_trail(db, instance_id)
