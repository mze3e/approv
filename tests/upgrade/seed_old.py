"""Run by ``run.py`` under an earlier version of ApproV: make a case with it.

Prints what was made, as JSON. It only uses the HTTP API, which every version has.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from fastapi.testclient import TestClient  # noqa: E402

SAMPLE = {"number_input": 5, "checkbox": True, "date_input": "2026-03-03", "multiselect": []}


def value(field: dict):
    if field.get("options"):
        return [field["options"][0]] if field["type"] == "multiselect" else field["options"][0]
    if field["type"] == "data_editor":
        columns = field.get("columns") or {}
        return [{key: 1 if str(column).find("number") >= 0 else "x" for key, column in columns.items()}]
    return SAMPLE.get(field["type"], "made before the upgrade")


def main(module: str, username: str, password: str):
    app = importlib.import_module(module).app
    with TestClient(app) as client:
        login = client.post("/auth/login", json={"username": username, "password": password})
        login.raise_for_status()
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        made = []
        for _ in range(2):  # one left as a draft, one sent on
            definitions = client.get("/admin/workflow-definitions", headers=headers)
            wf_def_id = definitions.json()[0]["wf_def_id"] if definitions.status_code == 200 else 1
            response = client.post("/workflows/", headers=headers, json={"wf_def_id": wf_def_id})
            response.raise_for_status()
            made.append(response.json()["instance_id"])
        form = client.get(f"/forms/{made[1]}", headers=headers)
        form.raise_for_status()
        fields = {f["name"]: value(f) for f in form.json()["fields"] if f.get("required") and not f.get("disabled")}
        actions = [a["key"] for a in form.json()["actions"] if a["key"] != "save"]
        response = client.post(
            f"/workflows/{made[1]}/action", headers=headers, json={"action": actions[0], "field_values": fields}
        )
        response.raise_for_status()
        cases = {i: client.get(f"/workflows/{i}", headers=headers).json() for i in made}
        print("MADE " + json.dumps({
            str(i): {"status": c["current_status"], "data": c["form_data"]} for i, c in cases.items()
        }))


if __name__ == "__main__":
    main(*sys.argv[1:4])
