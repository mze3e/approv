"""Task views - pending items and workflow history."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from approv.api.dependencies import get_current_user, get_db, require_admin
from approv.api.schemas import TaskItem
from approv.access import can_do_task
from approv.db import Database
from approv.models import UserContext

router = APIRouter()


@router.get("/pending", response_model=list[TaskItem])
def get_pending_tasks(
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """Get the tasks waiting for the current user, the most urgent first."""
    rows = db.execute_read(
        """SELECT t.task_id, t.step, t.roles_json, t.assignee_id, t.allow_self, t.due_at, t.activation, wi.instance_id, wi.wf_def_id, wd.name AS wf_def_name,
                  wi.current_status, wi.assigned_role, wi.started_by AS starter_id,
                  u.username AS started_by, wi.created_at, wi.updated_at, wi.completed_at
           FROM tasks t
           JOIN workflow_instances wi ON wi.instance_id = t.instance_id
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           WHERE t.status = 'open' AND wi.completed_at IS NULL
           ORDER BY t.due_at NULLS LAST, wi.updated_at DESC, t.task_id"""
    )
    decided = {
        (r["instance_id"], r["activation"])
        for r in db.execute_read(
            "SELECT instance_id, activation FROM tasks WHERE status = 'done' AND completed_by = ?",
            (current_user.user_id,),
        )
    }
    return [
        TaskItem(**row) for row in rows
        if can_do_task(row, row["wf_def_id"], row["starter_id"], current_user)
        and (row["instance_id"], row["activation"]) not in decided
    ]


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
