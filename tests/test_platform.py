"""Setup, storage, the sample workflow and the import from earlier versions."""

from __future__ import annotations

import logging
import sqlite3

import pytest
from click.testing import CliRunner
from flashduck import replica

from approv.api.routers import setup_router
from approv.cli import cli, local_url
from approv.db import Database, db_manager
from approv.migrate import import_sqlite, read_sqlite
from approv.passwords import hash_password
from approv.expr import evaluate


def setup(client, caplog, **extra):
    code = next(
        r.getMessage().split("Setup code: ")[1]
        for r in caplog.records if "Setup code: " in r.getMessage()
    )
    body = {"code": code, "organisation": "Acme", "username": "admin", "password": "admin-password"}
    return client.post("/setup", json={**body, **extra})


def login(client, username, password):
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.parametrize("amount,needs_finance", [(200, False), (5000, True)])
def test_new_install_completes_the_sample_approval(fresh_app, caplog, amount, needs_finance):
    with caplog.at_level(logging.WARNING), fresh_app(config=None) as client:
        assert setup(client, caplog).status_code == 200
        admin = login(client, "admin", "admin-password")
        roles = {r["role_name"]: r["role_id"] for r in client.get("/admin/roles", headers=admin).json()}
        people = {}
        for name, role in (("requester", None), ("manager", "APPROVER"), ("finance", "FINANCE")):
            body = {"username": name, "password": "password-1", "role_ids": [roles[role]] if role else []}
            assert client.post("/admin/users", headers=admin, json=body).status_code == 200
            people[name] = login(client, name, "password-1")

        definition = client.get("/admin/workflow-definitions", headers=people["requester"]).json()[0]
        assert definition["name"] == "Purchase request"
        case = client.post(
            "/workflows/", headers=people["requester"], json={"wf_def_id": definition["wf_def_id"]}
        ).json()["instance_id"]

        def act(who, action, **values):
            response = client.post(f"/workflows/{case}/action", headers=people[who],
                                   json={"action": action, "field_values": values})
            assert response.status_code == 200, response.text
            return response.json()["current_status"]

        assert act("requester", "save", item="Laptop", amount=amount) == "request"
        assert act("requester", "submit", item="Laptop", amount=amount) == "manager"
        response = client.post(f"/workflows/{case}/action", headers=people["manager"],
                               json={"action": "submit", "field_values": {}})
        assert response.status_code == 409  # only the step's own actions
        status = act("manager", "approve")
        if needs_finance:
            assert status == "finance"
            status = act("finance", "approve")
        assert status == "stop"


def test_data_and_setup_survive_a_restart(fresh_app, caplog):
    with caplog.at_level(logging.WARNING), fresh_app() as client:
        assert setup(client, caplog).status_code == 200
        headers = login(client, "admin", "admin-password")
    with fresh_app() as client:
        assert client.get("/setup").json()["needed"] is False
        assert client.get("/auth/me", headers=headers).status_code == 200


def test_setup_storage_is_a_copy_that_can_be_restored(fresh_app, caplog, tmp_path):
    remote = str(tmp_path / "remote")
    with caplog.at_level(logging.WARNING), fresh_app() as client:
        assert setup(client, caplog, storage=remote).status_code == 200
        headers = login(client, "admin", "admin-password")
        started = client.post("/workflows/", headers=headers, json={"wf_def_id": 1})
        assert started.status_code == 200, started.text

    restored = tmp_path / "other-machine"
    result = CliRunner().invoke(cli, ["restore", remote, "--data", str(restored), "--remote", remote])
    assert result.exit_code == 0, result.output
    other = Database()
    other.open(restored)
    try:
        assert other.remote_url == remote
        assert other.execute_read("SELECT instance_id FROM workflow_instances") == [{"instance_id": 1}]
    finally:
        other.close()


def test_setup_refuses_storage_that_already_holds_data(fresh_app, caplog, tmp_path):
    taken = tmp_path / "taken"
    (taken / "manifests").mkdir(parents=True)
    (taken / "manifests" / "00000000000000000001.json").write_text("{}")
    with caplog.at_level(logging.WARNING), fresh_app() as client:
        response = setup(client, caplog, storage=str(taken))
        assert response.status_code == 422, response.text
        assert client.get("/setup").json()["needed"] is True


