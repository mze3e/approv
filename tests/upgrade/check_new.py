"""Run by ``run.py`` under this version: the old case is intact and can go on."""

from __future__ import annotations

import json
import os
import sys

from fastapi.testclient import TestClient

from approv.api.main import app
from seed_old import answers


def sign_in(client, username: str, password: str) -> dict:
    login = client.post("/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _move_on(client, case_id: str, people: list):
    """One of ``people`` takes the case on; who may tick what differs from step to step."""
    before = client.get(f"/workflows/{case_id}", headers=people[0]).json()["current_status"]
    tried = []
    for who in people:
        form = client.get(f"/forms/{case_id}", headers=who).json()
        ways = [a["key"] for a in form.get("actions", []) if a["key"] not in ("save", "reject", "send_back")]
        if not ways:
            continue
        body = {"action": ways[0], "field_values": answers(form)}
        done = client.post(f"/workflows/{case_id}/action", headers=who, json=body)
        assert done.status_code == 200, done.text
        if done.json()["current_status"] != before:
            return
        tried.append(body)
    raise AssertionError(f"case {case_id} cannot go on from {before}: {tried}")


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
        # Each old case moves on, taken by whoever started it or someone with the role.
        for case_id in made:
            try:
                _move_on(client, case_id, [starter, colleague])
            except AssertionError:
                if not os.environ.get("UPGRADE_MAY_PASS_ON"):
                    raise
                # A step with no role is the starter's. An administrator passes it to who can finish it.
                task = next(t for t in client.get("/tasks/open", headers=headers).json()
                            if str(t["instance_id"]) == case_id)
                person = next(p for p in client.get("/tasks/people", headers=headers).json()
                              if p["username"] == "colleague")
                given = client.post(f"/tasks/{task['task_id']}/reassign", headers=headers,
                                    json={"user_id": person["user_id"]})
                assert given.status_code == 200, given.text
                _move_on(client, case_id, [colleague])
        wf_def_id = client.get("/admin/workflow-definitions", headers=headers).json()[0]["wf_def_id"]
        new = client.post("/workflows/", headers=starter, json={"wf_def_id": wf_def_id})
        assert new.status_code == 200, new.text
        assert str(new.json()["instance_id"]) not in made
    print("OK")


if __name__ == "__main__":
    main(json.loads(sys.argv[1]), *sys.argv[2:6])
