"""Admin endpoints: workflow definitions, user/role CRUD, DB backup/export/import."""

from __future__ import annotations

import os

import yaml

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import Response

from api.dependencies import get_current_user, get_db, require_admin
from api.schemas import (
    RoleCreateRequest,
    RoleResponse,
    S3RestoreRequest,
    UserCreateRequest,
    UserInfo,
    UserUpdateRequest,
    WorkflowDefinitionCreateRequest,
    WorkflowDefinitionDetail,
    WorkflowDefinitionResponse,
    WorkflowDefinitionUpdateRequest,
)
from approv.access import ADMIN_ROLE
from approv.db import DatabaseManager
from approv.passwords import hash_password, password_problem
from approv.models import UserContext

router = APIRouter()


def _check_password(password: str):
    problem = password_problem(password)
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def _check_definition(workflow_yaml: str | None, form_yaml: str | None) -> dict | None:
    """Reject definitions that cannot run. Returns the parsed workflow steps."""
    steps = None
    try:
        if form_yaml is not None:
            form = yaml.safe_load(form_yaml)
            if not isinstance(form, dict) or not isinstance(form.get("form"), dict):
                raise ValueError("Form YAML needs a 'form' section")
        if workflow_yaml is not None:
            config = yaml.safe_load(workflow_yaml)
            steps = config.get("workflow") if isinstance(config, dict) else None
            if not isinstance(steps, dict) or "start" not in steps:
                raise ValueError("Workflow YAML needs a 'workflow' section with a 'start' step")
            for name, step in steps.items():
                if not isinstance(step, dict) or "class" not in step:
                    raise ValueError(f"Step '{name}' needs a class")
                roles = step.get("role")
                if roles is None:
                    roles = []
                if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
                    raise ValueError(f"Step '{name}' needs 'role' to be a list of role names")
                target = step.get("on_reject")
                if target is not None and not isinstance(target, str):
                    raise ValueError(f"Step '{name}' needs 'on_reject' to be a step name")
                if target and target != "stop" and target not in steps:
                    raise ValueError(f"Step '{name}' rejects to unknown step '{target}'")
    except (yaml.YAMLError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    return steps


def _check_roles(conn, role_ids: list[int]):
    known = {r[0] for r in conn.execute("SELECT role_id FROM roles")}
    unknown = sorted(set(role_ids) - known)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown role ids: {unknown}")


def _set_roles(conn, user_id: int, role_ids: list[int]):
    conn.execute("DELETE FROM user_roles WHERE user_id = ?", (user_id,))
    for role_id in set(role_ids):
        conn.execute("INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)", (user_id, role_id))


def _admin_count(conn, excluding_user: int) -> int:
    return conn.execute(
        """SELECT COUNT(*) AS n FROM users u
           JOIN user_roles ur ON ur.user_id = u.user_id
           JOIN roles r ON r.role_id = ur.role_id
           WHERE r.role_name = ? AND u.is_active = 1 AND u.user_id != ?""",
        (ADMIN_ROLE, excluding_user),
    ).fetchone()["n"]


# --- Workflow Definitions ---


@router.get("/workflow-definitions", response_model=list[WorkflowDefinitionResponse])
def list_workflow_definitions(
    current_user: UserContext = Depends(get_current_user),
    db: DatabaseManager = Depends(get_db),
):
    rows = db.execute_read("SELECT wf_def_id, name, description, is_active FROM workflow_definitions ORDER BY wf_def_id")
    return [WorkflowDefinitionResponse(**row) for row in rows]


@router.get("/workflow-definitions/{wf_def_id}", response_model=WorkflowDefinitionDetail)
def get_workflow_definition(
    wf_def_id: int,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    row = db.execute_read_one("SELECT * FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Workflow definition not found")
    return WorkflowDefinitionDetail(**row)


@router.post("/workflow-definitions", response_model=WorkflowDefinitionResponse)
def create_workflow_definition(
    req: WorkflowDefinitionCreateRequest,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    _check_definition(req.workflow_yaml, req.form_yaml)
    wf_def_id = db.execute_write(
        "INSERT INTO workflow_definitions (name, description, workflow_yaml, form_yaml, seed_data_json) VALUES (?, ?, ?, ?, ?)",
        (req.name, req.description, req.workflow_yaml, req.form_yaml, req.seed_data_json),
    )
    return WorkflowDefinitionResponse(wf_def_id=wf_def_id, name=req.name, description=req.description)


@router.put("/workflow-definitions/{wf_def_id}", response_model=WorkflowDefinitionResponse)
def update_workflow_definition(
    wf_def_id: int,
    req: WorkflowDefinitionUpdateRequest,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    existing = db.execute_read_one("SELECT * FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    if not existing:
        raise HTTPException(status_code=404, detail="Workflow definition not found")

    steps = _check_definition(req.workflow_yaml, req.form_yaml)

    updates = []
    params = []
    for field in ["name", "description", "workflow_yaml", "form_yaml", "seed_data_json"]:
        val = getattr(req, field, None)
        if val is not None:
            updates.append(f"{field} = ?")
            params.append(val)
    if req.is_active is not None:
        updates.append("is_active = ?")
        params.append(1 if req.is_active else 0)

    if updates:
        updates.append("updated_at = datetime('now')")
        params.append(wf_def_id)
        # The check and the change share a transaction, so no case can move in between.
        with db.transaction() as conn:
            if steps is not None:
                # Open cases must still find the step they are waiting on.
                waiting = conn.execute(
                    "SELECT DISTINCT current_status FROM workflow_instances "
                    "WHERE wf_def_id = ? AND completed_at IS NULL",
                    (wf_def_id,),
                )
                missing = sorted({r["current_status"] for r in waiting} - set(steps) - {"stop"})
                if missing:
                    raise HTTPException(status_code=409, detail=f"Open workflows are waiting on removed steps: {missing}")
            conn.execute(f"UPDATE workflow_definitions SET {', '.join(updates)} WHERE wf_def_id = ?", tuple(params))

    updated = db.execute_read_one("SELECT wf_def_id, name, description, is_active FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    return WorkflowDefinitionResponse(**updated)


# --- Users ---


@router.get("/users", response_model=list[UserInfo])
def list_users(
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    users = db.execute_read("SELECT user_id, username, email FROM users WHERE is_active = 1 ORDER BY user_id")
    result = []
    for u in users:
        roles = db.execute_read(
            "SELECT r.role_name FROM roles r JOIN user_roles ur ON r.role_id = ur.role_id WHERE ur.user_id = ?",
            (u["user_id"],),
        )
        result.append(UserInfo(
            user_id=u["user_id"],
            username=u["username"],
            email=u.get("email"),
            roles=[r["role_name"] for r in roles],
        ))
    return result


@router.post("/users", response_model=UserInfo)
def create_user(
    req: UserCreateRequest,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    _check_password(req.password)
    password_hash = hash_password(req.password)
    with db.transaction() as conn:
        _check_roles(conn, req.role_ids)
        user_id = conn.execute(
            "INSERT INTO users (username, email, phone, password_hash) VALUES (?, ?, ?, ?)",
            (req.username, req.email, req.phone, password_hash),
        ).lastrowid
        _set_roles(conn, user_id, req.role_ids)

    roles = db.execute_read(
        "SELECT r.role_name FROM roles r JOIN user_roles ur ON r.role_id = ur.role_id WHERE ur.user_id = ?",
        (user_id,),
    )
    return UserInfo(user_id=user_id, username=req.username, email=req.email, roles=[r["role_name"] for r in roles])


@router.put("/users/{user_id}", response_model=UserInfo)
def update_user(
    user_id: int,
    req: UserUpdateRequest,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    existing = db.execute_read_one("SELECT * FROM users WHERE user_id = ?", (user_id,))
    if not existing:
        raise HTTPException(status_code=404, detail="User not found")

    if req.password is not None:
        _check_password(req.password)
    updates = []
    params = []
    if req.email is not None:
        updates.append("email = ?")
        params.append(req.email)
    if req.phone is not None:
        updates.append("phone = ?")
        params.append(req.phone)
    if req.is_active is not None:
        updates.append("is_active = ?")
        params.append(1 if req.is_active else 0)
    if req.password is not None:
        updates.append("password_hash = ?")
        params.append(hash_password(req.password))

    # One transaction, so a refused or failed change leaves the account as it was.
    with db.transaction() as conn:
        drops_admin = req.is_active is False
        if req.role_ids is not None:
            _check_roles(conn, req.role_ids)
            admin = conn.execute("SELECT role_id FROM roles WHERE role_name = ?", (ADMIN_ROLE,)).fetchone()
            drops_admin = drops_admin or admin["role_id"] not in req.role_ids
        if drops_admin and _admin_count(conn, excluding_user=user_id) == 0:
            raise HTTPException(status_code=409, detail="This is the last active administrator")

        if updates:
            updates.append("updated_at = datetime('now')")
            params.append(user_id)
            conn.execute(f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?", tuple(params))
        if req.role_ids is not None:
            _set_roles(conn, user_id, req.role_ids)

    user = db.execute_read_one("SELECT user_id, username, email FROM users WHERE user_id = ?", (user_id,))
    roles = db.execute_read(
        "SELECT r.role_name FROM roles r JOIN user_roles ur ON r.role_id = ur.role_id WHERE ur.user_id = ?",
        (user_id,),
    )
    return UserInfo(user_id=user["user_id"], username=user["username"], email=user.get("email"), roles=[r["role_name"] for r in roles])


# --- Roles ---


@router.get("/roles", response_model=list[RoleResponse])
def list_roles(
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    roles = db.execute_read("SELECT role_id, role_name, description FROM roles WHERE is_active = 1 ORDER BY role_id")
    result = []
    for r in roles:
        perms = db.execute_read(
            "SELECT p.permission_name FROM permissions p JOIN role_permissions rp ON p.permission_id = rp.permission_id WHERE rp.role_id = ?",
            (r["role_id"],),
        )
        result.append(RoleResponse(
            role_id=r["role_id"],
            role_name=r["role_name"],
            description=r.get("description"),
            permissions=[p["permission_name"] for p in perms],
        ))
    return result


@router.post("/roles", response_model=RoleResponse)
def create_role(
    req: RoleCreateRequest,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    role_id = db.execute_write(
        "INSERT INTO roles (role_name, description) VALUES (?, ?)",
        (req.role_name, req.description),
    )
    for perm_id in req.permission_ids:
        db.execute_write("INSERT OR IGNORE INTO role_permissions (role_id, permission_id) VALUES (?, ?)", (role_id, perm_id))

    perms = db.execute_read(
        "SELECT p.permission_name FROM permissions p JOIN role_permissions rp ON p.permission_id = rp.permission_id WHERE rp.role_id = ?",
        (role_id,),
    )
    return RoleResponse(role_id=role_id, role_name=req.role_name, description=req.description, permissions=[p["permission_name"] for p in perms])


# --- Database Backup / Export / Import ---


@router.post("/db/backup")
def backup_to_s3(
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    bucket = os.environ.get("APPROV_S3_BUCKET")
    if not bucket:
        raise HTTPException(status_code=400, detail="APPROV_S3_BUCKET not configured")
    key = db.backup_to_s3(bucket)
    return {"message": "Backup completed", "key": key}


@router.get("/db/export")
def export_database(
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    data = db.export_db()
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment; filename=approv_export.db"},
    )


@router.post("/db/import")
async def import_database(
    file: UploadFile = File(...),
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    contents = await file.read()
    try:
        db.import_db(contents)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"message": "Database imported successfully"}


@router.post("/db/restore")
def restore_from_s3(
    req: S3RestoreRequest,
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    prefix = os.environ.get("APPROV_S3_PREFIX", "backups/approv")
    if req.bucket != os.environ.get("APPROV_S3_BUCKET") or not req.key.startswith(f"{prefix}/"):
        raise HTTPException(status_code=400, detail="Only backups from the configured bucket can be restored")
    try:
        db.restore_from_s3(req.bucket, req.key)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"message": f"Database restored from {req.key}"}


@router.get("/db/backups")
def list_s3_backups(
    current_user: UserContext = Depends(require_admin),
    db: DatabaseManager = Depends(get_db),
):
    bucket = os.environ.get("APPROV_S3_BUCKET")
    if not bucket:
        raise HTTPException(status_code=400, detail="APPROV_S3_BUCKET not configured")
    return db.list_s3_backups(bucket)
