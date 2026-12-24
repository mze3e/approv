"""Claiming, standing in, comments, attachments, richer forms, the designer and e-mail."""

from __future__ import annotations

from datetime import timedelta

import pytest
import yaml

from approv import designer, expr, forms, services, worker
from approv.db import db_manager, now
from approv.worker import run_due
from tests.test_engine import restart, run_jobs, world  # noqa: F401  (fixture)


def request(world, amount=100, who="requester"):  # noqa: F811
    case = world.start("Purchase request", who)
    world.act(who, case, "submit", item="Desk", amount=amount)
    return case


def task_of(world, who, case):  # noqa: F811
    [task] = [t for t in world.get(who, "/tasks/pending") if t["instance_id"] == case]
    return task


def person(world, name):  # noqa: F811
    return next(p["user_id"] for p in world.get("admin", "/tasks/people") if p["username"].lower() == name)


def add_approver(world, name):  # noqa: F811
    roles = {r["role_name"]: r["role_id"] for r in world.get("admin", "/admin/roles")}
    body = {"username": name, "password": "a long password 1", "role_ids": [roles["APPROVER"]]}
    world.post("admin", "/admin/users", body)
    world.people[name] = world.api.login(name, "a long password 1")


def cover(world, who, delegate, **extra):  # noqa: F811
    body = {"delegate_id": person(world, delegate), "starts_at": "2000-01-01", "ends_at": "2999-01-01", **extra}
    return world.post(who, "/tasks/delegations", body)


# --- Claiming and reassigning ---


def test_a_claimed_task_belongs_to_the_claimer_until_released(world):  # noqa: F811
    add_approver(world, "second")
    case = request(world)
    task = task_of(world, "manager", case)
    assert task["can_claim"]
    world.post("manager", f"/tasks/{task['task_id']}/claim")
    assert world.waiting("second") == []
    world.act("second", case, "approve", expect=403)
    world.post("second", f"/tasks/{task['task_id']}/claim", expect=409)
    world.post("second", f"/tasks/{task['task_id']}/release", expect=403)
    world.post("manager", f"/tasks/{task['task_id']}/release")
    assert task_of(world, "second", case)["can_claim"]


def test_reassigning_keeps_the_rules(world):  # noqa: F811
    add_approver(world, "second")
    case = request(world)
    task_id = task_of(world, "manager", case)["task_id"]
    url = f"/tasks/{task_id}/reassign"
    world.post("manager", url, {"user_id": person(world, "second")}, expect=403)  # not claimed
    world.post("manager", f"/tasks/{task_id}/claim")
    world.post("manager", url, {"user_id": person(world, "finance")}, expect=409)  # lacks the role
    world.post("admin", url, {"user_id": person(world, "requester")}, expect=409)  # own request
    world.post("manager", url, {"user_id": person(world, "second")})
    assert world.waiting("manager") == [] and world.waiting("second") == [(case, "manager")]
    # An administrator may hand it to anyone else.
    world.post("admin", url, {"user_id": person(world, "finance")})
    assert world.act("finance", case, "approve")["outcome"] == "approved"


# --- Standing in ---


def test_a_stand_in_acts_and_the_audit_says_for_whom(world):  # noqa: F811
    case = request(world)
    world.act("hr", case, "approve", expect=403)
    cover(world, "manager", "hr")
    task = task_of(world, "hr", case)
    assert task["acting_for"].lower() == "manager" and not task["can_claim"]
    spec = world.get("hr", f"/forms/{case}")
    assert spec["acting_for"].lower() == "manager" and [a["key"] for a in spec["actions"]]
    body = world.act("hr", case, "approve")
    assert body["outcome"] == "approved"
    assert any(e["description"].lower() == "on behalf of manager" for e in body["audit_trail"])


def test_standing_in_never_approves_your_own_request(world):  # noqa: F811
    cover(world, "manager", "requester")
    case = request(world)
    assert world.waiting("requester") == []
    world.act("requester", case, "approve", expect=403)


