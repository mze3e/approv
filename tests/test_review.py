"""Regression tests for defects found in review."""

from __future__ import annotations

import sqlite3
import threading
import time

import bcrypt
import pytest
import yaml
from fastapi import HTTPException

from api import auth
from api.routers.admin_router import _check_definition
from approv.access import can_act
from approv.db import db_manager
from approv.engine import WorkflowEngine
from approv.passwords import verify_password
from approv.steps import RESTCall

URL = "/admin/workflow-definitions/1"


@pytest.fixture
def admin(api):
    return api.login("ADMIN_JONES")


@pytest.fixture
def general(api):
    return api.login("GENERAL_KHAN")


def definition(api, admin):
    return api.client.get(URL, headers=admin).json()["workflow_yaml"]


def test_secret_is_never_read_half_written(tmp_path, monkeypatch):
    monkeypatch.delenv("APPROV_SECRET_KEY", raising=False)
    monkeypatch.setattr(db_manager, "db_path", str(tmp_path / "a.db"))

    def slow_token(n):
        time.sleep(0.2)
        return "k" * (2 * n)

    monkeypatch.setattr(auth.secrets, "token_hex", slow_token)
    keys, errors = [], []

    def read():
        try:
            keys.append(auth.secret_key())
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=read) for _ in range(3)]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    for thread in threads:
        thread.join()
    assert errors == [] and len(set(keys)) == 1


def test_password_limit_is_described_in_bytes(api, admin):
    response = api.client.post("/admin/users", headers=admin,
                               json={"username": "x", "password": "€" * 40})
    assert response.status_code == 422 and "bytes" in response.json()["detail"]


@pytest.mark.parametrize("line", ["on_reject: [stop]", "role: 7"])
def test_badly_typed_step_settings_are_refused(api, admin, line):
    source = definition(api, admin)
    old = "on_reject: workflow_aborted" if line.startswith("on_reject") else "role: ['GENERAL_USER']"
    assert old in source
    response = api.client.put(URL, headers=admin, json={"workflow_yaml": source.replace(old, line, 1)})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("broken", ["role: 7", "[not yaml"])
def test_one_bad_stored_definition_does_not_hide_other_tasks(api, admin, general, broken):
    good = api.start(general)
    source = definition(api, admin)
    bad = source.replace("role: ['GENERAL_USER']", broken, 1) if broken.startswith("role") else broken
    other = db_manager.execute_write(
        "INSERT INTO workflow_definitions (name, workflow_yaml, form_yaml) VALUES ('bad', ?, 'form: {}')", (bad,))
    db_manager.execute_write(
        "INSERT INTO workflow_instances (wf_def_id, current_status, form_data, started_by) "
        "VALUES (?, 'general', '{}', 1)", (other,))
    response = api.client.get("/tasks/pending", headers=general)
    assert response.status_code == 200, response.text
    assert [t["instance_id"] for t in response.json()] == [good]


def test_action_loaded_before_a_definition_edit_does_not_commit(api, admin, general, monkeypatch):
    case = api.start(general)
    real = WorkflowEngine.process_action

    def edit_then_process(self, *args, **kwargs):
        db_manager.execute_write("UPDATE workflow_definitions SET workflow_yaml = workflow_yaml || '\n# edit'")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(WorkflowEngine, "process_action", edit_then_process)
    assert api.act(general, case, "approve", general_confirmation=True).status_code == 409


