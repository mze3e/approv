"""The workflows ApproV ships with."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

from approv.engine import current_version

ROOT = Path(__file__).resolve().parent
ORDER = ["purchase", "leave", "expense", "supplier", "it_access"]


@lru_cache(maxsize=1)
def all_templates() -> tuple[dict, ...]:
    found = []
    for key in ORDER:
        workflow = (ROOT / key / "workflow.yaml").read_text()
        config = yaml.safe_load(workflow)
        found.append({
            "key": key, "name": config["name"], "description": config["description"],
            "roles": config.get("roles") or {}, "workflow_yaml": workflow,
            "form_yaml": (ROOT / key / "form.yaml").read_text(),
        })
    return tuple(found)


def install(tx, template: dict, user_id: int | None = None) -> int:
    """Add the template as a workflow, with any role it names that is missing."""
    for role_name, description in template["roles"].items():
        if not tx.read_one("SELECT 1 FROM roles WHERE role_name = ?", (role_name,)):
            tx.insert("roles", {"role_name": role_name, "description": description})
    wf_def_id = tx.insert("workflow_definitions", {
        "name": template["name"], "description": template["description"],
        "workflow_yaml": template["workflow_yaml"], "form_yaml": template["form_yaml"],
    })
    current_version(tx, wf_def_id, user_id)
    return wf_def_id
