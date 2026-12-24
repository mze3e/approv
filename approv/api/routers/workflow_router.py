"""Workflow case endpoints."""

from __future__ import annotations

import json
import os
from urllib.parse import quote

import yaml
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response

from approv import definition, designer, files, forms, settings
from approv.access import ADMIN_ROLE, actionable_tasks, agent_may_act, can_view
from approv.api.dependencies import get_current_user, get_db
from approv.api.schemas import (
    ActionRequest, AgentRun, Attachment, CommentRequest, WorkflowCreateRequest, WorkflowInstanceResponse,
)
from approv.db import Database, now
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


@router.get("/{instance_id}/diagram")
def get_diagram(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """The workflow this case runs on, drawn, with the steps it is at."""
    instance = _load_viewable(db, instance_id, current_user)
    config = definition.load(instance["workflow_yaml"], instance["form_yaml"])
    return {"diagram": designer.diagram(config, instance["current_status"].split(", "))}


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
            principal = task["acting_for"]
            if principal is not current_user:
                roles = principal.roles_for(instance["wf_def_id"])
                role = next((r for r in roles if r in allowed), "")
                values = builder.editable_values(req.field_values, roles)
            case = Case(tx, instance_id, current_user.user_id, role)
            if principal is not current_user:
                case.on_behalf = (principal.user_id, principal.username)
            # Only what this step lets the person change is checked and kept.
            step = case.config["steps"][task["step"]]
            if not agent_may_act(step, instance["started_by"], current_user):
                raise HTTPException(status_code=403, detail="A person has to act on this step")
            changes = forms.clean(
                form_config, step, definition.editable(step, values), case.data, req.action,
                forms.editable_names(builder, step, principal.roles_for(instance["wf_def_id"])),
                forms.options(tx.read, form_config, instance["wf_def_id"]),
            )
            if rules_path.exists():
                errors = ValidationService(config_path=rules_path).validate_form(
                    changes, builder.get_field_validation_rules()
                )
                if errors:
                    raise forms.FormError(errors)
            case.complete_task(task, req.action, changes)
    except forms.FormError as e:
        raise HTTPException(status_code=422, detail={"validation_errors": e.errors})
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


@router.get("/{instance_id}/agent-runs", response_model=list[AgentRun])
def agent_runs(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """What agents were given and answered on this case, and what that cost."""
    _load_viewable(db, instance_id, current_user)
    rows = db.execute_read(
        "SELECT * FROM agent_runs WHERE instance_id = ? ORDER BY run_id", (instance_id,)
    )
    return [AgentRun(
        step=r["step"], model=r["model"], at=r["created_at"], reason=r["reason"] or "",
        inputs=json.loads(r["inputs_json"] or "{}"), outputs=json.loads(r["outputs_json"] or "{}"),
        confidence=r["confidence_pct"] / 100, input_tokens=r["input_tokens"],
        output_tokens=r["output_tokens"],
        cost_usd=None if r["cost_microusd"] is None else r["cost_microusd"] / 1_000_000,
    ) for r in rows]


@router.get("/{instance_id}/audit")
def get_audit_trail(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    _load_viewable(db, instance_id, current_user)

    return _load_audit_trail(db, instance_id)


# --- Comments and attachments ---

MAX_COMMENT = 4000
MAX_FILES = 50


def _note(tx, instance: dict, user: UserContext, action: str, description: str):
    tx.insert("audit_trail", {
        "instance_id": instance["instance_id"], "status": instance["current_status"], "action": action,
        "description": description, "user_id": user.user_id, "role_name": "",
    })


@router.post("/{instance_id}/comments")
def add_comment(
    instance_id: int,
    req: CommentRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    instance = _load_viewable(db, instance_id, current_user)
    text = req.text.strip()
    if not text or len(text) > MAX_COMMENT:
        raise HTTPException(status_code=422, detail=f"Write between 1 and {MAX_COMMENT} characters")
    with db.transaction() as tx:
        _note(tx, instance, current_user, "Commented", text)
    return {"message": "Added"}


def _check_agent_may_change(db: Database, instance: dict, user: UserContext) -> None:
    """Files are evidence: an agent changes them only where it may act."""
    if not user.is_agent:
        return
    tasks = actionable_tasks(db.execute_read, instance, user)
    if tasks:
        with db.transaction() as tx:
            steps = Case(tx, instance["instance_id"]).config["steps"]
        if any(agent_may_act(steps[t["step"]], instance["started_by"], user) for t in tasks):
            return
    raise HTTPException(status_code=403, detail="A person has to act on this step")


def _max_bytes() -> int:
    return int(float(os.environ.get("APPROV_MAX_UPLOAD_MB", "10")) * 1024 * 1024)


@router.get("/{instance_id}/attachments", response_model=list[Attachment])
def list_attachments(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    instance = _load_viewable(db, instance_id, current_user)
    rows = db.execute_read(
        """SELECT a.attachment_id, a.name, a.size, a.sha256, a.uploaded_by AS uploader_id,
                  u.username AS uploaded_by, a.created_at
           FROM attachments a JOIN users u ON u.user_id = a.uploaded_by
           WHERE a.instance_id = ? AND a.removed_at IS NULL ORDER BY a.attachment_id""",
        (instance_id,),
    )
    admin = ADMIN_ROLE in current_user.roles
    return [
        Attachment(**row, can_remove=not instance["completed_at"]
                   and (admin or row["uploader_id"] == current_user.user_id))
        for row in rows
    ]


def _check_room(read_one, instance_id: int):
    held = read_one(
        "SELECT COUNT(*) AS n FROM attachments WHERE instance_id = ? AND removed_at IS NULL", (instance_id,)
    )["n"]
    if held >= MAX_FILES:
        raise HTTPException(status_code=409, detail=f"A case can hold at most {MAX_FILES} files")


@router.post("/{instance_id}/attachments")
def add_attachment(
    instance_id: int,
    file: UploadFile | None = File(None),
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    instance = _load_viewable(db, instance_id, current_user)
    if instance["completed_at"]:
        raise HTTPException(status_code=409, detail="Workflow is already completed")
    _check_agent_may_change(db, instance, current_user)
    if file is None:
        raise HTTPException(status_code=422, detail="Choose a file")
    limit = _max_bytes()
    content = file.file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(status_code=413, detail=f"Files can be at most {limit // (1024 * 1024)} MB")
    # Only the last part of the name, without anything unprintable.
    name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable()).strip()[:200] or "file"
    if not content:
        raise HTTPException(status_code=422, detail="The file is empty")
    # Refused before anything is stored; checked again below, where it is certain.
    _check_room(db.execute_read_one, instance_id)
    with db.files_lock:  # retention must not remove the file before its row is saved
        try:
            digest = files.save(db.path, content, db.store.remote)
        except Exception:
            raise HTTPException(status_code=503, detail="The file could not be stored; try again")
        with db.transaction() as tx:
            _check_room(tx.read_one, instance_id)
            attachment_id = tx.insert("attachments", {
                "instance_id": instance_id, "name": name, "size": len(content), "sha256": digest,
                "uploaded_by": current_user.user_id,
            })
            # The checksum goes into the audit trail, so a swapped file can be told.
            _note(tx, instance, current_user, "Attached a file", f"{name} (sha256 {digest})")
    return {"attachment_id": attachment_id}


def _attachment(db: Database, instance_id: int, attachment_id: int) -> dict:
    row = db.execute_read_one(
        "SELECT * FROM attachments WHERE attachment_id = ? AND instance_id = ? AND removed_at IS NULL",
        (attachment_id, instance_id),
    )
    if not row:
        raise HTTPException(status_code=404, detail="No such file")
    return row


@router.get("/{instance_id}/attachments/{attachment_id}")
def download_attachment(
    instance_id: int,
    attachment_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    _load_viewable(db, instance_id, current_user)
    row = _attachment(db, instance_id, attachment_id)
    try:
        content = files.load(db.path, row["sha256"], db.store.remote)
    except OSError as e:
        raise HTTPException(status_code=500, detail=str(e))
    # Never shown by the browser as a page.
    return Response(content=content, media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(row['name'], safe='')}",
        "X-Content-Type-Options": "nosniff",
    })


@router.delete("/{instance_id}/attachments/{attachment_id}")
def remove_attachment(
    instance_id: int,
    attachment_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Take a file off a running case. The audit trail keeps its name and checksum."""
    instance = _load_viewable(db, instance_id, current_user)
    _check_agent_may_change(db, instance, current_user)
    row = _attachment(db, instance_id, attachment_id)
    if instance["completed_at"]:
        raise HTTPException(status_code=409, detail="Workflow is already completed")
    if row["uploaded_by"] != current_user.user_id and ADMIN_ROLE not in current_user.roles:
        raise HTTPException(status_code=403, detail="Only the uploader or an administrator can remove it")
    with db.transaction() as tx:
        tx.update("attachments", attachment_id, {"removed_at": now()})
        _note(tx, instance, current_user, "Removed a file", row["name"])
    return {"message": "Removed"}