def test_standing_in_ends_and_can_be_removed_only_by_its_owner(world):  # noqa: F811
    case = request(world)
    past = {"delegate_id": person(world, "hr"), "starts_at": "2000-01-01", "ends_at": "2000-01-02"}
    world.post("manager", "/tasks/delegations", past, expect=422)
    world.post("manager", "/tasks/delegations", {**past, "ends_at": "2999-01-01",
                                                 "user_id": person(world, "finance")}, expect=403)
    delegation = cover(world, "manager", "hr")["delegation_id"]
    url = f"/tasks/delegations/{delegation}"
    assert world.api.client.delete(url, headers=world.people["hr"]).status_code == 404
    assert world.api.client.delete(url, headers=world.people["manager"]).status_code == 200
    assert world.waiting("hr") == [] and (case, "manager") in world.waiting("manager")


# --- Comments and attachments ---


def upload(world, who, case, name, content):  # noqa: F811
    return world.api.client.post(
        f"/workflows/{case}/attachments", headers=world.people[who], files={"file": (name, content)}
    )


def test_comments_and_files_stay_with_the_case(world, monkeypatch):  # noqa: F811
    case = request(world)
    world.post("manager", f"/workflows/{case}/comments", {"text": "Which desk?"})
    world.post("hr", f"/workflows/{case}/comments", {"text": "hello"}, expect=403)
    world.post("manager", f"/workflows/{case}/comments", {"text": "  "}, expect=422)

    response = upload(world, "requester", case, "../../quote.pdf", b"%PDF price")
    assert response.status_code == 200, response.text
    file_id = response.json()["attachment_id"]
    [item] = world.get("manager", f"/workflows/{case}/attachments")
    assert item["name"] == "quote.pdf" and not item["can_remove"] and item["size"] == 10
    url = f"/workflows/{case}/attachments/{file_id}"
    got = world.api.client.get(url, headers=world.people["manager"])
    assert got.content == b"%PDF price" and got.headers["content-type"] == "application/octet-stream"
    assert world.api.client.get(url, headers=world.people["hr"]).status_code == 403
    assert world.api.client.delete(url, headers=world.people["manager"]).status_code == 403
    trail = world.case(case)["audit_trail"]
    assert any(item["sha256"] in e["description"] for e in trail if e["action"] == "Attached a file")

    restart(world)
    assert world.api.client.get(url, headers=world.people["manager"]).content == b"%PDF price"
    (db_manager.path / "attachments" / item["sha256"]).write_bytes(b"swapped")
    assert world.api.client.get(url, headers=world.people["manager"]).status_code == 500

    assert world.api.client.delete(url, headers=world.people["requester"]).status_code == 200
    assert world.get("manager", f"/workflows/{case}/attachments") == []
    monkeypatch.setenv("APPROV_MAX_UPLOAD_MB", "0.000001")
    assert upload(world, "requester", case, "big.txt", b"too big").status_code == 413


def test_attached_files_go_into_backups(world, tmp_path):  # noqa: F811
    from click.testing import CliRunner

    from approv.cli import cli

    case = request(world)
    assert upload(world, "requester", case, "a.txt", b"keep me").status_code == 200
    db_manager.backup(str(tmp_path / "copy"))
    world.api.client.__exit__(None, None, None)
    restored = tmp_path / "restored"
    result = CliRunner().invoke(cli, ["restore", str(tmp_path / "copy"), "--data", str(restored)])
    assert result.exit_code == 0, result.output
    assert [p.read_bytes() for p in (restored / "attachments").iterdir()] == [b"keep me"]
    world.api.client.__enter__()


# --- Forms ---

FORM = {"form": {
    "fields": {
        "kind": {"type": "radio", "options": ["goods", "travel"], "title": "Kind"},
        "city": {"type": "text_input", "show_if": "kind == 'travel'", "required": True},
        "supplier": {"type": "selectbox", "options_from": "list:suppliers"},
        "lines": {"type": "table", "columns": {"what": {}, "cost": {"type": "number"}},
                  "totals": {"cost": "total"}},
        "total": {"type": "number_input"},
    },
    "sections": [{"title": "What", "fields": ["kind", "city"]}],
    "actions": {"go": {}},
}}
ONE_STEP = {
    "start": {"next": "ask"},
    "steps": {"ask": {"type": "task", "assign": "starter", "actions": {"go": "stop"}}},
}


