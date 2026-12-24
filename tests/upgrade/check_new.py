"""Run by ``run.py`` under this version: the old case is intact and can go on."""

from __future__ import annotations

import json
import sys

from fastapi.testclient import TestClient

from approv.api.main import app


def sign_in(client, username: str, password: str) -> dict:
    login = client.post("/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def main(made: dict, username: str, password: str, starter_name: str, starter_password: str):
    """``username`` reads everything; ``starter_name`` made the cases."""
    with TestClient(app) as client:
        headers = sign_in(client, username, password)
        starter = sign_in(client, starter_name, starter_password)
        for case_id, before in made.items():
            case = client.get(f"/workflows/{case_id}", headers=headers)
            assert case.status_code == 200, case.text
            case = case.json()
            assert case["current_status"] == before["status"], (case["current_status"], before)
            for name, value in before["data"].items():
                assert case["form_data"].get(name) == value, (name, value, case["form_data"].get(name))
            assert case["audit_trail"], "history lost"
        verify = client.get("/admin/audit/verify", headers=headers)
        assert verify.status_code == 200 and verify.json()["ok"], verify.text
        # Both old cases still move, and a new one can be started.
        draft = list(made)[0]
        roles = [r["role_id"] for r in client.get("/admin/roles", headers=headers).json() if r["role_name"] != "ADMIN"]
        body = {"username": "colleague", "password": "a long password 2", "role_ids": roles}
        assert client.post("/admin/users", headers=headers, json=body).status_code == 200
        colleague = sign_in(client, "colleague", "a long password 2")
        # Whoever started it, or someone else with the role, can move it on.
        forms = [client.get(f"/forms/{draft}", headers=who).json() for who in (starter, colleague)]
        assert any(form.get("actions") for form in forms), forms
        cancelled = client.post(f"/workflows/{draft}/cancel", headers=starter)
        assert cancelled.status_code == 200, cancelled.text
        wf_def_id = client.get("/admin/workflow-definitions", headers=headers).json()[0]["wf_def_id"]
        new = client.post("/workflows/", headers=starter, json={"wf_def_id": wf_def_id})
        assert new.status_code == 200, new.text
        assert str(new.json()["instance_id"]) not in made
    print("OK")


if __name__ == "__main__":
    main(json.loads(sys.argv[1]), *sys.argv[2:6])
