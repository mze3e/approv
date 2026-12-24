"""Admin endpoints: workflow definitions, user/role CRUD, backup."""

from __future__ import annotations

import os

import yaml

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from approv import audit, sso
from approv.access import can_act_on_instance, view_reasons
from approv.api.dependencies import get_current_user, get_db, load_context, require_admin
from approv.api.schemas import (
    AccessExplanation,
    RoleMapping,
    RoleMappingRequest,
    WorkflowRolesRequest,
    RoleCreateRequest,
    RoleResponse,
    UserCreateRequest,
    UserInfo,
    UserUpdateRequest,
    WorkflowDefinitionCreateRequest,
    WorkflowDefinitionDetail,
    WorkflowDefinitionResponse,
    WorkflowDefinitionUpdateRequest,
)
from approv.access import ADMIN_ROLE
from approv.db import Database, create_user as create_user_row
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
            _check_flag(config, "The workflow")
            for name, step in steps.items():
                if not isinstance(step, dict) or "class" not in step:
                    raise ValueError(f"Step '{name}' needs a class")
                _check_flag(step, f"Step '{name}'")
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


def _check_flag(settings: dict, where: str):
    if not isinstance(settings.get("allow_self_approval", False), bool):
        raise ValueError(f"{where} needs 'allow_self_approval' to be true or false")


def _check_local(user: dict):
    if user.get("auth_source") == "sso":
        raise HTTPException(
            status_code=409, detail="This account signs in with single sign-on; manage it in the identity provider"
        )


def _check_grant(tx, role_id: int, wf_def_id: int):
    """A role for one workflow, or for all of them when ``wf_def_id`` is 0."""
    role = tx.get("roles", role_id)
    if not role:
        raise HTTPException(status_code=422, detail=f"Unknown role id: {role_id}")
    if wf_def_id and not tx.get("workflow_definitions", wf_def_id):
        raise HTTPException(status_code=422, detail=f"Unknown workflow id: {wf_def_id}")
    if wf_def_id and role["role_name"] == ADMIN_ROLE:
        raise HTTPException(status_code=422, detail="ADMIN cannot be limited to one workflow")


def _user_info(db: Database, user_id: int) -> UserInfo:
    user = db.execute_read_one("SELECT user_id, username, email, auth_source FROM users WHERE user_id = ?", (user_id,))
    roles = db.execute_read(
        "SELECT r.role_name FROM roles r JOIN user_roles ur ON r.role_id = ur.role_id "
        "WHERE ur.user_id = ? ORDER BY r.role_id",
        (user_id,),
    )
    scoped = db.execute_read(
        "SELECT role_id, wf_def_id FROM scoped_roles WHERE user_id = ? ORDER BY wf_def_id, role_id", (user_id,)
    )
    return UserInfo(
        user_id=user["user_id"], username=user["username"], email=user["email"],
        roles=[r["role_name"] for r in roles], auth_source=user["auth_source"] or "local",
        workflow_roles=scoped,
    )


def _check_roles(tx, role_ids: list[int]):
    known = {r["role_id"] for r in tx.read("SELECT role_id FROM roles")}
    unknown = sorted(set(role_ids) - known)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown role ids: {unknown}")


def _set_roles(tx, user_id: int, role_ids: list[int]):
    wanted = set(role_ids)
    held = {r["role_id"] for r in tx.read("SELECT role_id FROM user_roles WHERE user_id = ?", (user_id,))}
    for role_id in held - wanted:
        tx.delete("user_roles", [user_id, role_id])
    for role_id in wanted - held:
        tx.insert("user_roles", {"user_id": user_id, "role_id": role_id})


def _admin_count(tx, excluding_user: int) -> int:
    """Local administrators only: single sign-on roles can vanish, and one must remain."""
    return tx.read_one(
        """SELECT COUNT(*) AS n FROM users u
           JOIN user_roles ur ON ur.user_id = u.user_id
           JOIN roles r ON r.role_id = ur.role_id
           WHERE r.role_name = ? AND u.is_active = 1 AND u.user_id != ?
             AND COALESCE(u.auth_source, 'local') = 'local'""",
        (ADMIN_ROLE, excluding_user),
    )["n"]


# --- Workflow Definitions ---


