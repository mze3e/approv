"""Task views - pending items and workflow history."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query

from approv.api.dependencies import get_current_user, get_db, load_context, require_admin
from approv.api.schemas import Delegation, DelegationRequest, Person, ReassignRequest, TaskItem
from approv.access import ADMIN_ROLE, acting_as, agent_may_act, already_approved, is_eligible
from approv.engine import Case
from approv.db import Database, now
from approv.models import UserContext

router = APIRouter()


@router.get("/pending", response_model=list[TaskItem])
def get_pending_tasks(
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Get the tasks waiting for the current user, the most urgent first."""
    rows = db.execute_read(
        """SELECT t.task_id, t.step, t.roles_json, t.assignee_id, t.claimed_by, t.allow_self, t.due_at,
                  t.activation, c.username AS claimed_by_name, wi.instance_id, wi.wf_def_id,
                  wd.name AS wf_def_name, wi.current_status, wi.assigned_role, wi.started_by AS starter_id,
                  u.username AS started_by, wi.created_at, wi.updated_at, wi.completed_at
           FROM tasks t
           JOIN workflow_instances wi ON wi.instance_id = t.instance_id
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           LEFT JOIN users c ON c.user_id = t.claimed_by
           WHERE t.status = 'open' AND wi.completed_at IS NULL
           ORDER BY t.due_at NULLS LAST, wi.updated_at DESC, t.task_id"""
    )
    found = []
    for row in rows:
        principal = acting_as(db.execute_read, row, row["wf_def_id"], row["starter_id"], current_user)
        if not principal:
            continue
        found.append(TaskItem(**row, **{
            "acting_for": None if principal is current_user else principal.username,
            "can_claim": principal is current_user and not row["claimed_by"] and row["roles_json"] != "[]",
        }))
    return found


@router.get("/open", response_model=list[TaskItem])
def get_open_tasks(current_user: UserContext = Depends(require_admin), db: Database = Depends(get_db)):
    """Admin: every open task and who holds it, so that one whose holder is away can be passed on."""
    rows = db.execute_read(
        """SELECT t.task_id, t.step, t.claimed_by, t.due_at, COALESCE(c.username, a.username) AS claimed_by_name,
                  wi.instance_id, wd.name AS wf_def_name, wi.current_status, u.username AS started_by
           FROM tasks t
           JOIN workflow_instances wi ON wi.instance_id = t.instance_id
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           LEFT JOIN users c ON c.user_id = t.claimed_by
           LEFT JOIN users a ON a.user_id = t.assignee_id
           WHERE t.status = 'open' AND wi.completed_at IS NULL
           ORDER BY t.due_at NULLS LAST, t.task_id"""
    )
    return [TaskItem(**row) for row in rows]


def _open_task(tx, task_id: int) -> tuple[dict, dict]:
    task = tx.get("tasks", task_id)
    if not task or task["status"] != "open":
        raise HTTPException(status_code=404, detail="That task is no longer open")
    return task, tx.get("workflow_instances", task["instance_id"])


def _queue_notice(tx, task: dict):
    """E-mail whoever can now act on ``task``."""
    if os.environ.get("SMTP_HOST"):
        tx.insert("jobs", {
            "instance_id": task["instance_id"], "token_id": task["token_id"], "task_id": task["task_id"],
            "kind": "notify", "step": task["step"], "run_at": now(), "status": "pending", "attempts": 0,
            "max_attempts": 4, "payload_json": "{}", "last_error": "",
        })


def _record(tx, task: dict, user: UserContext, action: str, description: str = ""):
    tx.insert("audit_trail", {
        "instance_id": task["instance_id"], "status": task["step"], "action": action,
        "description": description, "user_id": user.user_id, "role_name": "",
    })


@router.post("/{task_id}/claim")
def claim(task_id: int, current_user: UserContext = Depends(get_current_user), db: Database = Depends(get_db)):
    """Take a task open to several people, so the others leave it alone."""
    with db.transaction() as tx:
        task, case = _open_task(tx, task_id)
        if task["roles_json"] == "[]" or not is_eligible(task, case["wf_def_id"], case["started_by"], current_user):
            raise HTTPException(status_code=403, detail="This task is not open for you to claim")
        step = Case(tx, task["instance_id"]).config["steps"][task["step"]]
        if not agent_may_act(step, case["started_by"], current_user):
            raise HTTPException(status_code=403, detail="A person has to act on this step")
        if task["claimed_by"]:
            raise HTTPException(status_code=409, detail="Someone has already claimed this task")
        if already_approved(tx.read, task, current_user.user_id):
            raise HTTPException(status_code=403, detail="You have already acted on this step")
        tx.update("tasks", task_id, {"claimed_by": current_user.user_id})
        _record(tx, task, current_user, "Claimed")
    return {"message": "Claimed"}


@router.post("/{task_id}/release")
def release(task_id: int, current_user: UserContext = Depends(get_current_user), db: Database = Depends(get_db)):
    with db.transaction() as tx:
        task, _ = _open_task(tx, task_id)
        if task["claimed_by"] != current_user.user_id and ADMIN_ROLE not in current_user.roles:
            raise HTTPException(status_code=403, detail="Only the claimer or an administrator can release it")
        if not task["claimed_by"]:
            raise HTTPException(status_code=409, detail="This task is not claimed")
        tx.update("tasks", task_id, {"claimed_by": None})
        _record(tx, task, current_user, "Released")
        _queue_notice(tx, task)
    return {"message": "Released"}