def test_shown_required_rows_totals_and_lookups(world):  # noqa: F811
    assert world.api.client.put(
        "/admin/lists", headers=world.people["admin"], json={"name": "suppliers", "items": ["Acme", " Acme "]}
    ).json()["items"] == ["Acme"]
    world.add("Trip", ONE_STEP, FORM)
    case = world.start("Trip")
    spec = world.get("requester", f"/forms/{case}")
    by_name = {f["name"]: f for f in spec["fields"]}
    assert by_name["supplier"]["options"] == ["Acme"] and by_name["supplier"]["value"] is None
    assert by_name["total"]["disabled"] and by_name["city"]["section"] == "What"

    world.act("requester", case, "go", expect=422, kind="travel")  # city is now required
    world.act("requester", case, "go", expect=422, kind="goods", supplier="Nobody")
    world.act("requester", case, "go", expect=422, kind="goods", lines=[{"cost": "lots"}])
    body = world.act("requester", case, "go", kind="goods", city="hidden", supplier="Acme", total=1,
                     lines=[{"what": "a", "cost": 2}, {"what": "b", "cost": "3.5"}, {"what": "", "cost": None}])
    data = body["form_data"]
    assert data["total"] == 5.5 and len(data["lines"]) == 2 and data.get("city") in (None, "")


def test_hidden_fields_are_unanswered_even_down_a_chain():
    fields = {"a": {}, "b": {"show_if": "a == 'yes'"}, "c": {"show_if": "b == 'x'"}}
    assert forms.visible(fields, {"a": "no", "b": "x"}) == {"a"}
    assert forms.visible(fields, {"a": "yes", "b": "x"}) == {"a", "b", "c"}


def test_a_form_with_broken_settings_is_refused(world):  # noqa: F811
    for field in ({"show_if": "import os"}, {"options_from": "anywhere"}, {"type": "table"}):
        form = {"form": {"fields": {"a": field}, "actions": {"go": {}}}}
        body = {"name": "bad", "workflow_yaml": yaml.safe_dump({"format": 2, **ONE_STEP}),
                "form_yaml": yaml.safe_dump(form)}
        world.post("admin", "/admin/workflow-definitions", body, expect=422)


# --- The designer ---

PURCHASE = {
    "name": "Designed purchase", "description": "",
    "fields": [
        {"title": "What", "name": "what", "type": "text_input", "required": True},
        {"title": "Amount", "name": "amount", "type": "number_input"},
    ],
    "steps": [
        {"title": "Manager", "kind": "approval", "who": "role", "roles": ["APPROVER"], "due_days": 2,
         "send_back": True},
        {"title": "Finance", "kind": "approval", "who": "role", "roles": ["FINANCE"],
         "only_if": {"field": "amount", "op": "is more than", "value": "1000"}},
    ],
}


def publish(world, model):  # noqa: F811
    workflow_yaml, form_yaml = designer.build(model)
    body = {"name": model["name"], "workflow_yaml": workflow_yaml, "form_yaml": form_yaml}
    world.ids[model["name"]] = world.post("admin", "/admin/workflow-definitions", body)["wf_def_id"]
    return body


@pytest.mark.parametrize("amount, needs_finance", [(500, False), (5000, True)])
def test_a_designed_purchase_approval_runs(world, amount, needs_finance):  # noqa: F811
    body = publish(world, PURCHASE)
    assert designer.parse(body["workflow_yaml"], body["form_yaml"]) == PURCHASE
    assert designer.parse(body["workflow_yaml"] + "\n# edited", body["form_yaml"]) is None
    case = world.start("Designed purchase")
    world.act("requester", case, "submit", what="Chair", amount=amount)
    result = world.act("manager", case, "approve")
    assert result["current_status"] == ("finance" if needs_finance else "stop")


def test_a_condition_with_no_value_does_not_skip_the_step(world):  # noqa: F811
    model = {**PURCHASE, "steps": PURCHASE["steps"][1:]}
    workflow_yaml, _ = designer.build(model)
    route = yaml.safe_load(workflow_yaml)["steps"]["request"]["actions"]["submit"]
    from approv import definition

    assert definition.route(route, {"amount": None})[0] == "finance"
    assert definition.route(route, {"amount": 5})[0] == "approved"