def test_concurrent_actions_never_discard_work_already_run(api, general, monkeypatch):
    case = api.start(general)
    real = WorkflowEngine.process_action

    def slow(self, *args, **kwargs):
        state = real(self, *args, **kwargs)
        time.sleep(0.3)  # stands for an external call that already happened
        return state

    monkeypatch.setattr(WorkflowEngine, "process_action", slow)
    responses = []

    def act(action):
        responses.append(api.act(general, case, action, general_confirmation=True))

    threads = [threading.Thread(target=act, args=(a,)) for a in ("approve", "save")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not any("changed while you were working" in r.text for r in responses)
    assert any(r.status_code == 200 for r in responses)


def test_failed_role_change_keeps_the_old_roles(api, admin):
    me = api.client.get("/auth/me", headers=admin).json()
    roles = api.client.get("/admin/roles", headers=admin).json()
    admin_role = next(r["role_id"] for r in roles if r["role_name"] == "ADMIN")
    response = api.client.put(f"/admin/users/{me['user_id']}", headers=admin,
                              json={"role_ids": [9999, admin_role]})
    assert response.status_code == 422, response.text
    assert api.client.get("/admin/users", headers=admin).status_code == 200


def test_new_user_with_unknown_role_is_not_created(api, admin):
    response = api.client.post("/admin/users", headers=admin,
                               json={"username": "x", "password": "long-enough", "role_ids": [9999]})
    assert response.status_code == 422, response.text
    assert not db_manager.execute_read("SELECT 1 FROM users WHERE username = 'x'")


def test_snapshot_without_an_admin_is_refused(api, admin, tmp_path):
    import sqlite3

    path = tmp_path / "noadmin.db"
    path.write_bytes(api.client.get("/admin/db/export", headers=admin).content)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM user_roles")
    conn.close()
    response = api.client.post("/admin/db/import", headers=admin, files={"file": ("x.db", path.read_bytes())})
    assert response.status_code == 422, response.text
    assert api.client.get("/admin/users", headers=admin).status_code == 200


def test_unusable_configured_admin_password_stops_startup(fresh_app, monkeypatch):
    app = fresh_app()
    monkeypatch.setenv("APPROV_ADMIN_PASSWORD", "x" * 73)
    with pytest.raises(ValueError, match="APPROV_ADMIN_PASSWORD"):
        with app:
            pass
    assert not db_manager.execute_read("SELECT 1 FROM users")


def test_long_password_hashed_by_an_earlier_version_still_works():
    old = bcrypt.hashpw(b"x" * 72, bcrypt.gensalt()).decode()  # what bcrypt 4 stored for 73+
    assert verify_password("x" * 80, old)
    assert not verify_password("y" * 80, old)


def run_reject(step):
    engine = WorkflowEngine(
        {"workflow": {"review": {"require_user_action": True, "role": ["R"], **step},
                      "back": {"class": "Simple", "require_user_action": True},
                      "next": {"class": "Simple", "require_user_action": True}}},
        {"form": {"actions": {"reject": {}}}}, {}, [], "review")
    engine.process_action(["R"], "u", False, {}, "reject")
    return engine.current_status


def predicate(attribute, value):
    return {"attribute": attribute, "operator": "Equal", "value": value}


@pytest.mark.parametrize("cls", ["MultiChoice", "MutexChoice"])
def test_reject_follows_a_grouped_condition(cls):
    step = {"class": cls, "outputs": ["next"], "default_output": "next",
            "condition_groups": {"no": {"conditions": [predicate("action", "reject")], "next_status": "back"}}}
    assert run_reject(step) == "back"


@pytest.mark.parametrize("step", [
    {"class": "ExclusiveChoice", "conditions": {
        "ok": {**predicate("action", "approve"), "next_status": "back"}, "default": "next"}},
    {"class": "MultiChoice", "outputs": ["next"], "default_output": "next",
     "condition_groups": {"no": {"next_status": "back", "conditions": [
         predicate("action", "reject"), predicate("flag", True)]}}},
])
def test_reject_is_refused_when_no_reject_branch_would_run(step):
    with pytest.raises(ValueError, match="no reject path"):
        run_reject(step)


@pytest.mark.parametrize("status", [200, 500])
def test_audit_text_has_no_url_or_error_detail(monkeypatch, status):
    import httpx

    def request(method, url, **kwargs):
        return httpx.Response(status, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", request)
    _, text = RESTCall({"url": "http://host.invalid/hook?token=s3cret", "outputs": ["next"]}).process({})
    assert "s3cret" not in text and "host.invalid" not in text


def test_admin_page_uses_current_roles():
    from pathlib import Path

    from streamlit.testing.v1 import AppTest

    class Client:
        def get_me(self):
            return {"roles": ["ADMIN"]}

        def __getattr__(self, name):
            return lambda *args, **kwargs: []

    pages = sorted((Path(__file__).resolve().parents[1] / "client" / "pages").glob("*Admin.py"))
    assert len(pages) == 2
    for page in pages:
        app = AppTest.from_file(str(page), default_timeout=60)
        app.session_state["token"] = "t"
        app.session_state["user"] = {"roles": []}
        app.session_state["api_client"] = Client()
        app.run()
        assert [w.value for w in app.warning] == []


def test_mutex_reject_is_refused_when_something_else_matched():
    step = {"class": "MutexChoice", "outputs": ["next"], "default_output": "next",
            "condition_groups": {"go": {"next_status": "back", "conditions": [
                predicate("action", "reject"), predicate("flag", None)]}}}
    with pytest.raises(ValueError, match="no reject path"):
        run_reject(step)


@pytest.mark.parametrize("role", [False, 0, "", {}])
def test_empty_but_wrong_role_values_are_refused(role):
    definition = yaml.safe_dump({"workflow": {"start": {"class": "Simple", "role": role}}})
    with pytest.raises(HTTPException):
        _check_definition(definition, None)
    assert not can_act({"role": role}, [], True)


def test_snapshot_with_only_an_inactive_admin_role_is_refused(api, tmp_path):
    db = db_manager
    db.execute_write("UPDATE roles SET is_active = 0 WHERE role_name = 'ADMIN'")
    snapshot = tmp_path / "snapshot.db"
    source, target = db.get_connection(), sqlite3.connect(snapshot)
    source.backup(target)
    source.close()
    target.close()
    db.execute_write("UPDATE roles SET is_active = 1 WHERE role_name = 'ADMIN'")
    with pytest.raises(ValueError, match="no active administrator"):
        db._load_from_file(str(snapshot))
    assert db.execute_read("SELECT is_active FROM roles WHERE role_name = 'ADMIN'")[0]["is_active"]