@router.post("/{task_id}/reassign")
def reassign(
    task_id: int,
    req: ReassignRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Pass a claimed task to someone else who holds its role. Administrators may pick anyone."""
    target_row = db.execute_read_one(
        "SELECT user_id, username FROM users WHERE user_id = ? AND is_active = 1", (req.user_id,)
    )
    target = target_row and load_context(db, target_row["user_id"], target_row["username"], stand_ins=False)
    admin = ADMIN_ROLE in current_user.roles
    with db.transaction() as tx:
        task, case = _open_task(tx, task_id)
        if not admin and task["claimed_by"] != current_user.user_id:
            raise HTTPException(status_code=403, detail="Claim the task first, or ask an administrator")
        if not target:
            raise HTTPException(status_code=422, detail="No such active user")
        # Asked of the step, not the task: a task given to one person no longer lists roles.
        step = Case(tx, task["instance_id"]).config["steps"][task["step"]]
        if step.get("roles") and case["started_by"] == target.user_id and not task["allow_self"]:
            raise HTTPException(status_code=409, detail="People cannot approve their own request")
        if already_approved(tx.read, task, target.user_id):
            raise HTTPException(status_code=409, detail="That person has already acted on this step")
        if task["roles_json"] != "[]" and is_eligible(task, case["wf_def_id"], case["started_by"], target):
            tx.update("tasks", task_id, {"claimed_by": target.user_id})
        elif admin:
            tx.update("tasks", task_id, {"roles_json": "[]", "assignee_id": target.user_id, "claimed_by": None})
        else:
            raise HTTPException(status_code=409, detail="That person does not hold the role for this task")
        _record(tx, task, current_user, "Reassigned", f"To {target.username}")
        _queue_notice(tx, task)
    return {"message": f"Given to {target.username}"}


# --- Standing in ---


@router.get("/people", response_model=list[Person])
def people(current_user: UserContext = Depends(get_current_user), db: Database = Depends(get_db)):
    """Names to choose from when delegating or reassigning."""
    return db.execute_read("SELECT user_id, username FROM users WHERE is_active = 1 ORDER BY username")


def _delegations(db: Database, user: UserContext) -> list[dict]:
    where, params = "d.ends_at > ?", [now()]
    if ADMIN_ROLE not in user.roles:
        where += " AND (d.user_id = ? OR d.delegate_id = ?)"
        params += [user.user_id, user.user_id]
    return db.execute_read(
        f"""SELECT d.delegation_id, d.user_id, u.username, d.delegate_id, v.username AS delegate_name,
                   d.starts_at, d.ends_at
            FROM delegations d JOIN users u ON u.user_id = d.user_id
            JOIN users v ON v.user_id = d.delegate_id
            WHERE {where} ORDER BY d.starts_at, d.delegation_id""",
        tuple(params),
    )


@router.get("/delegations", response_model=list[Delegation])
def list_delegations(current_user: UserContext = Depends(get_current_user), db: Database = Depends(get_db)):
    return _delegations(db, current_user)


def _when(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Not a date or time: {value}")
    if moment.tzinfo:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


@router.post("/delegations")
def add_delegation(
    req: DelegationRequest,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Out of office: someone else may act on your tasks between two times."""
    user_id = req.user_id or current_user.user_id
    if user_id != current_user.user_id and ADMIN_ROLE not in current_user.roles:
        raise HTTPException(status_code=403, detail="Only an administrator can set this for someone else")
    starts, ends = _when(req.starts_at), _when(req.ends_at)
    if ends <= starts or ends <= now():
        raise HTTPException(status_code=422, detail="The end needs to be after the start and in the future")
    if user_id == req.delegate_id:
        raise HTTPException(status_code=422, detail="Choose someone else")
    with db.transaction() as tx:
        for person in (user_id, req.delegate_id):
            row = tx.get("users", person)
            if not row or not row["is_active"]:
                raise HTTPException(status_code=422, detail="No such active user")
        delegation_id = tx.insert("delegations", {
            "user_id": user_id, "delegate_id": req.delegate_id, "starts_at": starts, "ends_at": ends,
        })
    return {"delegation_id": delegation_id}


@router.delete("/delegations/{delegation_id}")
def end_delegation(
    delegation_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    with db.transaction() as tx:
        row = tx.get("delegations", delegation_id)
        if not row or (row["user_id"] != current_user.user_id and ADMIN_ROLE not in current_user.roles):
            raise HTTPException(status_code=404, detail="No such delegation")
        tx.delete("delegations", delegation_id)
    return {"message": "Removed"}


@router.get("/history", response_model=list[TaskItem])
def get_past_workflows(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Get completed workflows the user participated in or started."""
    rows = db.execute_read(
        """SELECT DISTINCT wi.instance_id, wd.name as wf_def_name, wi.current_status,
                  wi.assigned_role, u.username as started_by,
                  wi.created_at, wi.updated_at, wi.completed_at
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           LEFT JOIN audit_trail a ON wi.instance_id = a.instance_id AND a.user_id = ?
           WHERE (wi.started_by = ? OR a.user_id = ?)
           ORDER BY wi.updated_at DESC
           LIMIT ? OFFSET ?""",
        (current_user.user_id, current_user.user_id, current_user.user_id, limit, offset),
    )

    return [TaskItem(**row) for row in rows]


@router.get("/all", response_model=list[TaskItem])
def get_all_tasks(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(require_admin),
    db: Database = Depends(get_db),
):
    """Admin: get all active workflow instances."""
    rows = db.execute_read(
        """SELECT wi.instance_id, wd.name as wf_def_name, wi.current_status,
                  wi.assigned_role, u.username as started_by,
                  wi.created_at, wi.updated_at, wi.completed_at
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           ORDER BY wi.updated_at DESC
           LIMIT ? OFFSET ?""",
        (limit, offset),
    )

    return [TaskItem(**row) for row in rows]
