"""Task views - pending items and workflow history."""

from __future__ import annotations

import logging

import yaml
from fastapi import APIRouter, Depends, Query

from api.dependencies import get_current_user, get_db, require_admin
from api.schemas import TaskItem
from approv.access import can_act_on_instance
from approv.db import DatabaseManager
from approv.models import UserContext

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/pending", response_model=list[TaskItem])
def get_pending_tasks(
    current_user: UserContext = Depends(get_current_user),
    db: DatabaseManager = Depends(get_db),
):
    """Get workflow instances that are waiting for the current user."""
    rows = db.execute_read(
        """SELECT wi.instance_id, wd.name as wf_def_name, wi.current_status,
                  wi.assigned_role, wi.started_by as starter_id, u.username as started_by,
                  wi.created_at, wi.updated_at, wi.completed_at, wd.workflow_yaml
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           WHERE wi.completed_at IS NULL
           ORDER BY wi.updated_at DESC"""
    )

    configs: dict[str, dict] = {}
    pending = []
    for row in rows:
        source = row.pop("workflow_yaml")
        instance = {**row, "started_by": row.pop("starter_id")}
        try:
            if source not in configs:
                configs[source] = yaml.safe_load(source)
            waiting = can_act_on_instance(configs[source], instance, current_user)
        except Exception:
            # One broken definition must not hide everyone else's tasks.
            logger.exception("Cannot read the workflow for case %s", row["instance_id"])
            continue
        if waiting:
            pending.append(TaskItem(**row))
    return pending


@router.get("/history", response_model=list[TaskItem])
def get_past_workflows(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(get_current_user),
    db: DatabaseManager = Depends(get_db),
):
    """Get completed workflows the user participated in or started."""
    rows = db.execute_read(
        """SELECT DISTINCT wi.instance_id, wd.name as wf_def_name, wi.current_status,
                  wi.assigned_role, u.username as started_by,
                  wi.created_at, wi.updated_at, wi.completed_at
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           JOIN users u ON wi.started_by = u.user_id
           LEFT JOIN audit_trail at ON wi.instance_id = at.instance_id AND at.user_id = ?
           WHERE (wi.started_by = ? OR at.user_id = ?)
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
    db: DatabaseManager = Depends(get_db),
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