def test_checking_and_test_running_save_nothing(world):  # noqa: F811
    workflow_yaml, form_yaml = designer.build(PURCHASE)
    before = [db_manager.execute_read(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]
              for t in ("workflow_definitions", "workflow_instances", "tasks", "audit_trail")]
    body = {"workflow_yaml": workflow_yaml, "form_yaml": form_yaml, "values": {"what": "x", "amount": 9000}}
    result = world.post("admin", "/admin/definitions/test", body)
    assert result["ok"] and result["outcome"] == "approved", result
    assert [line.split(":")[0] for line in result["path"]] == ["Fill in the request", "Manager", "Finance"]
    assert result["diagram"].startswith("digraph")
    assert before == [db_manager.execute_read(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]
                      for t in ("workflow_definitions", "workflow_instances", "tasks", "audit_trail")]
    bad = world.post("admin", "/admin/definitions/check", {**body, "workflow_yaml": "format: 2"})
    assert not bad["ok"] and bad["error"]
    world.post("requester", "/admin/definitions/test", body, expect=403)


def test_designer_says_what_is_missing():
    for model, words in [
        ({**PURCHASE, "name": ""}, "name"),
        ({**PURCHASE, "steps": []}, "step"),
        ({**PURCHASE, "steps": [{"title": "Who", "who": "role", "roles": []}]}, "role"),
    ]:
        with pytest.raises(ValueError, match=words):
            designer.build(model)


# --- E-mail ---


