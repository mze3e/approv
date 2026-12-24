"""Form specification endpoint - the key thin-client endpoint."""

from __future__ import annotations

import json

import yaml
from fastapi import APIRouter, Depends, HTTPException

from approv.api.dependencies import get_current_user, get_db
from approv import settings
from approv.access import can_act_on_instance, can_view
from approv.db import Database
from approv.form_spec import FormSpecBuilder
from approv.models import FormSpec, UserContext
from approv.validation import ValidationService

router = APIRouter()


@router.get("/{instance_id}", response_model=FormSpec)
def get_form_spec(
    instance_id: int,
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    """
    Returns the complete form specification for a workflow instance.
    Includes field types, current values, disabled flags, validation rules, and available actions.
    This is everything the Streamlit client needs to render the form.
    """
    instance = db.execute_read_one(
        """SELECT wi.*, wd.form_yaml, wd.workflow_yaml
           FROM workflow_instances wi
           JOIN workflow_definitions wd ON wi.wf_def_id = wd.wf_def_id
           WHERE wi.instance_id = ?""",
        (instance_id,),
    )
    if not instance:
        raise HTTPException(status_code=404, detail="Workflow instance not found")

    workflow_config = yaml.safe_load(instance["workflow_yaml"])
    if not can_view(db, workflow_config, instance, current_user):
        raise HTTPException(status_code=403, detail="You do not have access to this workflow")

    form_config = yaml.safe_load(instance["form_yaml"])
    form_data = json.loads(instance["form_data"])

    # Load validation service
    validation_path = settings.validation_rules_path()
    validation_service = None
    if validation_path.exists():
        validation_service = ValidationService(config_path=validation_path)

    builder = FormSpecBuilder(form_config, validation_service)
    spec = builder.build_spec(
        form_data=form_data,
        user_roles=current_user.roles_for(instance["wf_def_id"]),
        current_status=instance["current_status"],
        instance_id=instance_id,
    )

    if not can_act_on_instance(workflow_config, instance, current_user):
        spec.actions = []
        for field in spec.fields:
            field.disabled = True

    return spec
