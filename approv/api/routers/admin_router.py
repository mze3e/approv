"""Admin endpoints: workflow definitions, user/role CRUD, backup."""

from __future__ import annotations

import json
import os

import yaml
from flashduck import FlashDuckError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from approv import ai, audit, definition, ops, designer, sso, templates, testrun
from approv.ai import draft as ai_draft
from approv.access import AGENT, actionable_tasks, view_reasons
from approv.api.dependencies import get_current_user, get_db, load_context, require_admin
from approv.api.schemas import (
    AccessExplanation,
    CheckRequest,
    CheckResult,
    Draft,
    DraftRequest,
    LookupList,
    JobItem,
    RetentionRequest,
    RetentionRule,
    TemplateItem,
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
from approv.db import Database, create_user as create_user_row, now
from approv.engine import SERVICES, Case, current_version
from approv.passwords import hash_password, password_problem
from approv.models import UserContext

router = APIRouter()


def _check_password(password: str):
    problem = password_problem(password)
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def _check_definition(workflow_yaml: str, form_yaml: str | None) -> None:
    """Reject definitions that cannot run."""
    try:
        if form_yaml is not None:
            form = yaml.safe_load(form_yaml)
            if not isinstance(form, dict) or not isinstance(form.get("form"), dict):
                raise ValueError("Form YAML needs a 'form' section")
        definition.load(workflow_yaml, form_yaml)
    except (yaml.YAMLError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))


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


def _check_agent_roles(tx, role_ids: list[int]):
    admin = tx.read_one("SELECT role_id FROM roles WHERE role_name = ?", (ADMIN_ROLE,))
    if admin and admin["role_id"] in role_ids:
        raise HTTPException(status_code=422, detail="An agent account cannot be an administrator")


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
        current_version(tx, wf_def_id, current_user.user_id)
    return WorkflowDefinitionResponse(wf_def_id=wf_def_id, name=req.name, description=req.description)


