"""Regression tests for permission, audit and data defects."""

from __future__ import annotations

import logging

import pytest
from click.testing import CliRunner

from approv.cli import cli
from approv.db import Database, db_manager


@pytest.fixture
def people(api):
    return {
        name: api.login(user)
        for name, user in {
            "admin": "ADMIN_JONES",
            "analyst": "ANALYST_SMITH",
            "general": "GENERAL_KHAN",
            "president": "POTUS",
        }.items()
    }


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/admin/users"),
        ("post", "/admin/users"),
        ("put", "/admin/users/1"),
        ("get", "/admin/roles"),
        ("post", "/admin/roles"),
        ("get", "/admin/db/export"),
        ("post", "/admin/db/backup"),
        ("get", "/admin/workflow-definitions/1"),
        ("post", "/admin/workflow-definitions"),
        ("put", "/admin/workflow-definitions/1"),
        ("get", "/tasks/all"),
    ],
)
def test_admin_endpoints_refuse_other_users(api, people, method, path):
    response = api.client.request(method, path, headers=people["analyst"])
    assert response.status_code == 403, response.text


def test_removed_role_and_disabled_account_apply_at_once(api, people):
    admin = db_manager.execute_read_one("SELECT user_id FROM users WHERE username = 'ADMIN_JONES'")["user_id"]
    with db_manager.transaction() as tx:
        for row in tx.read("SELECT role_id FROM user_roles WHERE user_id = ?", (admin,)):
            tx.delete("user_roles", [admin, row["role_id"]])
    assert api.client.get("/admin/users", headers=people["admin"]).status_code == 403
    with db_manager.transaction() as tx:
        tx.update("users", admin, {"is_active": 0})
    assert api.client.get("/auth/me", headers=people["admin"]).status_code == 401


def test_approval_path_and_full_audit_trail(api, people):
    case = api.start(people["analyst"])
    pending = api.client.get("/tasks/pending", headers=people["general"]).json()
    assert [t["instance_id"] for t in pending] == [case]

    response = api.act(people["general"], case, "approve", general_confirmation=True, comments="ok")
    assert response.json()["current_status"] == "president", response.text
    response = api.act(people["president"], case, "approve", president_confirmation=True)
    assert response.json()["current_status"] == "stop", response.text

    audit = api.client.get(f"/workflows/{case}/audit", headers=people["admin"]).json()
    assert [(a["user"], a["action"]) for a in audit][2:5] == [
        ("GENERAL_KHAN", "Commented"),
        ("GENERAL_KHAN", "Decision made: proceed_to_president"),
        ("POTUS", "Decision made: proceed_to_nuclear_strike"),
    ]
    assert [a["status"] for a in audit][-1] == "stop"


def test_reject_does_not_move_the_case_forward(api, people):
    case = api.start(people["analyst"])
    response = api.act(people["general"], case, "reject", general_confirmation=True)
    body = response.json()
    assert body["current_status"] == "stop", response.text
    actions = [a["action"] for a in body["audit_trail"]]
    assert "Rejected" in actions
    assert not any("proceed" in a for a in actions)


def test_save_and_unticked_approve_stay_on_the_step(api, people):
    case = api.start(people["analyst"])
    for action, values in (("save", {"general_confirmation": True}), ("approve", {"general_confirmation": False})):
        response = api.act(people["general"], case, action, **values)
        assert response.json()["current_status"] == "general", response.text


def test_only_the_step_role_can_act(api, people):
    case = api.start(people["analyst"])
    assert api.act(people["analyst"], case, "approve", general_confirmation=True).status_code == 403
    assert api.act(people["president"], case, "approve", general_confirmation=True).status_code == 403
    assert api.act(people["general"], case, "launch").status_code == 409


def test_fields_the_user_cannot_edit_are_ignored(api, people):
    case = api.start(people["analyst"])
    response = api.act(people["general"], case, "approve", general_confirmation=True,
                       president_confirmation=True, status="stop", audit="x", extra="y")
    body = response.json()
    assert body["current_status"] == "president", response.text
    assert not body["form_data"].get("president_confirmation")
    assert "extra" not in body["form_data"]


def test_unrelated_users_cannot_see_a_case(api, people):
    case = api.start(people["general"])
    for path in (f"/workflows/{case}", f"/workflows/{case}/audit", f"/forms/{case}"):
        assert api.client.get(path, headers=people["analyst"]).status_code == 403
        assert api.client.get(path, headers=people["admin"]).status_code == 200