# The schema of ApproV 1.x.
OLD_SCHEMA = """
CREATE TABLE users (user_id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, email TEXT,
    phone TEXT, password_hash TEXT NOT NULL, is_active INTEGER DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now')), updated_at TEXT DEFAULT (datetime('now')));
CREATE TABLE roles (role_id INTEGER PRIMARY KEY AUTOINCREMENT, role_name TEXT NOT NULL UNIQUE,
    description TEXT, is_active INTEGER DEFAULT 1, created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE user_roles (user_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
    assigned_at TEXT DEFAULT (datetime('now')), PRIMARY KEY (user_id, role_id));
CREATE TABLE permissions (permission_id INTEGER PRIMARY KEY AUTOINCREMENT,
    permission_name TEXT NOT NULL UNIQUE, description TEXT);
CREATE TABLE role_permissions (role_id INTEGER NOT NULL, permission_id INTEGER NOT NULL,
    PRIMARY KEY (role_id, permission_id));
CREATE TABLE workflow_definitions (wf_def_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
    description TEXT, workflow_yaml TEXT NOT NULL, form_yaml TEXT NOT NULL, seed_data_json TEXT,
    is_active INTEGER DEFAULT 1, created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')));
CREATE TABLE workflow_instances (instance_id INTEGER PRIMARY KEY AUTOINCREMENT, wf_def_id INTEGER NOT NULL,
    current_status TEXT NOT NULL DEFAULT 'start', form_data TEXT NOT NULL, started_by INTEGER NOT NULL,
    assigned_role TEXT, created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')), completed_at TEXT);
CREATE TABLE audit_trail (audit_id INTEGER PRIMARY KEY AUTOINCREMENT, instance_id INTEGER NOT NULL,
    status TEXT NOT NULL, action TEXT NOT NULL, description TEXT, user_id INTEGER, role_name TEXT,
    created_at TEXT DEFAULT (datetime('now')));
"""


def old_database(path, admin_active=1, role_active=1):
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_SCHEMA)
        conn.execute("INSERT INTO users (user_id, username, password_hash, is_active) VALUES (7, 'ann', ?, ?)",
                     (hash_password("ann-password"), admin_active))
        conn.execute("INSERT INTO roles (role_id, role_name, is_active) VALUES (3, 'ADMIN', ?)", (role_active,))
        conn.execute("INSERT INTO user_roles (user_id, role_id) VALUES (7, 3)")
        conn.execute("INSERT INTO workflow_definitions (wf_def_id, name, workflow_yaml, form_yaml) "
                     "VALUES (4, 'Old flow', 'workflow: {}', 'form: {}')")
        conn.execute("INSERT INTO workflow_instances (instance_id, wf_def_id, current_status, form_data, "
                     "started_by, completed_at) VALUES (12, 4, 'stop', '{}', 7, '2025-01-02 03:04:05')")
        conn.execute("INSERT INTO audit_trail (audit_id, instance_id, status, action, user_id, created_at) "
                     "VALUES (30, 12, 'start', 'Workflow Initiated', 7, '2025-01-02 03:04:05')")
    conn.close()
    return path


def test_import_keeps_ids_times_and_passwords(fresh_app, tmp_path, monkeypatch):
    old = old_database(tmp_path / "approv.db")
    app = fresh_app()
    result = CliRunner().invoke(cli, ["import-sqlite", str(old)])
    assert result.exit_code == 0, result.output
    with app as client:
        assert client.get("/setup").json()["needed"] is False
        headers = login(client, "ann", "ann-password")
        case = client.get("/workflows/12", headers=headers).json()
        assert case["completed_at"] == "2025-01-02 03:04:05"
        assert case["audit_trail"][0]["user"] == "ann"
        created = client.post("/admin/users", headers=headers,
                              json={"username": "new", "password": "password-1"})
        assert created.json()["user_id"] == 8  # numbering carries on


