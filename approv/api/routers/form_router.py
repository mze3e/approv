"""Form specification endpoint - the key thin-client endpoint."""

from __future__ import annotations

import json

import yaml
from fastapi import APIRouter, Depends, HTTPException

from approv.api.dependencies import get_current_user, get_db
from approv import definition, forms, settings
from approv.access import ADMIN_ROLE, actionable_tasks, agent_may_act, can_view
from approv.db import Database
from approv.form_spec import FormSpecBuilder
from approv.models import FormSpec, UserContext
from approv.validation import ValidationService

router = APIRouter()


@router.get("/{instance_id}", response_model=FormSpec)
def get_form_spec(
    instance_id: int,
    task_id: int | None = None,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """
    Returns the complete form specification for a workflow instance.
    Includes field types, current values, disabled flags, validation rules, and available actions.
    This is everything the Streamlit client needs to render the form.
    """
    instance = db.execute_read_one(
        """SELECT wi.*, v.form_yaml, v.workflow_yaml
           FROM workflow_instances wi
           JOIN workflow_versions v ON v.version_id = wi.version_id
           WHERE wi.instance_id = ?""",
        (instance_id,),
    )
    if not instance:
        raise HTTPException(status_code=404, detail="Workflow instance not found")
    if not can_view(db, instance, current_user):
        raise HTTPException(status_code=403, detail="You do not have access to this workflow")

    form_config = yaml.safe_load(instance["form_yaml"])
    form_data = json.loads(instance["form_data"])

    # Load validation service
    validation_path = settings.validation_rules_path()
    validation_service = None
    if validation_path.exists():
        validation_service = ValidationService(config_path=validation_path)

    builder = FormSpecBuilder(form_config, validation_service)
    looked_up = forms.options(db.execute_read, form_config, instance["wf_def_id"])
    spec = builder.build_spec(
        form_data=form_data,
        user_roles=current_user.roles_for(instance["wf_def_id"]),
        current_status=instance["current_status"],
        instance_id=instance_id,
    )

    for field in spec.fields:
        if field.name in looked_up:
            field.options = looked_up[field.name]
    spec.can_cancel = not instance["completed_at"] and (
        instance["started_by"] == current_user.user_id or ADMIN_ROLE in current_user.roles
    )
    mine = actionable_tasks(db.execute_read, instance, current_user)
    # One person can hold several tasks in a case; show the one they opened.
    if task_id is not None:
        mine = [t for t in mine if t["task_id"] == task_id]
        if not mine:
            raise HTTPException(status_code=409, detail="That task is no longer open for you")
    if not mine:
        for field in spec.fields:
            field.disabled = True
        return spec

    task = mine[0]
    step = definition.load(instance["workflow_yaml"], instance["form_yaml"])["steps"][task["step"]]
    spec.task_id = task["task_id"]
    spec.step_title = step.get("title") or task["step"]
    spec.due_at = task["due_at"]
    if not agent_may_act(step, instance["started_by"], current_user):
        for field in spec.fields:
            field.disabled = True
        return spec  # no actions: a person has to
    principal = task["acting_for"]
    if principal is not current_user:
        spec.acting_for = principal.username
        roles = principal.roles_for(instance["wf_def_id"])
        allowed = forms.editable_names(builder, step, roles) - forms.computed(forms.fields_of(form_config))
        for field in spec.fields:
            field.disabled = field.name not in allowed
    # Hidden at this step: left off the page. This is layout, not secrecy.
    spec.fields = [f for f in spec.fields if f.name not in step.get("hidden", [])]
    for field in spec.fields:
        if not definition.editable(step, {field.name: True}):
            field.disabled = True
    titles = form_config.get("form", {}).get("actions", {})
    spec.actions = [
        {"key": key, "title": (titles.get(key) or {}).get("title") or key.replace("_", " ").capitalize()}
        for key in ["save", *step["actions"]]
    ]
    return spec