def test_viewer_who_cannot_act_gets_a_read_only_form(api, people):
    case = api.start(people["analyst"])
    spec = api.client.get(f"/forms/{case}", headers=people["analyst"]).json()
    assert spec["actions"] == []
    assert all(f["disabled"] for f in spec["fields"])


def test_definition_edit_does_not_strand_open_cases(api, people):
    case = api.start(people["analyst"])
    url = "/admin/workflow-definitions/1"
    source = api.client.get(url, headers=people["admin"]).json()["workflow_yaml"]
    broken = source.replace("  general:\n    class", "  general_v2:\n    class").replace(
        "on_reject: workflow_aborted", "on_reject: stop"
    )
    response = api.client.put(url, headers=people["admin"], json={"workflow_yaml": broken})
    assert response.status_code == 422 and "unknown step" in response.text, response.text
    response = api.client.put(url, headers=people["admin"], json={"workflow_yaml": "not: [valid"})
    assert response.status_code == 422
    assert api.act(people["general"], case, "approve", general_confirmation=True).status_code == 200


def test_last_admin_cannot_be_disabled(api, people):
    admin_id = api.client.get("/auth/me", headers=people["admin"]).json()["user_id"]
    response = api.client.put(f"/admin/users/{admin_id}", headers=people["admin"], json={"is_active": False})
    assert response.status_code == 409


def test_download_restores_into_a_new_folder(api, people, tmp_path, monkeypatch):
    case = api.start(people["analyst"])
    archive = tmp_path / "download.zip"
    archive.write_bytes(api.client.get("/admin/db/export", headers=people["admin"]).content)
    api.start(people["analyst"])

    restored = tmp_path / "restored"
    result = CliRunner().invoke(cli, ["restore", str(archive), "--data", str(restored)])
    assert result.exit_code == 0, result.output
    other = Database()
    other.open(restored)
    try:
        assert other.remote_url is None
        rows = other.execute_read("SELECT instance_id FROM workflow_instances")
        assert [r["instance_id"] for r in rows] == [case]
    finally:
        other.close()


def test_backup_now_needs_a_destination(api, people, tmp_path, monkeypatch):
    assert api.client.post("/admin/db/backup", headers=people["admin"]).status_code == 400
    monkeypatch.setenv("APPROV_BACKUP", str(tmp_path / "backups"))
    response = api.client.post("/admin/db/backup", headers=people["admin"])
    assert response.status_code == 200, response.text
    assert response.json()["copy"] == 1


def test_a_taken_username_is_a_conflict(api, people):
    body = {"username": "GENERAL_KHAN", "password": "long-enough"}
    response = api.client.post("/admin/users", headers=people["admin"], json=body)
    assert response.status_code == 409, response.text


def test_first_run_has_no_account_until_setup(fresh_app, caplog):
    with caplog.at_level(logging.WARNING), fresh_app() as client:
        assert not db_manager.execute_read("SELECT 1 FROM users")
        assert client.get("/setup").json()["needed"] is True
        code = next(
            r.getMessage().split("Setup code: ")[1]
            for r in caplog.records if "Setup code: " in r.getMessage()
        )
        body = {"code": code, "organisation": "Acme", "username": "boss", "password": "long-enough"}
        assert client.post("/setup", json={**body, "code": "guess"}).status_code == 403
        assert client.post("/setup", json={**body, "password": "short"}).status_code == 422
        assert client.post("/setup", json=body).status_code == 200
        assert client.post("/setup", json=body).status_code == 409
        assert client.get("/setup").json() == {"needed": False, "organisation": "Acme", "storage": None}
        login = client.post("/auth/login", json={"username": "boss", "password": "long-enough"})
        assert login.status_code == 200
        assert login.json()["user"]["roles"] == ["ADMIN"]


def test_tokens_signed_with_the_old_default_key_are_refused(api):
    from jose import jwt

    forged = jwt.encode({"sub": "1", "username": "ADMIN_JONES", "roles": ["ADMIN"]},
                        "dev-secret-key-change-in-production", algorithm="HS256")
    response = api.client.get("/admin/users", headers={"Authorization": f"Bearer {forged}"})
    assert response.status_code == 401