def test_import_refuses_a_store_in_use(api, tmp_path):
    old = old_database(tmp_path / "approv.db")
    with pytest.raises(ValueError, match="already has users"):
        import_sqlite(db_manager, old)


@pytest.mark.parametrize("settings", [{"admin_active": 0}, {"role_active": 0}])
def test_import_refuses_a_database_without_an_active_admin(tmp_path, settings):
    old = old_database(tmp_path / "approv.db", **settings)
    result = CliRunner().invoke(cli, ["import-sqlite", str(old), "--data", str(tmp_path / "data")])
    assert result.exit_code == 1 and "no active administrator" in result.output
    assert not (tmp_path / "data").exists()


def test_import_refuses_a_file_that_is_not_a_database(tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"junk" * 1000)
    result = CliRunner().invoke(cli, ["import-sqlite", str(junk), "--data", str(tmp_path / "data")])
    assert result.exit_code == 1, result.output


def test_sql_command_reads_the_data(api):
    result = CliRunner().invoke(cli, ["sql", "SELECT username FROM users WHERE username = 'POTUS'"])
    assert result.exit_code == 0 and "POTUS" in result.output, result.output


def test_unreachable_storage_leaves_the_app_usable(fresh_app, caplog, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("upload refused")

    with caplog.at_level(logging.WARNING), fresh_app() as client:
        with monkeypatch.context() as patch:
            patch.setattr(replica.Publisher, "publish", fail)
            response = setup(client, caplog, storage=str(tmp_path / "remote"))
        assert response.status_code == 422, response.text
        assert client.get("/setup").json() == {"needed": True, "organisation": None, "storage": None}
        assert setup(client, caplog).status_code == 200


def test_a_save_not_yet_copied_is_reported_until_it_is(fresh_app, caplog, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("upload refused")

    with caplog.at_level(logging.WARNING), fresh_app() as client:
        assert setup(client, caplog, storage=str(tmp_path / "remote")).status_code == 200
        headers = login(client, "admin", "admin-password")
        with monkeypatch.context() as patch:
            patch.setattr(replica.Publisher, "publish", fail)
            response = client.post("/workflows/", headers=headers, json={"wf_def_id": 1})
            assert response.status_code == 503, response.text
            assert client.get("/health").json()["unconfirmed"] is True
        db_manager.flush()
        assert client.get("/health").json()["unconfirmed"] is False


def test_a_request_that_lost_the_setup_race_changes_nothing(fresh_app, caplog, tmp_path, monkeypatch):
    with caplog.at_level(logging.WARNING), fresh_app() as client:
        assert setup(client, caplog).status_code == 200
        client.app.state.setup_code = "again"
        answers = iter([False, True])  # passed the first check, then someone else finished
        monkeypatch.setattr(setup_router, "has_users", lambda db: next(answers))
        body = {"code": "again", "organisation": "B", "username": "b", "password": "password-b",
                "storage": str(tmp_path / "other")}
        assert client.post("/setup", json=body).status_code == 409
        assert db_manager.remote_url is None


def test_shipped_demo_users_can_sign_in(fresh_app, monkeypatch):
    app = fresh_app(config=None)
    monkeypatch.setenv("APPROV_SEED_DEMO", "1")
    with app as client:
        for name in ("admin", "requester", "manager", "finance"):
            login(client, name, name)


def test_import_handles_uri_characters_in_the_file_name(tmp_path):
    old = old_database(tmp_path / "approv#1?.db")
    assert len(read_sqlite(old)["users"]) == 1


@pytest.mark.parametrize("host,url", [
    ("127.0.0.1", "http://127.0.0.1:8000"), ("0.0.0.0", "http://127.0.0.1:8000"),
    ("::", "http://[::1]:8000"), ("::1", "http://[::1]:8000"),
])
def test_api_address_for_each_listen_address(host, url):
    assert local_url(host, 8000) == url


def test_missing_value_still_matches_a_list_holding_null():
    assert evaluate("x in [None, 'pending']", {})
    assert not evaluate("x > 1", {})


def test_a_retry_that_outlives_shutdown_does_nothing():
    from approv.api.main import flush
    from approv.db import Database

    flush(Database())  # a closed database: no error