def test_people_get_a_link_when_a_task_waits_and_when_it_ends(world, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setenv("SMTP_HOST", "mail.invalid")
    monkeypatch.setenv("APPROV_URL", "https://approv.example")
    monkeypatch.setattr(services, "send_mail", lambda to, subject, body, smtp=None: sent.append((to, subject, body)))
    with db_manager.transaction() as tx:
        for user in tx.read("SELECT user_id, username FROM users"):
            tx.update("users", user["user_id"], {"email": f"{user['username'].lower()}@example.com"})
    case = request(world)
    run_jobs()
    [(to, subject, body)] = [m for m in sent if "Purchase request" in m[1] and "manager@" in m[0][0]]
    task_id = task_of(world, "manager", case)["task_id"]
    assert to == ["manager@example.com"] and f"https://approv.example/?case={case}&task={task_id}" in body
    sent.clear()
    world.act("manager", case, "approve")
    run_jobs()
    assert [(m[0], "approved" in m[1]) for m in sent] == [(["requester@example.com"], True)]

def test_a_field_hidden_at_a_step_is_neither_asked_for_nor_accepted(world):  # noqa: F811
    form = {"form": {"fields": {"a": {}, "b": {"required": True}}, "actions": {"go": {}}}}
    step = {"type": "task", "assign": "starter", "hidden": ["b"], "actions": {"go": "stop"}}
    world.add("Hidden", {"start": {"next": "ask"}, "steps": {"ask": step}}, form)
    case = world.start("Hidden")
    assert [f["name"] for f in world.get("requester", f"/forms/{case}")["fields"]] == ["a"]
    assert "b" not in world.act("requester", case, "go", a="x", b="sneaked")["form_data"]


def test_a_stand_in_never_approves_their_own_request_even_where_the_requester_may(world):  # noqa: F811
    world.add("Own", {
        "start": {"next": "check"},
        "allow_self_approval": True,
        "steps": {"check": {"type": "task", "roles": ["APPROVER"], "actions": {"approve": "stop"}}},
    }, {"form": {"fields": {}, "actions": {"approve": {}}}})
    case = world.start("Own")
    cover(world, "manager", "requester")
    world.act("requester", case, "approve", expect=403)


def test_visibility_uses_new_totals_and_zero_is_an_answer():
    form = {"form": {"fields": {
        "lines": {"type": "table", "columns": {"cost": {"type": "number"}}, "totals": {"cost": "total"}},
        "total": {"type": "number_input"},
        "why": {"type": "text_input", "required": True, "show_if": "total > 100"},
        "count": {"type": "number_input", "required": True},
    }}}
    editable = {"lines", "total", "why", "count"}
    with pytest.raises(forms.FormError) as refused:
        forms.clean(form, {}, {"lines": [{"cost": 200}], "count": 0}, {"total": 0}, "submit", editable, {})
    assert set(refused.value.errors) == {"why"}
    kept = forms.clean(form, {}, {"lines": [{"cost": 0}], "count": 0}, {}, "submit", editable, {})
    assert kept["lines"] == [{"cost": 0.0}] and kept["total"] == 0


def test_rows_being_typed_count_towards_what_is_shown():
    columns = {"cost": {"type": "number"}}
    edits = {"edited_rows": {0: {"cost": 5}}, "added_rows": [{"cost": 2}], "deleted_rows": [1]}
    assert forms.edited_rows([{"cost": 1}, {"cost": 9}], edits, columns) == [{"cost": 5.0}, {"cost": 2.0}]


def test_an_is_condition_keeps_its_step_when_there_is_no_answer():
    model = {"name": "N", "fields": [
        {"title": "Kind", "type": "text_input"}, {"title": "Extras", "type": "multiselect", "options": ["a"]},
    ], "steps": [{"title": "Check", "roles": ["APPROVER"],
                  "only_if": {"field": "kind", "op": "is", "value": "urgent"}}]}
    route = yaml.safe_load(designer.build(model)[0])["steps"]["request"]["actions"]["submit"][0]
    for answer in ({}, {"kind": ""}, {"kind": "urgent"}):
        assert expr.evaluate(route["if"], answer)
    assert not expr.evaluate(route["if"], {"kind": "other"})
    model["steps"][0]["only_if"] = {"field": "extras", "op": "is", "value": "a"}
    with pytest.raises(ValueError, match="several answers"):
        designer.build(model)


def test_one_bad_address_does_not_stop_the_others(world, monkeypatch):  # noqa: F811
    sent, refuse = [], {"b@x.test"}

    def send(to, subject, body):
        if to[0] in refuse:
            raise OSError("refused")
        sent.append(to[0])

    monkeypatch.setenv("SMTP_HOST", "mail.invalid")
    monkeypatch.setattr(services, "send_mail", send)
    monkeypatch.setattr(worker, "_addresses", lambda *a: ["a@x.test", "b@x.test", "c@x.test"])
    world.add("Mail", {"start": {"next": "check"}, "steps": {
        "check": {"type": "task", "roles": ["APPROVER"], "actions": {"approve": "stop"}}}},
        {"form": {"fields": {}, "actions": {"approve": {}}}})
    world.start("Mail")
    run_due(db_manager)
    assert sent == ["a@x.test", "c@x.test"]
    refuse.clear()
    run_due(db_manager, at=now() + timedelta(hours=1))
    assert sent == ["a@x.test", "c@x.test", "b@x.test"]


def test_a_test_run_checks_later_steps_too(world):  # noqa: F811
    workflow = yaml.safe_dump({"format": 2, "start": {"next": "ask"}, "steps": {
        "ask": {"type": "task", "assign": "starter", "fields": ["item"], "actions": {"submit": "buy"}},
        "buy": {"type": "task", "roles": ["APPROVER"], "fields": ["order"], "actions": {"approve": "stop"}},
    }})
    form = yaml.safe_dump({"form": {"fields": {"item": {}, "order": {"required": True}},
                                    "actions": {"submit": {}, "approve": {}}}})
    body = {"workflow_yaml": workflow, "form_yaml": form, "values": {"item": "Desk"}}
    refused = world.post("admin", "/admin/definitions/test", body)
    assert not refused["ok"] and "order" in refused["error"]
    body["values"]["order"] = "PO-1"
    assert world.post("admin", "/admin/definitions/test", body)["outcome"] == "completed"


def test_an_administrator_can_pass_on_a_task_claimed_by_someone_who_left(world):  # noqa: F811
    add_approver(world, "second")
    case = request(world)
    task = task_of(world, "manager", case)
    world.post("manager", f"/tasks/{task['task_id']}/claim")
    world.api.client.put(f"/admin/users/{person(world, 'manager')}", headers=world.people["admin"],
                         json={"is_active": False})
    found = world.api.client.get("/tasks/open", headers=world.people["admin"]).json()
    held = next(t for t in found if t["instance_id"] == case)
    assert held["claimed_by_name"] == "manager"
    world.post("admin", f"/tasks/{held['task_id']}/reassign", {"user_id": person(world, "second")})
    world.act("second", case, "approve")