@router.get("/workflow-definitions", response_model=list[WorkflowDefinitionResponse])
def list_workflow_definitions(
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    rows = db.execute_read("SELECT wf_def_id, name, description, is_active FROM workflow_definitions ORDER BY wf_def_id")
    return [WorkflowDefinitionResponse(**row) for row in rows]


@router.get("/workflow-definitions/{wf_def_id}", response_model=WorkflowDefinitionDetail)
def get_workflow_definition(
    wf_def_id: int,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    row = db.execute_read_one("SELECT * FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Workflow definition not found")
    return WorkflowDefinitionDetail(**row)


@router.post("/workflow-definitions", response_model=WorkflowDefinitionResponse)
def create_workflow_definition(
    req: WorkflowDefinitionCreateRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    _check_definition(req.workflow_yaml, req.form_yaml)
    with db.transaction() as tx:
        wf_def_id = tx.insert("workflow_definitions", req.model_dump())
    return WorkflowDefinitionResponse(wf_def_id=wf_def_id, name=req.name, description=req.description)


@router.put("/workflow-definitions/{wf_def_id}", response_model=WorkflowDefinitionResponse)
def update_workflow_definition(
    wf_def_id: int,
    req: WorkflowDefinitionUpdateRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    existing = db.execute_read_one("SELECT * FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    if not existing:
        raise HTTPException(status_code=404, detail="Workflow definition not found")

    steps = _check_definition(req.workflow_yaml, req.form_yaml)

    changes = {
        field: value
        for field in ["name", "description", "workflow_yaml", "form_yaml", "seed_data_json"]
        if (value := getattr(req, field)) is not None
    }
    if req.is_active is not None:
        changes["is_active"] = 1 if req.is_active else 0

    if changes:
        # The check and the change share a transaction, so no case can move in between.
        with db.transaction() as tx:
            if steps is not None:
                # Open cases must still find the step they are waiting on.
                waiting = tx.read(
                    "SELECT DISTINCT current_status FROM workflow_instances "
                    "WHERE wf_def_id = ? AND completed_at IS NULL",
                    (wf_def_id,),
                )
                missing = sorted({r["current_status"] for r in waiting} - set(steps) - {"stop"})
                if missing:
                    raise HTTPException(status_code=409, detail=f"Open workflows are waiting on removed steps: {missing}")
            tx.update("workflow_definitions", wf_def_id, changes)

    updated = db.execute_read_one("SELECT wf_def_id, name, description, is_active FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    return WorkflowDefinitionResponse(**updated)


# --- Users ---


@router.get("/users", response_model=list[UserInfo])
def list_users(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    users = db.execute_read("SELECT user_id FROM users WHERE is_active = 1 ORDER BY user_id")
    return [_user_info(db, u["user_id"]) for u in users]


@router.post("/users", response_model=UserInfo)
def create_user(
    req: UserCreateRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    _check_password(req.password)
    with db.transaction() as tx:
        _check_roles(tx, req.role_ids)
        user_id = create_user_row(tx, req.username, req.password, req.email, req.phone)
        _set_roles(tx, user_id, req.role_ids)

    return _user_info(db, user_id)


@router.put("/users/{user_id}", response_model=UserInfo)
def update_user(
    user_id: int,
    req: UserUpdateRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    existing = db.execute_read_one("SELECT * FROM users WHERE user_id = ?", (user_id,))
    if not existing:
        raise HTTPException(status_code=404, detail="User not found")

    if req.password is not None or req.role_ids is not None:
        _check_local(existing)
    if req.password is not None:
        _check_password(req.password)
    changes = {
        field: value for field in ["email", "phone"] if (value := getattr(req, field)) is not None
    }
    if req.is_active is not None:
        changes["is_active"] = 1 if req.is_active else 0
    if req.password is not None:
        changes["password_hash"] = hash_password(req.password)

    # One transaction, so a refused or failed change leaves the account as it was.
    with db.transaction() as tx:
        drops_admin = req.is_active is False
        if req.role_ids is not None:
            _check_roles(tx, req.role_ids)
            admin = tx.read_one("SELECT role_id FROM roles WHERE role_name = ?", (ADMIN_ROLE,))
            drops_admin = drops_admin or admin["role_id"] not in req.role_ids
        if drops_admin and _admin_count(tx, excluding_user=user_id) == 0:
            raise HTTPException(status_code=409, detail="This is the last active administrator")

        if changes:
            tx.update("users", user_id, changes)
        if req.role_ids is not None:
            _set_roles(tx, user_id, req.role_ids)

    return _user_info(db, user_id)


@router.put("/users/{user_id}/workflow-roles", response_model=UserInfo)
def set_workflow_roles(
    user_id: int,
    req: WorkflowRolesRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Replace the roles this person holds for single workflows."""
    with db.transaction() as tx:
        user = tx.get("users", user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        _check_local(user)
        wanted = set()
        for item in req.assignments:
            if not item.wf_def_id:
                raise HTTPException(status_code=422, detail="Choose a workflow")
            _check_grant(tx, item.role_id, item.wf_def_id)
            wanted.add((item.role_id, item.wf_def_id))
        sso.set_scoped_roles(tx, user_id, wanted)
    return _user_info(db, user_id)


# --- Single sign-on role mappings ---


@router.get("/role-mappings", response_model=list[RoleMapping])
def list_role_mappings(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    return db.execute_read("SELECT mapping_id, value, role_id, wf_def_id FROM role_mappings ORDER BY value, mapping_id")


@router.post("/role-mappings", response_model=RoleMapping)
def create_role_mapping(
    req: RoleMappingRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    value = req.value.strip()
    if not value:
        raise HTTPException(status_code=422, detail="Enter the value the identity provider sends")
    with db.transaction() as tx:
        _check_grant(tx, req.role_id, req.wf_def_id)
        mapping_id = tx.insert("role_mappings", {"value": value, "role_id": req.role_id, "wf_def_id": req.wf_def_id})
    return RoleMapping(mapping_id=mapping_id, value=value, role_id=req.role_id, wf_def_id=req.wf_def_id)


@router.delete("/role-mappings/{mapping_id}")
def delete_role_mapping(
    mapping_id: int,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    with db.transaction() as tx:
        if not tx.get("role_mappings", mapping_id):
            raise HTTPException(status_code=404, detail="Mapping not found")
        tx.delete("role_mappings", mapping_id)
    return {"message": "Removed"}


# --- Access and audit checks ---


@router.get("/access/{instance_id}", response_model=AccessExplanation)
def explain_access(
    instance_id: int,
    user_id: int,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Why a person can, or cannot, see a case."""
    instance = db.execute_read_one(
        """SELECT wi.*, wd.workflow_yaml FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id WHERE wi.instance_id = ?""",
        (instance_id,),
    )
    user = db.execute_read_one("SELECT user_id, username, is_active FROM users WHERE user_id = ?", (user_id,))
    if not instance or not user:
        raise HTTPException(status_code=404, detail="No such case or user")
    if not user["is_active"]:
        return AccessExplanation(
            username=user["username"], can_view=False, can_act=False, reasons=["The account is disabled"]
        )
    context = load_context(db, user_id, user["username"])
    config = yaml.safe_load(instance["workflow_yaml"])
    reasons = view_reasons(db, config, instance, context)
    return AccessExplanation(
        username=user["username"], can_view=bool(reasons),
        can_act=can_act_on_instance(config, instance, context), reasons=reasons,
    )


@router.get("/audit/verify")
def verify_audit(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    return audit.check(db.execute_read)


# --- Roles ---


@router.get("/roles", response_model=list[RoleResponse])
def list_roles(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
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
    db: Database = Depends(get_db),
):
    with db.transaction() as tx:
        known = {r["permission_id"] for r in tx.read("SELECT permission_id FROM permissions")}
        unknown = sorted(set(req.permission_ids) - known)
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown permission ids: {unknown}")
        role_id = tx.insert("roles", {"role_name": req.role_name, "description": req.description})
        for permission_id in set(req.permission_ids):
            tx.insert("role_permissions", {"role_id": role_id, "permission_id": permission_id})

    perms = db.execute_read(
        "SELECT p.permission_name FROM permissions p JOIN role_permissions rp ON p.permission_id = rp.permission_id WHERE rp.role_id = ?",
        (role_id,),
    )
    return RoleResponse(role_id=role_id, role_name=req.role_name, description=req.description, permissions=[p["permission_name"] for p in perms])


# --- Backup ---


@router.post("/db/backup")
def backup_now(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    destination = os.environ.get("APPROV_BACKUP")
    if not destination:
        raise HTTPException(status_code=400, detail="APPROV_BACKUP is not set")
    number = db.backup(destination)
    return {"message": f"Backup {number} written to {destination}", "copy": number}


@router.get("/db/export")
def export_database(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    return Response(
        content=db.export_zip(),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=approv-backup.zip"},
    )
