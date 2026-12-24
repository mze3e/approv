"""The workflow engine: templates end to end, parallel steps, timers, jobs and conversion."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import yaml
from click.testing import CliRunner
from fastapi.testclient import TestClient

from approv import definition, expr, services, worker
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


@pytest.mark.parametrize("handles_data", ["Yes", "No"])
def test_supplier_checks_run_in_parallel_and_survive_a_restart(world, handles_data):
    case = world.start("Supplier onboarding")
    body = world.act("requester", case, "submit", supplier="Acme", handles_data=handles_data)
    branches = ["finance", "legal"] + (["security"] if handles_data == "Yes" else [])
    assert body["current_status"] == ", ".join(branches)
    world.act("legal", case, "approve")
    restart(world)
    assert world.case(case)["current_status"] == ", ".join(b for b in branches if b != "legal")
    world.act("finance", case, "approve")
    if handles_data == "Yes":
        world.act("manager", case, "approve", expect=403)  # the join is not reached yet
        world.act("security", case, "approve")
    assert world.case(case)["current_status"] == "final"
    assert world.act("manager", case, "approve")["outcome"] == "approved"


def test_one_rejecting_branch_ends_the_others(world):
    case = world.start("Supplier onboarding")
    world.act("requester", case, "submit", handles_data="Yes")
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
    world.act("requester", case, "submit", handles_data="Yes")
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

    async def request(self, method, url, **kwargs):
        calls.append((url, kwargs["headers"]["Idempotency-Key"]))
        return httpx.Response(remaining.pop(0), json={"ok": True}, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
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
        # The task just made is counted, so the next visit cannot reuse its number.
        assert '"seq": 2' in db.execute_read_one(
            "SELECT state_json FROM workflow_instances WHERE instance_id = 1"
        )["state_json"]
        assert [r["status"] for r in db.execute_read(
            "SELECT status FROM workflow_instances ORDER BY instance_id"
        )] == ["running", "completed"]
    finally:
        db.close()


# --- Cases found in review ---


def form_of(world, who, case, **params):
    return world.get(who, f"/forms/{case}", **params)


def test_an_untouched_amount_stays_empty(world):
    case = world.start("Purchase request")
    [amount] = [f for f in form_of(world, "requester", case)["fields"] if f["name"] == "amount"]
    assert amount["value"] is None
    world.act("requester", case, "submit", item="x", amount=None)
    assert world.act("manager", case, "approve")["current_status"] == "finance"


def test_an_unanswered_data_question_is_checked(world):
    case = world.start("Supplier onboarding")
    [field] = [f for f in form_of(world, "requester", case)["fields"] if f["name"] == "handles_data"]
    assert field["value"] == "Yes"


def test_the_task_opened_is_the_task_shown(world):
    world.add("Two", {"start": {"next": "split"}, "steps": {
        "split": {"type": "parallel", "branches": ["a", "b"], "next": "stop"},
        "a": task(go="join"), "b": task(stop_it="join"),
    }})
    case = world.start("Two")
    second = [t for t in world.get("requester", "/tasks/pending") if t["step"] == "b"][0]
    spec = form_of(world, "requester", case, task_id=second["task_id"])
    assert spec["task_id"] == second["task_id"] and [a["key"] for a in spec["actions"]] == ["save", "stop_it"]


@pytest.mark.parametrize("order", [["approve", "reject"], ["reject", "approve"]])
def test_require_all_does_not_depend_on_the_order_of_actions(world, order):
    step = {"type": "task", "roles": ["APPROVER", "FINANCE"], "require": "all",
            "actions": {action: "stop" for action in order}}
    world.add("All", {"start": {"next": "a"}, "steps": {"a": step}})
    case = world.start("All")
    assert world.act("manager", case, "approve")["status"] == "running"
    assert world.act("finance", case, "approve")["status"] == "completed"


def test_a_start_route_list(world):
    world.add("Routed", {"start": {"next": [{"to": "a"}]}, "steps": {"a": task()}})
    assert world.case(world.start("Routed"))["current_status"] == "a"


def test_skipping_a_failed_timer_moves_the_case_on(world):
    world.add("Late", {"start": {"next": "wait"}, "steps": {
        "wait": {"type": "timer", "wait": "1m", "next": "a"},
        "a": {"type": "task", "users": ["nobody"], "actions": {"go": "stop"}}, "b": task()}})
    case = world.start("Late")
    run_jobs(days=1)
    [job] = world.get("admin", "/admin/jobs")
    assert job["kind"] == "timer"
    world.post("admin", f"/admin/jobs/{job['job_id']}/skip", expect=409)  # the user is still missing
    admin = world.people["admin"]
    world.api.client.post("/admin/users", headers=admin,
                          json={"username": "nobody", "password": "password-1", "role_ids": []})
    world.post("admin", f"/admin/jobs/{job['job_id']}/skip")
    assert world.case(case)["current_status"] == "a"


def test_a_failing_error_path_leaves_a_failed_job(world, monkeypatch):
    world.add("Bad path", {"start": {"next": "call"}, "steps": {
        "call": {"type": "http", "url": "http://service.invalid", "retries": 0,
                 "next": "stop", "on_error": "a"},
        "a": {"type": "task", "users": ["nobody"], "actions": {"go": "stop"}}}})
    world.start("Bad path")
    answer(monkeypatch, 500)
    run_jobs()
    [job] = world.get("admin", "/admin/jobs")
    assert "on_error path failed" in job["last_error"]


def test_cancelling_while_a_call_runs_cancels_its_job(world, monkeypatch):
    case = calling(world)

    def slow(step, data, key):
        world.post("requester", f"/workflows/{case}/cancel")
        raise services.ServiceError("late")

    monkeypatch.setattr(services, "run", slow)
    run_jobs()
    assert db_manager.execute_read_one("SELECT status FROM jobs")["status"] == "cancelled"


def test_a_slow_service_is_cut_off(monkeypatch):
    import asyncio

    import httpx

    async def request(self, method, url, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    monkeypatch.setattr(services, "HTTP_DEADLINE", 0.1)
    with pytest.raises(services.ServiceError):
        services.run({"type": "http", "url": "http://service.invalid"}, {}, "key")


def test_url_values_keep_their_format_and_are_encoded():
    text = services.fill("/{n:04d}/{name}", {"n": 12, "name": "a/../b"}, services._UrlFormatter())
    assert text == "/0012/a%2F..%2Fb"


def test_a_refused_recipient_is_a_failure(monkeypatch):
    import smtplib

    class Server:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def starttls(self, context=None):
            pass

        def sendmail(self, sender, recipients, message):
            return {recipients[0]: (550, b"no")}

    monkeypatch.setenv("SMTP_HOST", "mail.invalid")
    monkeypatch.setattr(smtplib, "SMTP", Server)
    with pytest.raises(smtplib.SMTPException) as caught:
        services.send_mail(["a@example.com", "b@example.com"], "s", "b")
    assert "@" not in str(caught.value) and "550" not in str(caught.value)


@pytest.mark.parametrize("source", ["x + x", "[x, x]", "n * n", "n + n"])
def test_expressions_cannot_grow_without_limit(source):
    with pytest.raises(expr.ExprError):
        expr.evaluate(source, {"x": "a" * 6000, "n": 10**18})


def test_empty_text_is_not_ordered():
    assert not expr.evaluate("amount <= 1000", {"amount": ""})
    assert not expr.evaluate("day < '2026-01-01'", {"day": ""})


def test_offset_times_are_refused():
    with pytest.raises(ValueError, match="offset"):
        Calendar({"start": "09:00+01:00", "end": "17:00+01:00"})


def test_join_reached_without_a_split_is_refused():
    source = yaml.safe_dump({"format": 2, "start": {"next": "choose"}, "steps": {
        "choose": task(split="split", direct="a"),
        "split": {"type": "parallel", "branches": ["a", "b"], "next": "stop"},
        "a": task(go="join"), "b": task(go="join")}})
    with pytest.raises(definition.DefinitionError, match="outside a parallel"):
        definition.load(source)


def test_conversion_keeps_named_stops_cancels_and_existing_names():
    old = {"workflow": {
        "start": {"class": "Start", "outputs": ["review"]},
        "review": {"class": "RESTCall", "require_user_action": True, "url": "http://x.invalid",
                   "outputs": ["review__run"]},
        "review__run": {"class": "Simple", "require_user_action": True, "outputs": ["withdraw"]},
        "withdraw": {"class": "Cancel", "require_user_action": True, "outputs": ["finished"]},
        "finished": {"class": "Stop"},
    }}
    converted = definition.convert(old, {"form": {"actions": {"approve": {}}}})
    definition.check(converted)
    steps = converted["steps"]
    assert steps["review__run"]["type"] == "task" and steps["review__run_"]["type"] == "http"
    assert steps["finished"] == {"type": "end"}
    target = steps["withdraw"]["actions"]["approve"][0]["to"]
    assert steps[target] == {"type": "end", "outcome": "cancelled"}


def test_a_task_that_is_gone_is_not_swapped_for_another(world):
    case = world.start("Purchase request")
    task_id = form_of(world, "requester", case)["task_id"]
    world.act("requester", case, "submit", item="x", amount=5)
    for who in ("requester", "manager"):
        response = world.api.client.get(f"/forms/{case}", headers=world.people[who], params={"task_id": task_id})
        assert response.status_code == 409, response.text


def test_a_stuck_name_lookup_does_not_hold_the_worker(monkeypatch):
    import socket
    import threading
    import time

    release = threading.Event()

    def stuck(*args, **kwargs):
        release.wait(20)
        raise socket.gaierror("stuck")

    monkeypatch.setattr(socket, "getaddrinfo", stuck)
    monkeypatch.setattr(services, "HTTP_DEADLINE", 0.2)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    started = time.monotonic()
    try:
        with pytest.raises(services.ServiceError):
            services.run({"type": "http", "url": "http://service.invalid"}, {}, "key")
        assert time.monotonic() - started < 5
    finally:
        release.set()


def test_an_old_choice_without_a_default_leaves_the_case_where_it_is():
    """The original sample workflow is like this; its running cases must still move."""
    old = {"workflow": {
        "start": {"class": "Start", "outputs": ["ask"]},
        "ask": {"class": "ExclusiveChoice", "require_user_action": True, "role": [], "outputs": ["stop"],
                "conditions": {"yes": {"operator": "Equal", "attribute": "agreed", "value": True,
                                       "next_status": "stop"}}},
    }}
    form = {"form": {"fields": {"agreed": {"type": "toggle"}}, "actions": {"submit": {}}}}
    routes = definition.convert(old, form)["steps"]["ask"]["actions"]["submit"]
    assert routes[-1]["to"] == "ask" and routes[0]["to"] == "stop"
