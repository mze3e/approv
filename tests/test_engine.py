"""The workflow engine: templates end to end, parallel steps, timers, jobs and conversion."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import yaml
from click.testing import CliRunner
from fastapi.testclient import TestClient

from approv import definition, expr, worker
from approv.api.main import app
from approv.cli import cli
from approv.db import db_manager, now
from approv.worktime import Calendar
from tests.conftest import Api, _start_app

PEOPLE = ["admin", "requester", "manager", "finance", "hr", "legal", "security", "it", "director"]


class World:
    """An installation with the shipped workflows and one person per role."""

    def __init__(self, client):
        self.api = Api(client)
        self.people = {name: self.api.login(name) for name in PEOPLE}
        definitions = self.get("admin", "/admin/workflow-definitions")
        self.ids = {d["name"]: d["wf_def_id"] for d in definitions}

    def get(self, who, url, **params):
        response = self.api.client.get(url, headers=self.people[who], params=params)
        assert response.status_code == 200, response.text
        return response.json()

    def post(self, who, url, body=None, expect=200):
        response = self.api.client.post(url, headers=self.people[who], json=body)
        assert response.status_code == expect, response.text
        return response.json()

    def start(self, name, who="requester"):
        return self.post(who, "/workflows/", {"wf_def_id": self.ids[name]})["instance_id"]

    def act(self, who, case, action, expect=200, **values):
        return self.post(who, f"/workflows/{case}/action", {"action": action, "field_values": values}, expect)

    def case(self, case):
        return self.get("admin", f"/workflows/{case}")

    def waiting(self, who):
        return [(t["instance_id"], t["step"]) for t in self.get(who, "/tasks/pending")]

    def add(self, name, workflow, form=None):
        form = form or {"form": {"fields": {"n": {"type": "number_input"}},
                                 "actions": {"go": {}, "stop_it": {}}}}
        body = {"name": name, "workflow_yaml": yaml.safe_dump({"format": 2, **workflow}),
                "form_yaml": yaml.safe_dump(form)}
        self.ids[name] = self.post("admin", "/admin/workflow-definitions", body)["wf_def_id"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    with _start_app(tmp_path, monkeypatch, demo=True, config=None) as client:
        yield World(client)


def restart(world):
    """Stop the server and start it again on the same data."""
    world.api.client.__exit__(None, None, None)
    client = TestClient(app)
    client.__enter__()
    world.api.client = client


def run_jobs(days: float = 0):
    return worker.run_due(db_manager, at=now() + timedelta(days=days, seconds=1))


# --- The five templates ---


def test_purchase_with_send_back_and_finance(world):
    case = world.start("Purchase request")
    world.act("requester", case, "submit", item="Server", amount=9000)
    world.act("manager", case, "send_back", comments="Which one?")
    assert world.waiting("requester") == [(case, "request")]
    world.act("requester", case, "submit", item="Small server", amount=4000)
    # The approver cannot lower the amount to skip Finance.
    body = world.act("manager", case, "approve", amount=1)
    assert body["current_status"] == "finance" and body["form_data"]["amount"] == 4000
    body = world.act("finance", case, "approve")
    assert (body["status"], body["outcome"]) == ("completed", "approved")


def test_a_missing_amount_goes_to_finance(world):
    case = world.start("Purchase request")
    world.act("requester", case, "submit", item="x", amount=None)
    assert world.act("manager", case, "approve")["current_status"] == "finance"


def test_leave(world):
    case = world.start("Leave request")
    world.act("requester", case, "submit", days=3, reason="Holiday")
    world.act("manager", case, "approve")
    assert world.act("hr", case, "record")["outcome"] == "approved"
    other = world.start("Leave request")
    world.act("requester", other, "submit", days=30)
    assert world.act("manager", other, "reject")["outcome"] == "rejected"


@pytest.mark.parametrize("amount,category,first", [
    (50, "Meals", "finance"), (500, "Meals", "manager"), (4000, "Travel", "manager"),
    (4000, "Equipment", "director"), (None, "Meals", "director"),
])
def test_expense_decision_table(world, amount, category, first):
    case = world.start("Expense claim")
    assert world.act("requester", case, "submit", amount=amount, category=category)["current_status"] == first
    if first != "finance":
        world.act("director" if first == "director" else "manager", case, "approve")
    assert world.act("finance", case, "paid")["outcome"] == "approved"


@pytest.mark.parametrize("handles_data", [True, False])
def test_supplier_checks_run_in_parallel_and_survive_a_restart(world, handles_data):
    case = world.start("Supplier onboarding")
    body = world.act("requester", case, "submit", supplier="Acme", handles_data=handles_data)
    branches = ["finance", "legal"] + (["security"] if handles_data else [])
    assert body["current_status"] == ", ".join(branches)
    world.act("legal", case, "approve")
    restart(world)
    assert world.case(case)["current_status"] == ", ".join(b for b in branches if b != "legal")
    world.act("finance", case, "approve")
    if handles_data:
        world.act("manager", case, "approve", expect=403)  # the join is not reached yet
        world.act("security", case, "approve")
    assert world.case(case)["current_status"] == "final"
    assert world.act("manager", case, "approve")["outcome"] == "approved"


def test_one_rejecting_branch_ends_the_others(world):
    case = world.start("Supplier onboarding")
    world.act("requester", case, "submit", handles_data=True)
    assert world.act("finance", case, "reject")["outcome"] == "rejected"
    assert world.waiting("legal") == [] and world.waiting("security") == []


def test_it_access_needs_both_and_removes_temporary_access_after_a_restart(world):
    case = world.start("IT access")
    world.act("requester", case, "submit", system="CRM", duration="30 days")
    assert world.act("manager", case, "approve")["current_status"] == "approvals"
    world.act("manager", case, "approve", expect=403)
    world.act("it", case, "approve")
    assert world.act("it", case, "granted")["current_status"] == "wait"
    restart(world)
    assert run_jobs(days=29) == 0
    run_jobs(days=31)
    assert world.case(case)["current_status"] == "remove"
    assert world.act("it", case, "removed")["outcome"] == "approved"


def test_one_person_cannot_give_both_approvals(world):
    admin = world.people["admin"]
    roles = {r["role_name"]: r["role_id"] for r in world.get("admin", "/admin/roles")}
    users = {u["username"]: u["user_id"] for u in world.get("admin", "/admin/users")}
    response = world.api.client.put(f"/admin/users/{users['manager']}", headers=admin,
                                    json={"role_ids": [roles["APPROVER"], roles["IT"]]})
    assert response.status_code == 200
    case = world.start("IT access")
    world.act("requester", case, "submit")
    world.act("manager", case, "approve")
    assert world.waiting("manager") == []
    world.act("manager", case, "approve", expect=403)
    assert world.case(case)["current_status"] == "approvals"


def test_reminder_and_escalation(world):
    case = world.start("IT access")
    world.act("requester", case, "submit")
    assert world.waiting("admin") == []
    run_jobs(days=14)
    actions = [a["action"] for a in world.case(case)["audit_trail"]]
    assert actions.count("Reminder") == 2 and actions.count("Escalated") == 2
    assert world.waiting("admin") == [(case, "approvals"), (case, "approvals")]


def test_cancel(world):
    case = world.start("Supplier onboarding")
    world.act("requester", case, "submit", handles_data=True)
    world.post("manager", f"/workflows/{case}/cancel", expect=403)
    body = world.post("requester", f"/workflows/{case}/cancel")
    assert (body["status"], body["current_status"]) == ("cancelled", "stop")
    assert world.waiting("legal") == []
    world.post("requester", f"/workflows/{case}/cancel", expect=400)
    assert run_jobs(days=30) == 0


# --- Parallel joins, sub-workflows and service calls ---


def task(roles=None, **actions):
    step = {"type": "task", "actions": actions or {"go": "stop"}}
    return {**step, "roles": roles} if roles else {**step, "assign": "starter"}


def test_first_branch_wins_with_join_any(world):
    world.add("Race", {"start": {"next": "split"}, "steps": {
        "split": {"type": "parallel", "branches": ["a", "b"], "join": "any", "next": "after"},
        "a": task(["APPROVER"], go="join"), "b": task(["FINANCE"], go="join"), "after": task(),
    }})
    case = world.start("Race")
    assert world.act("finance", case, "go")["current_status"] == "after"
    assert world.waiting("manager") == []


def test_nested_parallel(world):
    world.add("Nested", {"start": {"next": "outer"}, "steps": {
        "outer": {"type": "parallel", "branches": ["inner", "c"], "next": "stop"},
        "inner": {"type": "parallel", "branches": ["a", "b"], "next": "join"},
        "a": task(["APPROVER"], go="join"), "b": task(["FINANCE"], go="join"), "c": task(["HR"], go="join"),
    }})
    case = world.start("Nested")
    world.act("manager", case, "go")
    world.act("finance", case, "go")
    assert world.case(case)["current_status"] == "c"
    assert world.act("hr", case, "go")["status"] == "completed"


@pytest.mark.parametrize("decision,expected", [("go", "approved"), ("stop_it", "rejected")])
def test_sub_workflow_returns_its_outcome(world, decision, expected):
    world.add("Check", {"start": {"next": "look"}, "steps": {
        "look": task(["FINANCE"], go="yes", stop_it="no"),
        "yes": {"type": "end", "outcome": "approved"}, "no": {"type": "end", "outcome": "rejected"},
    }})
    world.add("Parent", {"start": {"next": "ask"}, "steps": {
        "ask": {"type": "subworkflow", "workflow": "Check", "input": {"n": "1 + 1"},
                "output": {"answer": "n * 10"}, "next": [
                    {"if": "child_outcome == 'approved'", "to": "yes"}, {"to": "no"}]},
        "yes": {"type": "end", "outcome": "approved"}, "no": {"type": "end", "outcome": "rejected"},
    }})
    case = world.start("Parent")
    assert world.case(case)["current_status"] == "ask"
    world.act("finance", case + 1, decision)
    body = world.case(case)
    assert (body["outcome"], body["form_data"]["answer"]) == (expected, 20)


def test_cancelling_a_parent_cancels_the_child(world):
    world.add("Check", {"start": {"next": "look"}, "steps": {"look": task(["FINANCE"])}})
    world.add("Parent", {"start": {"next": "ask"}, "steps": {
        "ask": {"type": "subworkflow", "workflow": "Check", "next": "stop"}}})
    case = world.start("Parent")
    world.post("requester", f"/workflows/{case}/cancel")
    assert world.case(case + 1)["status"] == "cancelled" and world.waiting("finance") == []


def calling(world, **extra):
    world.add("Call", {"start": {"next": "call"}, "steps": {
        "call": {"type": "http", "url": "http://service.invalid/{n}", "save_as": "reply",
                 "retries": 1, "next": "done", **extra},
        "done": task(), "broken": task(),
    }})
    return world.start("Call")


def answer(monkeypatch, *statuses):
    import httpx

    calls, remaining = [], list(statuses)

    def request(method, url, **kwargs):
        calls.append((url, kwargs["headers"]["Idempotency-Key"]))
        return httpx.Response(remaining.pop(0), json={"ok": True}, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", request)
    return calls


def test_a_service_call_is_retried_with_the_same_key(world, monkeypatch):
    case = calling(world)
    calls = answer(monkeypatch, 500, 200)
    assert world.case(case)["current_status"] == "call" and not calls  # no click waits for it
    run_jobs()
    assert world.case(case)["current_status"] == "call"
    run_jobs(days=1)
    body = world.case(case)
    assert body["current_status"] == "done" and body["form_data"]["reply"] == {"ok": True}
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("how", ["retry", "skip"])
def test_a_failed_call_waits_for_an_administrator(world, monkeypatch, how):
    case = calling(world)
    answer(monkeypatch, 500, 500, 200)
    run_jobs()
    run_jobs(days=1)
    [job] = world.get("admin", "/admin/jobs")
    assert job["instance_id"] == case and "500" in job["last_error"]
    world.post("admin", f"/admin/jobs/{job['job_id']}/{how}")
    run_jobs()
    assert world.case(case)["current_status"] == "done"
    world.post("admin", f"/admin/jobs/{job['job_id']}/{how}", expect=409)


def test_on_error_takes_another_path(world, monkeypatch):
    case = calling(world, on_error="broken", retries=0)
    answer(monkeypatch, 503)
    run_jobs()
    assert world.case(case)["current_status"] == "broken"


def test_a_job_interrupted_by_a_stop_runs_again(world, monkeypatch):
    case = calling(world)
    answer(monkeypatch, 200)
    with db_manager.transaction() as tx:
        job = tx.read_one("SELECT job_id FROM jobs")
        tx.update("jobs", job["job_id"], {"status": "running"})
    restart(world)
    run_jobs()
    assert world.case(case)["current_status"] == "done"


def test_the_worker_thread_runs_jobs(tmp_path, monkeypatch):
    import time

    with _start_app(tmp_path, monkeypatch, demo=True, config=None) as client:
        world = World(client)
        world.add("Quick", {"start": {"next": "mail"}, "steps": {
            "mail": {"type": "email", "to": "a@example.com", "next": "stop"}}})
        monkeypatch.setenv("APPROV_WORKER_SECONDS", "0.1")
        restart(world)
        case = world.start("Quick")
        for _ in range(100):
            if world.case(case)["status"] == "completed":
                break
            time.sleep(0.1)
        assert world.case(case)["status"] == "completed"
        world.api.client.__exit__(None, None, None)


def test_a_loop_without_a_wait_is_refused(world):
    world.add("Loop", {"start": {"next": "a"}, "steps": {
        "a": {"type": "set", "next": "b"}, "b": {"type": "set", "next": "a"}}})
    world.post("requester", "/workflows/", {"wf_def_id": world.ids["Loop"]}, expect=409)
    assert db_manager.execute_read("SELECT 1 FROM workflow_instances") == []


def test_templates_can_be_added_to_an_existing_install(api, monkeypatch):
    admin = api.login("ADMIN_JONES")
    listed = api.client.get("/admin/templates", headers=admin).json()
    assert [t["installed"] for t in listed] == [False] * 5
    assert api.client.post("/admin/templates/it_access", headers=admin).status_code == 200
    assert api.client.post("/admin/templates/it_access", headers=admin).status_code == 409
    roles = [r["role_name"] for r in api.client.get("/admin/roles", headers=admin).json()]
    assert "IT" in roles


# --- Definitions, expressions and calendars ---


@pytest.mark.parametrize("source", [
    "__import__('os')", "data.__class__", "x[0]", "lambda: 1", "2 ** 99999", "open('x')",
    "[a for a in b]", "f'{x}'", "len(x=1)",
])
def test_expressions_cannot_run_code(source):
    with pytest.raises(expr.ExprError):
        expr.evaluate(source, {"x": [1]})


def test_expressions():
    data = {"amount": 50.0, "kind": "it", "first name": "Ann"}
    assert expr.evaluate("amount > 10 and kind in ['it', 'hr']", data)
    assert expr.evaluate("lower(field('first name')) == 'ann'", data)
    assert not expr.evaluate("missing > 1 or missing <= 1", data)
    with pytest.raises(expr.ExprError):
        expr.evaluate("kind > 1", data)
    with pytest.raises(expr.ExprError):
        expr.evaluate("kind * 1000000", data)


@pytest.mark.parametrize("duration,expected", [
    ("2h", datetime(2026, 1, 2, 18, 0)), ("1d", datetime(2026, 1, 3, 16, 0)),
    ("2wh", datetime(2026, 1, 6, 10, 0)), ("1wd", datetime(2026, 1, 6, 16, 0)),
])
def test_working_time_skips_weekends_and_holidays(duration, expected):
    # Friday 2 January 2026, 16:00; Monday the 5th is a holiday.
    calendar = Calendar({"holidays": ["2026-01-05"]})
    assert calendar.add(datetime(2026, 1, 2, 16, 0), duration) == expected


@pytest.mark.parametrize("change,message", [
    ({"steps": {"a": {"type": "task", "actions": {"go": "nowhere"}}}}, "unknown step"),
    ({"steps": {"a": {"type": "task", "actions": {"go": "join"}}}}, "outside a parallel"),
    ({"steps": {"a": {"type": "teleport"}}}, "needs a type"),
    ({"steps": {"a": {"type": "timer", "wait": "soon", "next": "stop"}}}, "Not a duration"),
    ({"steps": {"a": {"type": "set", "values": {"x": "os.system"}, "next": "stop"}}}, "not allowed"),
    ({"steps": {"a": {"type": "decision", "routes": [{"if": "True", "to": "stop"}]}}}, "without 'if'"),
])
def test_broken_definitions_are_refused(change, message):
    source = yaml.safe_dump({"format": 2, "start": {"next": "a"}, **change})
    with pytest.raises(definition.DefinitionError, match=message):
        definition.load(source)


def test_convert_command(tmp_path):
    from tests.conftest import SAMPLE_CONFIG

    result = CliRunner().invoke(cli, [
        "convert", str(SAMPLE_CONFIG / "workflow.yaml"), "--form", str(SAMPLE_CONFIG / "form.yaml"),
    ])
    assert result.exit_code == 0, result.output
    converted = definition.load(result.output)
    assert converted["format"] == 2 and converted["steps"]["general"]["roles"] == ["GENERAL_USER"]


def test_cases_from_the_previous_version_get_their_tasks(tmp_path):
    from flashduck import Store

    from approv.db import MIGRATIONS, Database
    from tests.conftest import SAMPLE_CONFIG

    path = tmp_path / "old"
    with Store.open(path) as store:
        store.migrate(MIGRATIONS[:2])
        store.insert("workflow_definitions", {
            "wf_def_id": 1, "name": "Old", "workflow_yaml": (SAMPLE_CONFIG / "workflow.yaml").read_text(),
            "form_yaml": (SAMPLE_CONFIG / "form.yaml").read_text(), "is_active": 1,
        })
        for number, status, done in ((1, "president", None), (2, "stop", datetime(2026, 1, 1))):
            store.insert("workflow_instances", {
                "instance_id": number, "wf_def_id": 1, "current_status": status, "form_data": "{}",
                "started_by": 1, "completed_at": done,
            })
    db = Database()
    db.open(path)
    try:
        assert db.execute_read("SELECT instance_id, step, status FROM tasks") == [
            {"instance_id": 1, "step": "president", "status": "open"}
        ]
        assert [r["status"] for r in db.execute_read(
            "SELECT status FROM workflow_instances ORDER BY instance_id"
        )] == ["running", "completed"]
    finally:
        db.close()