@router.put("/workflow-definitions/{wf_def_id}", response_model=WorkflowDefinitionResponse)
def update_workflow_definition(
    wf_def_id: int,
    req: WorkflowDefinitionUpdateRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Save a definition. A changed workflow or form becomes a new version;
    cases already running stay on the one they started with."""
    existing = db.execute_read_one("SELECT * FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    if not existing:
        raise HTTPException(status_code=404, detail="Workflow definition not found")

    changes = {
        field: value
        for field in ["name", "description", "workflow_yaml", "form_yaml", "seed_data_json"]
        if (value := getattr(req, field)) is not None
    }
    if req.is_active is not None:
        changes["is_active"] = 1 if req.is_active else 0
    if req.workflow_yaml is not None or req.form_yaml is not None:
        merged = {**existing, **changes}
        _check_definition(merged["workflow_yaml"], merged["form_yaml"])

    if changes:
        with db.transaction() as tx:
            tx.update("workflow_definitions", wf_def_id, changes)
            if {"workflow_yaml", "form_yaml", "seed_data_json"} & set(changes):
                current_version(tx, wf_def_id, current_user.user_id)

    updated = db.execute_read_one(
        "SELECT wf_def_id, name, description, is_active FROM workflow_definitions WHERE wf_def_id = ?",
        (wf_def_id,),
    )
    return WorkflowDefinitionResponse(**updated)


# --- Designer support ---


@router.post("/definitions/check", response_model=CheckResult)
def check_definition(req: CheckRequest, current_user: UserContext = Depends(require_admin)):
    """Is this definition usable, and what does it look like?"""
    try:
        _check_definition(req.workflow_yaml, req.form_yaml)
    except HTTPException as e:
        return CheckResult(ok=False, error=str(e.detail))
    return CheckResult(ok=True, diagram=designer.diagram(definition.load(req.workflow_yaml, req.form_yaml)))


@router.post("/definitions/test", response_model=CheckResult)
def test_definition(
    req: CheckRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Run a case with these answers, everyone approving, and keep nothing."""
    checked = check_definition(req, current_user)
    if checked.ok:
        try:
            checked.path, checked.outcome = testrun.run(
                db, req.workflow_yaml, req.form_yaml, req.values, current_user.user_id
            )
        except ValueError as e:
            checked.ok, checked.error = False, str(e)
    return checked


@router.post("/definitions/draft", response_model=Draft)
def draft_definition(
    req: DraftRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Draft a workflow from a description. Nothing is saved; a person publishes it."""
    if not ai.available():
        raise HTTPException(status_code=409, detail="AI features are off: no API key is set")
    if not req.prompt.strip():
        raise HTTPException(status_code=422, detail="Describe the workflow")
    roles = [r["role_name"] for r in db.execute_read(
        "SELECT role_name FROM roles WHERE is_active = 1 AND role_name != ? ORDER BY role_id", (ADMIN_ROLE,)
    )]
    people = {r["username"] for r in db.execute_read("SELECT username FROM users WHERE is_active = 1")}

    def try_out(workflow_yaml, form_yaml, sample):
        return testrun.run(db, workflow_yaml, form_yaml, sample, current_user.user_id)

    try:
        return ai_draft.draft(req.prompt, roles, people, req.model, try_out)
    except ai.AIError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/lists", response_model=list[LookupList])
def lookup_lists(current_user: UserContext = Depends(require_admin), db: Database = Depends(get_db)):
    rows = db.execute_read("SELECT name, items_json FROM lookup_lists ORDER BY name")
    return [LookupList(name=r["name"], items=json.loads(r["items_json"])) for r in rows]


@router.put("/lists", response_model=LookupList)
def save_lookup_list(
    req: LookupList,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Add or replace a list of choices that forms can use (``options_from: list:NAME``)."""
    name = req.name.strip()
    items = list(dict.fromkeys(i.strip() for i in req.items if i.strip()))
    if not name or len(name) > 100 or len(items) > 5000:
        raise HTTPException(status_code=422, detail="Give a name and at most 5000 values")
    with db.transaction() as tx:
        if tx.get("lookup_lists", name):
            tx.update("lookup_lists", name, {"items_json": json.dumps(items)})
        else:
            tx.insert("lookup_lists", {"name": name, "items_json": json.dumps(items)})
    return LookupList(name=name, items=items)


# --- Templates ---


@router.get("/templates", response_model=list[TemplateItem])
def list_templates(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    names = {r["name"] for r in db.execute_read("SELECT name FROM workflow_definitions")}
    return [
        TemplateItem(key=t["key"], name=t["name"], description=t["description"], installed=t["name"] in names)
        for t in templates.all_templates()
    ]


@router.post("/templates/{key}", response_model=WorkflowDefinitionResponse)
def install_template(
    key: str,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Add a shipped workflow, and the roles it needs, to this installation."""
    template = next((t for t in templates.all_templates() if t["key"] == key), None)
    if not template:
        raise HTTPException(status_code=404, detail="No such template")
    with db.transaction() as tx:
        wf_def_id = templates.install(tx, template, current_user.user_id)
    return WorkflowDefinitionResponse(
        wf_def_id=wf_def_id, name=template["name"], description=template["description"]
    )


# --- Jobs ---


@router.get("/jobs", response_model=list[JobItem])
def list_jobs(
    status: str = "failed",
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Timers, reminders and service calls, by status."""
    return db.execute_read(
        """SELECT j.job_id, j.instance_id, wd.name AS wf_def_name, j.step, j.kind, j.status,
                  j.attempts, j.run_at, j.last_error
           FROM jobs j
           JOIN workflow_instances wi ON wi.instance_id = j.instance_id
           JOIN workflow_definitions wd ON wd.wf_def_id = wi.wf_def_id
           WHERE j.status = ? ORDER BY j.job_id DESC LIMIT 200""",
        (status,),
    )


def _failed_job(tx, job_id: int) -> dict:
    job = tx.get("jobs", job_id)
    if not job:
        raise HTTPException(status_code=404, detail="No such job")
    if job["status"] != "failed":
        raise HTTPException(status_code=409, detail="Only a failed job can be retried or skipped")
    return job


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: int,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    with db.transaction() as tx:
        _failed_job(tx, job_id)
        tx.update("jobs", job_id, {"status": "pending", "attempts": 0, "run_at": now()})
    return {"message": "The job will run again"}


@router.post("/jobs/{job_id}/skip")
def skip_job(
    job_id: int,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Carry the case on as if the step had succeeded."""
    try:
        with db.transaction() as tx:
            job = _failed_job(tx, job_id)
            tx.update("jobs", job_id, {"status": "skipped"})
            # Reminders and escalations move nothing, so skipping them ends there.
            if job["kind"] in (*SERVICES, "timer"):
                Case(tx, job["instance_id"], current_user.user_id, ADMIN_ROLE).job_succeeded(
                    job, note="Step skipped by an administrator"
                )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"message": "Skipped"}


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
        if req.agent:
            _check_agent_roles(tx, req.role_ids)
        user_id = create_user_row(tx, req.username, req.password, req.email, req.phone)
        if req.agent:
            tx.update("users", user_id, {"auth_source": AGENT})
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
            if existing["auth_source"] == AGENT:
                _check_agent_roles(tx, req.role_ids)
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
        "SELECT * FROM workflow_instances WHERE instance_id = ?",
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
    reasons = view_reasons(db, instance, context)
    return AccessExplanation(
        username=user["username"], can_view=bool(reasons),
        can_act=bool(actionable_tasks(db.execute_read, instance, context)), reasons=reasons,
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
    try:
        number = ops.backup(db, destination)
    except (FlashDuckError, OSError, ValueError) as e:
        raise HTTPException(status_code=500, detail=f"Backup failed: {e}")
    return {"message": f"Backup {number} written to {destination}", "copy": number}


@router.get("/db/export")
def export_database(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    try:
        content = db.export_zip()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Export failed: {e}")
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=approv-backup.zip"},
    )


# --- Operations ---


@router.get("/health")
def system_health(
    request: Request,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    worker = getattr(request.app.state, "worker", None)
    return ops.health(db, None if worker is None else worker.is_alive())


@router.post("/db/drill")
def restore_drill(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Restore the scheduled backup into a temporary folder and check it."""
    source = os.environ.get("APPROV_BACKUP")
    if not source:
        raise HTTPException(status_code=400, detail="APPROV_BACKUP is not set")
    return ops.drill(db, source)


def _retention(db: Database, wf_def_id: int, name: str, days: int | None) -> RetentionRule:
    return RetentionRule(
        wf_def_id=wf_def_id, name=name, days=days,
        expired=len(ops.expired(db.execute_read, wf_def_id, days)) if days else 0,
    )


@router.get("/retention", response_model=list[RetentionRule])
def list_retention(
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    return [
        _retention(db, d["wf_def_id"], d["name"], ops.retention_days(db, d["wf_def_id"]))
        for d in db.execute_read("SELECT wf_def_id, name FROM workflow_definitions ORDER BY name")
    ]


@router.get("/retention/{wf_def_id}", response_model=RetentionRule)
def preview_retention(
    wf_def_id: int,
    days: int = Query(ge=1),
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """How many cases a rule of ``days`` would clear at once."""
    return _retention(db, wf_def_id, _workflow_name(db, wf_def_id), days)


@router.put("/retention/{wf_def_id}", response_model=RetentionRule)
def set_retention(
    wf_def_id: int,
    req: RetentionRequest,
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    name = _workflow_name(db, wf_def_id)
    ops.set_retention(db, wf_def_id, req.days)
    return _retention(db, wf_def_id, name, req.days)


def _workflow_name(db: Database, wf_def_id: int) -> str:
    row = db.execute_read_one("SELECT name FROM workflow_definitions WHERE wf_def_id = ?", (wf_def_id,))
    if not row:
        raise HTTPException(status_code=404, detail="No such workflow")
    return row["name"]
