"""Single sign-on, per-workflow roles, self-approval, the audit chain and every endpoint."""

from __future__ import annotations

import logging
import time

import pytest
from click.testing import CliRunner

from approv.api.main import app
from approv.cli import cli
from approv.db import Database, _create_tables, db_manager
from tests.conftest import Api, _start_app
from tests.fake_idp import CLIENT_ID, FakeProvider, make_key


@pytest.fixture(scope="module")
def provider():
    server = FakeProvider()
    yield server
    server.close()


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    """The sample workflow ApproV ships with, and its demo users."""
    with _start_app(tmp_path, monkeypatch, demo=True, config=None) as client:
        yield Api(client)


@pytest.fixture
def sso(shipped, provider, monkeypatch):
    monkeypatch.setenv("APPROV_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("APPROV_OIDC_METADATA_URL", provider.metadata_url)
    provider.user = {"oid": "u-1", "preferred_username": "dana@example.com", "roles": ["APPROVER"]}
    return shipped


def sign_in(api, provider, **claims):
    return api.client.post("/auth/sso", json={"id_token": provider.token(**claims)})


def bearer(response):
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def role_ids(api, admin):
    return {r["role_name"]: r["role_id"] for r in api.client.get("/admin/roles", headers=admin).json()}


def submitted_case(api, amount=10, wf_def_id=1):
    requester = api.login("requester")
    response = api.client.post("/workflows/", headers=requester, json={"wf_def_id": wf_def_id})
    case = response.json()["instance_id"]
    assert api.act(requester, case, "submit", item="x", amount=amount).status_code == 200
    return case


def second_workflow(api, admin):
    definition = api.client.get("/admin/workflow-definitions/1", headers=admin).json()
    body = {"name": "Other", "workflow_yaml": definition["workflow_yaml"], "form_yaml": definition["form_yaml"]}
    return api.client.post("/admin/workflow-definitions", headers=admin, json=body).json()["wf_def_id"]


# --- Single sign-on ---


def test_provider_roles_apply_and_are_removed_at_next_sign_in(sso, provider):
    case = submitted_case(sso)
    headers = bearer(sign_in(sso, provider))
    assert sso.client.get("/auth/me", headers=headers).json()["roles"] == ["APPROVER"]
    assert sso.client.get(f"/workflows/{case}", headers=headers).status_code == 200

    again = bearer(sign_in(sso, provider, roles=[]))
    assert sso.client.get(f"/workflows/{case}", headers=again).status_code == 403
    # The earlier token loses the access too: roles are read on every request.
    assert sso.client.get(f"/workflows/{case}", headers=headers).status_code == 403
    assert sign_in(sso, provider).json()["user"]["roles"] == ["APPROVER"]


def test_mapping_limits_a_provider_role_to_one_workflow(sso, provider):
    admin = sso.login("admin")
    other = second_workflow(sso, admin)
    body = {"value": "Buyer.Approve", "role_id": role_ids(sso, admin)["APPROVER"], "wf_def_id": other}
    assert sso.client.post("/admin/role-mappings", headers=admin, json=body).status_code == 200
    assert sso.client.post("/admin/role-mappings", headers=admin, json=body).status_code == 409
    first, second = submitted_case(sso), submitted_case(sso, wf_def_id=other)

    headers = bearer(sign_in(sso, provider, roles=["Buyer.Approve"]))
    assert [t["instance_id"] for t in sso.client.get("/tasks/pending", headers=headers).json()] == [second]
    assert sso.act(headers, first, "approve").status_code == 403
    assert sso.act(headers, second, "approve").json()["current_status"] == "stop"


@pytest.mark.parametrize("claims", [
    {"aud": "another-app"}, {"iss": "https://evil.example"}, {"exp": int(time.time()) - 10},
    {"exp": None}, {"aud": None},
])
def test_bad_tokens_are_refused(sso, provider, claims):
    assert sign_in(sso, provider, **claims).status_code == 401


def test_tokens_from_another_key_are_refused(sso, provider):
    pem, jwk = make_key()
    for kid in (jwk["kid"], provider.jwk["kid"]):
        token = provider.token(pem=pem, kid=kid)
        assert sso.client.post("/auth/sso", json={"id_token": token}).status_code == 401
    assert sso.client.post("/auth/sso", json={"id_token": "junk"}).status_code == 401


def test_no_sign_in_when_sso_is_not_configured(shipped, provider):
    assert shipped.client.get("/auth/config").json() == {"sso": False}
    assert sign_in(shipped, provider).status_code == 401


def test_a_provider_name_cannot_take_over_a_local_account(sso, provider):
    response = sign_in(sso, provider, preferred_username="admin", roles=[])
    assert response.json()["user"]["username"] == "admin (2)"
    assert response.json()["user"]["roles"] == []
    # The same person is recognised by id next time, whatever they are called.
    later = sign_in(sso, provider, preferred_username="renamed", roles=[])
    assert later.json()["user"]["user_id"] == response.json()["user"]["user_id"]


def test_provider_accounts_are_managed_at_the_provider(sso, provider):
    user = sign_in(sso, provider).json()["user"]
    admin = sso.login("admin")
    url = f"/admin/users/{user['user_id']}"
    ids = role_ids(sso, admin)
    assert sso.client.put(url, headers=admin, json={"role_ids": [ids["ADMIN"]]}).status_code == 409
    assert sso.client.put(url, headers=admin, json={"password": "long-enough"}).status_code == 409
    scoped = {"assignments": [{"role_id": ids["FINANCE"], "wf_def_id": 1}]}
    assert sso.client.put(f"{url}/workflow-roles", headers=admin, json=scoped).status_code == 409
    password = sso.client.post("/auth/login", json={"username": user["username"], "password": "x"})
    assert password.status_code == 401
    assert sso.client.put(url, headers=admin, json={"is_active": False}).status_code == 200
    assert sign_in(sso, provider).status_code == 403


def test_a_provider_admin_does_not_replace_the_local_one(sso, provider):
    assert sign_in(sso, provider, roles=["ADMIN"]).status_code == 200
    admin = sso.login("admin")
    me = sso.client.get("/auth/me", headers=admin).json()
    response = sso.client.put(f"/admin/users/{me['user_id']}", headers=admin, json={"is_active": False})
    assert response.status_code == 409


def test_nobody_signs_in_before_setup(fresh_app, provider, monkeypatch):
    monkeypatch.setenv("APPROV_OIDC_CLIENT_ID", CLIENT_ID)
    app_client = fresh_app()
    monkeypatch.setenv("APPROV_OIDC_METADATA_URL", provider.metadata_url)
    with app_client as client:
        response = client.post("/auth/sso", json={"id_token": provider.token()})
        assert response.status_code == 409, response.text


# --- Roles for one workflow, and self-approval ---


def test_a_role_for_one_workflow_counts_only_there(shipped):
    admin = shipped.login("admin")
    other = second_workflow(shipped, admin)
    ids = role_ids(shipped, admin)
    users = {u["username"]: u["user_id"] for u in shipped.client.get("/admin/users", headers=admin).json()}
    url = f"/admin/users/{users['finance']}/workflow-roles"
    refused = {"assignments": [{"role_id": ids["ADMIN"], "wf_def_id": other}]}
    assert shipped.client.put(url, headers=admin, json=refused).status_code == 422
    body = {"assignments": [{"role_id": ids["REVIEWER"], "wf_def_id": other}]}
    assert shipped.client.put(url, headers=admin, json=body).status_code == 200

    first, second = submitted_case(shipped), submitted_case(shipped, wf_def_id=other)
    finance = shipped.login("finance")
    assert shipped.client.get(f"/workflows/{first}", headers=finance).status_code == 403
    assert shipped.client.get(f"/workflows/{second}", headers=finance).status_code == 200

    why = shipped.client.get(
        f"/admin/access/{second}", headers=admin, params={"user_id": users["finance"]}
    ).json()
    assert why == {"username": "finance", "can_view": True, "can_act": False,
                   "reasons": ["May read audit records for this workflow"]}
    why = shipped.client.get(
        f"/admin/access/{first}", headers=admin, params={"user_id": users["manager"]}
    ).json()
    assert why["can_act"] and why["reasons"] == ["Can act on it now as APPROVER (system-wide)"]


def test_people_cannot_approve_their_own_request(shipped):
    manager = shipped.login("manager")
    response = shipped.client.post("/workflows/", headers=manager, json={"wf_def_id": 1})
    case = response.json()["instance_id"]
    assert shipped.act(manager, case, "submit", item="x", amount=1).json()["current_status"] == "manager"
    assert shipped.act(manager, case, "approve").status_code == 403
    assert shipped.client.get("/tasks/pending", headers=manager).json() == []
    assert shipped.client.get(f"/forms/{case}", headers=manager).json()["actions"] == []


@pytest.mark.parametrize("where", ["workflow", "step"])
def test_a_workflow_can_allow_self_approval(shipped, where):
    admin = shipped.login("admin")
    source = shipped.client.get("/admin/workflow-definitions/1", headers=admin).json()["workflow_yaml"]
    if where == "workflow":
        changed = "allow_self_approval: true\n" + source
    else:
        changed = source.replace("    roles: [APPROVER]\n", "    roles: [APPROVER]\n    allow_self_approval: true\n")
    url = "/admin/workflow-definitions/1"
    assert shipped.client.put(url, headers=admin, json={"workflow_yaml": changed}).status_code == 200
    bad = changed.replace("allow_self_approval: true", "allow_self_approval: 'no'")
    assert shipped.client.put(url, headers=admin, json={"workflow_yaml": bad}).status_code == 422

    manager = shipped.login("manager")
    case = shipped.client.post("/workflows/", headers=manager, json={"wf_def_id": 1}).json()["instance_id"]
    shipped.act(manager, case, "submit", item="x", amount=1)
    assert shipped.act(manager, case, "approve").json()["current_status"] == "stop"


# --- Audit chain ---


def test_changed_or_removed_audit_entries_are_detected(shipped):
    submitted_case(shipped)
    admin = shipped.login("admin")

    def verify():
        return shipped.client.get("/admin/audit/verify", headers=admin).json()

    assert verify()["ok"] and verify()["entries"] >= 3
    result = CliRunner().invoke(cli, ["verify-audit"])
    assert result.exit_code == 0 and "unchanged" in result.output, result.output

    first = db_manager.execute_read("SELECT audit_id, action FROM audit_trail ORDER BY audit_id")[0]
    with db_manager.transaction() as tx:
        tx.update("audit_trail", first["audit_id"], {"action": "Nothing happened"})
    assert verify() == {**verify(), "ok": False, "first_bad": first["audit_id"]}
    assert CliRunner().invoke(cli, ["verify-audit"]).exit_code == 1

    with db_manager.transaction() as tx:
        tx.update("audit_trail", first["audit_id"], {"action": first["action"]})
    assert verify()["ok"]
    last = db_manager.execute_read("SELECT max(audit_id) AS n FROM audit_trail")[0]["n"]
    with db_manager.transaction() as tx:
        tx.delete("audit_trail", last)
    assert not verify()["ok"]


def test_a_store_from_the_previous_version_is_upgraded(tmp_path):
    from flashduck import Store

    path = tmp_path / "old"
    with Store.open(path) as store:
        store.migrate([("001_initial", _create_tables)])
        store.insert("users", {"user_id": 1, "username": "ann", "password_hash": "h", "is_active": 1})
        store.insert("audit_trail", {"audit_id": 1, "instance_id": 1, "status": "start", "action": "a"})
    db = Database()
    db.open(path)
    try:
        from approv import audit

        assert audit.check(db.execute_read)["ok"]
        with db.transaction() as tx:
            tx.set_counter("audit_trail", 1)
            tx.insert("audit_trail", {"instance_id": 1, "status": "start", "action": "b"})
        assert audit.check(db.execute_read) == {**audit.check(db.execute_read), "ok": True, "entries": 2}
        assert db.execute_read("SELECT auth_source, external_id FROM users") == [
            {"auth_source": None, "external_id": None}
        ]
    finally:
        db.close()


# --- Every endpoint against every kind of user ---

EVERYONE = ["plain", "requester", "manager", "finance", "auditor", "scoped", "elsewhere", "admin"]
ADMINS = ["admin"]
# Case 1 was started by "requester" and waits for an APPROVER of workflow 1.
VIEWERS = ["requester", "manager", "auditor", "scoped", "admin"]
ACTORS = ["manager", "scoped"]
PUBLIC = None
REPORTERS = ["auditor", "admin"]

# (method, path): (who may, request body)
ENDPOINTS = {
    ("get", "/health"): (PUBLIC, None),
    ("get", "/setup"): (PUBLIC, None),
    ("post", "/setup"): (PUBLIC, {"code": "x", "organisation": "x", "username": "x", "password": "x" * 8}),
    ("get", "/auth/config"): (PUBLIC, None),
    ("post", "/auth/login"): (PUBLIC, {"username": "plain", "password": "password-1"}),
    ("post", "/auth/sso"): (PUBLIC, {"id_token": "x"}),
    ("get", "/auth/me"): (EVERYONE, None),
    ("post", "/workflows/"): (EVERYONE, {"wf_def_id": 1}),
    ("get", "/workflows/{instance_id}"): (VIEWERS, None),
    ("get", "/workflows/{instance_id}/audit"): (VIEWERS, None),
    ("get", "/workflows/{instance_id}/agent-runs"): (VIEWERS, None),
    ("get", "/forms/{instance_id}"): (VIEWERS, None),
    ("post", "/workflows/{instance_id}/action"): (ACTORS, {"action": "save", "field_values": {}}),
    ("get", "/workflows/{instance_id}/diagram"): (VIEWERS, None),
    ("post", "/workflows/{instance_id}/comments"): (VIEWERS, {"text": "hello"}),
    ("get", "/workflows/{instance_id}/attachments"): (VIEWERS, None),
    ("post", "/workflows/{instance_id}/attachments"): (VIEWERS, None),
    ("get", "/workflows/{instance_id}/attachments/{attachment_id}"): (VIEWERS, None),
    ("delete", "/workflows/{instance_id}/attachments/{attachment_id}"): (VIEWERS, None),
    ("get", "/tasks/pending"): (EVERYONE, None),
    ("get", "/tasks/people"): (EVERYONE, None),
    ("get", "/tasks/delegations"): (EVERYONE, None),
    ("post", "/tasks/delegations"): (EVERYONE, {"delegate_id": 999, "starts_at": "2999-01-01", "ends_at": "2999-01-02"}),
    ("delete", "/tasks/delegations/{delegation_id}"): (EVERYONE, None),
    # In this order: the manager claims the case's task, then lets it go.
    ("post", "/tasks/{task_id}/claim"): (ACTORS, None),
    ("post", "/tasks/{task_id}/release"): (["manager", "admin"], None),
    ("post", "/tasks/{task_id}/reassign"): (ADMINS, {"user_id": 999}),
    ("post", "/admin/definitions/check"): (ADMINS, {"workflow_yaml": "x", "form_yaml": "x"}),
    ("post", "/admin/definitions/test"): (ADMINS, {"workflow_yaml": "x", "form_yaml": "x"}),
    ("post", "/admin/definitions/draft"): (ADMINS, {"prompt": "x"}),
    ("get", "/admin/lists"): (ADMINS, None),
    ("put", "/admin/lists"): (ADMINS, {"name": "n", "items": []}),
    ("get", "/tasks/history"): (EVERYONE, None),
    ("get", "/tasks/all"): (ADMINS, None),
    ("get", "/tasks/open"): (ADMINS, None),
    ("get", "/admin/workflow-definitions"): (EVERYONE, None),
    ("post", "/admin/workflow-definitions"): (ADMINS, {"name": "n", "workflow_yaml": "x", "form_yaml": "x"}),
    ("get", "/admin/workflow-definitions/{wf_def_id}"): (ADMINS, None),
    ("put", "/admin/workflow-definitions/{wf_def_id}"): (ADMINS, {}),
    ("get", "/admin/users"): (ADMINS, None),
    ("post", "/admin/users"): (ADMINS, {"username": "new", "password": "password-1"}),
    ("put", "/admin/users/{user_id}"): (ADMINS, {}),
    ("put", "/admin/users/{user_id}/workflow-roles"): (ADMINS, {"assignments": []}),
    ("get", "/admin/roles"): (ADMINS, None),
    ("post", "/admin/roles"): (ADMINS, {"role_name": "NEW"}),
    ("get", "/admin/role-mappings"): (ADMINS, None),
    ("post", "/admin/role-mappings"): (ADMINS, {"value": "v", "role_id": 1}),
    ("delete", "/admin/role-mappings/{mapping_id}"): (ADMINS, None),
    ("get", "/admin/access/{instance_id}"): (ADMINS, None),
    ("get", "/admin/audit/verify"): (ADMINS, None),
    ("post", "/admin/db/backup"): (ADMINS, None),
    ("get", "/admin/db/export"): (ADMINS, None),
    ("get", "/admin/templates"): (ADMINS, None),
    ("post", "/admin/templates/{key}"): (ADMINS, None),
    ("get", "/admin/jobs"): (ADMINS, None),
    ("post", "/admin/jobs/{job_id}/retry"): (ADMINS, None),
    ("post", "/admin/jobs/{job_id}/skip"): (ADMINS, None),
    ("get", "/reports"): (REPORTERS, None),
    ("post", "/reports/run"): (REPORTERS, {"sql": "select 1"}),
    ("post", "/reports/ask"): (REPORTERS, {"question": "x"}),
    ("post", "/reports"): (REPORTERS, {"name": "n", "sql": "select 1"}),
    ("delete", "/reports/{report_id}"): (REPORTERS, None),
    ("get", "/admin/health"): (ADMINS, None),
    ("post", "/admin/db/drill"): (ADMINS, None),
    ("get", "/admin/retention"): (ADMINS, None),
    ("get", "/admin/retention/{wf_def_id}"): (ADMINS, None),
    ("put", "/admin/retention/{wf_def_id}"): (ADMINS, {"days": None}),
    # Last, because it ends the case the others look at.
    ("post", "/workflows/{instance_id}/cancel"): (["requester", "admin"], None),
}


def test_every_endpoint_is_in_the_table():
    served = {(method, path) for path, methods in app.openapi()["paths"].items() for method in methods}
    assert served == set(ENDPOINTS)


def test_every_endpoint_against_every_role(shipped, caplog):
    admin = shipped.login("admin")
    other = second_workflow(shipped, admin)
    ids = role_ids(shipped, admin)
    for name, roles in (("plain", []), ("auditor", ["REVIEWER"]), ("scoped", []), ("elsewhere", [])):
        body = {"username": name, "password": "password-1", "role_ids": [ids[r] for r in roles]}
        assert shipped.client.post("/admin/users", headers=admin, json=body).status_code == 200
    users = {u["username"]: u["user_id"] for u in shipped.client.get("/admin/users", headers=admin).json()}
    for name, workflow in (("scoped", 1), ("elsewhere", other)):
        body = {"assignments": [{"role_id": ids["APPROVER"], "wf_def_id": workflow}]}
        url = f"/admin/users/{users[name]}/workflow-roles"
        assert shipped.client.put(url, headers=admin, json=body).status_code == 200
    case = submitted_case(shipped)

    headers = {name: shipped.login(name, "password-1" if name in users and name in (
        "plain", "auditor", "scoped", "elsewhere") else name) for name in EVERYONE}
    wrong = []
    task = db_manager.execute_read_one("SELECT task_id FROM tasks WHERE status = 'open'")["task_id"]
    for (method, path), (allowed, body) in ENDPOINTS.items():
        url = path.format(instance_id=case, wf_def_id=1, user_id=users["plain"], mapping_id=999, job_id=999, key="nothing",
                          attachment_id=999, delegation_id=999, task_id=task,
                          report_id=999)
        params = {"user_id": users["plain"]} if "access" in path else None
        if path == "/admin/retention/{wf_def_id}" and method == "get":
            params = {"days": 1}
        for who in ["anonymous", *EVERYONE]:
            with caplog.at_level(logging.CRITICAL):
                response = shipped.client.request(
                    method, url, headers=headers.get(who, {}), json=body, params=params
                )
            if allowed is PUBLIC:
                # Public endpoints may refuse the request, never for want of a role.
                continue
            refused = response.status_code in (401, 403)
            if refused == (who in allowed):
                wrong.append((who, method, path, response.status_code))
            assert response.status_code < 500, (who, method, path, response.text)
    assert wrong == []
