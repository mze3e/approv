"""Reports, restore drills, health and retention."""

from __future__ import annotations

import csv
import io
from datetime import timedelta

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from approv import files, ops, reporting
from approv.api.main import maintain, scheduled_backup
from approv.cli import cli
from approv.db import db_manager, now
from tests.test_engine import world  # noqa: F401  (fixture)


def purchase(world, amount=100, item="Desk"):  # noqa: F811
    case = world.start("Purchase request")
    world.act("requester", case, "submit", item=item, amount=amount)
    return case


def run(world, sql, who="admin", expect=200, **extra):  # noqa: F811
    return world.post(who, "/reports/run", {"sql": sql, **extra}, expect)


def table(world, sql, **extra):  # noqa: F811
    result = run(world, sql, **extra)
    return [dict(zip(result["columns"], row)) for row in result["rows"]]


def builtin(world, key):  # noqa: F811
    return next(r["sql"] for r in world.get("admin", "/reports")["builtin"] if r["key"] == key)


def age(case, days, finished_days=None):
    """Move a case and its records into the past."""
    with db_manager.transaction() as tx:
        then = now() - timedelta(days=days)
        changes = {"created_at": then}
        if finished_days is not None:
            changes["completed_at"] = now() - timedelta(days=finished_days)
        tx.update("workflow_instances", case, changes)
        for task in tx.read("SELECT task_id, status, step FROM tasks WHERE instance_id = ?", (case,)):
            changed = {"created_at": then}
            if task["status"] != "open":
                early = finished_days is None or task["step"] == "request"
                changed["completed_at"] = then if early else now() - timedelta(days=finished_days)
            tx.update("tasks", task["task_id"], changed)


def reviewer(world, name, workflow):  # noqa: F811
    """A person who may read every case of one workflow."""
    roles = {r["role_name"]: r["role_id"] for r in world.get("admin", "/admin/roles")}
    user_id = world.post("admin", "/admin/users", {"username": name, "password": "a long password 1"})["user_id"]
    body = {"assignments": [{"role_id": roles["REVIEWER"], "wf_def_id": world.ids[workflow]}]}
    response = world.api.client.put(
        f"/admin/users/{user_id}/workflow-roles", headers=world.people["admin"], json=body
    )
    assert response.status_code == 200, response.text
    world.people[name] = world.api.login(name, "a long password 1")


# --- Reports ---


def test_the_ready_made_reports_show_where_requests_wait(world):  # noqa: F811
    slow, quick = purchase(world), purchase(world)
    age(slow, 10)
    world.act("manager", quick, "approve")
    [stuck] = [r for r in table(world, builtin(world, "stuck")) if r["step"] == "manager"]
    assert stuck["waiting_now"] == 1 and stuck["done"] == 1
    assert stuck["oldest_waiting_hours"] == pytest.approx(240, abs=1)
    assert table(world, builtin(world, "stuck"))[0]["step"] == "manager"  # longest first
    [cycle] = table(world, builtin(world, "cycle_time"))
    assert (cycle["started"], cycle["running"], cycle["completed"]) == (2, 1, 1)
    workload = {r["who"]: r for r in table(world, builtin(world, "workload"))}
    assert workload["unclaimed: APPROVER"]["open_tasks"] == 1
    assert workload["manager"]["done_in_30_days"] == 1
    assert table(world, builtin(world, "overdue")) == []
    with db_manager.transaction() as tx:
        task = tx.read_one("SELECT task_id FROM tasks WHERE status = 'open'")
        tx.update("tasks", task["task_id"], {"due_at": now() - timedelta(hours=5)})
    [late] = table(world, builtin(world, "overdue"))
    assert late["case_id"] == slow and late["hours_late"] == pytest.approx(5, abs=0.1)


def test_a_past_date_shows_how_things_stood_then(world):  # noqa: F811
    case = purchase(world)
    world.act("manager", case, "approve")
    age(case, days=10, finished_days=2)
    today = now().date()
    assert table(world, "SELECT status, step FROM cases") == [{"status": "completed", "step": "stop"}]
    then = str(today - timedelta(days=5))
    assert table(world, "SELECT status, step, outcome, completed_at FROM cases", as_of=then) == [
        {"status": "running", "step": "manager", "outcome": None, "completed_at": None}
    ]
    assert table(world, "SELECT status, completed_by FROM tasks WHERE step = 'manager'", as_of=then) == [
        {"status": "open", "completed_by": None}
    ]
    # Answers are only known as they are now.
    assert table(world, "SELECT * FROM case_fields", as_of=then) == []
    assert table(world, "SELECT * FROM cases", as_of=str(today - timedelta(days=30))) == []


def test_reports_show_only_what_the_reader_may_see(world):  # noqa: F811
    mine = purchase(world, item="Desk")
    other = world.start("Leave request")
    reviewer(world, "clerk", "Purchase request")
    seen = run(world, "SELECT case_id FROM cases", who="clerk")["rows"]
    assert seen == [[mine]] and [other] not in seen
    for name in ("tasks", "history", "case_fields"):
        rows = run(world, f"SELECT DISTINCT workflow FROM {name}", who="clerk")["rows"]
        assert rows == [["Purchase request"]], name
    assert table(world, "SELECT value FROM case_fields WHERE field = 'item'", who="clerk") == [{"value": "Desk"}]
    run(world, "SELECT 1", who="manager", expect=403)
    world.post("manager", "/reports", {"name": "n", "sql": "SELECT 1"}, expect=403)


def test_a_report_cannot_reach_anything_else(world):  # noqa: F811
    for sql in (
        "SELECT * FROM users", "SELECT * FROM read_csv('/etc/passwd')", "DELETE FROM cases",
        "SELECT 1; SELECT 2", "SET memory_limit = '10GB'", "ATTACH 'x.db'", "not sql",
    ):
        run(world, sql, expect=422)


def test_a_slow_report_is_stopped(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(reporting, "TIMEOUT_SECONDS", 1)
    sql = "SELECT count(*) FROM range(1000000) a, range(1000000) b WHERE a.range * b.range = 7"
    assert "longer than" in run(world, sql, expect=422)["detail"]


def test_long_results_are_cut_off(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(reporting, "SHOWN_ROWS", 3)
    result = run(world, "SELECT * FROM range(10)")
    assert len(result["rows"]) == 3 and result["more"]


def test_export_to_csv_and_parquet(world):  # noqa: F811
    purchase(world, item="=HYPERLINK(1)")
    body = {"sql": "SELECT field, value FROM case_fields WHERE field IN ('item', 'amount') ORDER BY field"}

    def export(kind):
        response = world.api.client.post(
            "/reports/run", headers=world.people["admin"], json={**body, "format": kind}
        )
        assert response.status_code == 200, response.text
        assert f"report.{kind}" in response.headers["content-disposition"]
        return response.content

    rows = list(csv.reader(io.StringIO(export("csv").decode("utf-8-sig"))))
    assert rows[0] == ["field", "value"]
    assert rows[2] == ["item", "'=HYPERLINK(1)"]  # not run as a formula
    assert pq.read_table(io.BytesIO(export("parquet"))).column_names == ["field", "value"]


def test_saved_reports_belong_to_their_author(world):  # noqa: F811
    reviewer(world, "clerk", "Purchase request")
    reviewer(world, "other", "Purchase request")
    body = {"name": "Mine", "sql": "SELECT count(*) FROM cases"}
    report = world.post("clerk", "/reports", body)["report_id"]
    world.post("other", "/reports", {**body, "sql": "SELECT 2"}, expect=403)
    [seen] = world.get("other", "/reports")["saved"]
    assert seen["author"] == "clerk" and not seen["mine"]

    def delete(who):
        return world.api.client.delete(f"/reports/{report}", headers=world.people[who]).status_code

    assert delete("other") == 403
    assert world.post("clerk", "/reports", {**body, "sql": "SELECT 3"})["report_id"] == report
    assert delete("admin") == 200
    assert world.get("clerk", "/reports")["saved"] == []


# --- Backups and health ---


def test_backups_are_scheduled_recorded_and_test_restored(world, tmp_path, monkeypatch):  # noqa: F811
    destination = str(tmp_path / "backups")
    health = world.get("admin", "/admin/health")
    assert any("No scheduled backup" in w for w in health["warnings"])
    assert not ops.backup_due(db_manager)
    purchase(world)
    monkeypatch.setenv("APPROV_BACKUP", destination)
    assert ops.backup_due(db_manager)
    scheduled_backup(db_manager)
    assert not ops.backup_due(db_manager)  # one a day, whatever restarts
    result = world.post("admin", "/admin/db/drill")
    assert result["ok"] and result["cases"] == 1, result
    health = world.get("admin", "/admin/health")
    assert health["backup"]["last"]["copy"] == 1 and health["audit"]["ok"]
    assert not any("backup" in w.lower() for w in health["warnings"]), health["warnings"]
    checked = CliRunner().invoke(cli, ["drill", destination])
    assert checked.exit_code == 0 and "1 cases" in checked.output, checked.output

    for manifest in (tmp_path / "backups" / "manifests").iterdir():
        manifest.unlink()
    assert not world.post("admin", "/admin/db/drill")["ok"]
    assert "The last restore drill failed." in world.get("admin", "/admin/health")["warnings"]
    assert CliRunner().invoke(cli, ["drill", destination]).exit_code == 1


def test_a_failed_backup_is_reported(world, tmp_path, monkeypatch):  # noqa: F811
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    monkeypatch.setenv("APPROV_BACKUP", str(blocked))
    world.post("admin", "/admin/db/backup", expect=500)
    health = world.get("admin", "/admin/health")
    assert any("The last backup failed" in w for w in health["warnings"])
    assert ops.backup_due(db_manager)


# --- Retention ---


def upload(world, case, content):  # noqa: F811
    response = world.api.client.post(
        f"/workflows/{case}/attachments", headers=world.people["requester"],
        files={"file": ("quote.txt", content, "text/plain")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_retention_removes_the_data_of_old_finished_cases_only(world):  # noqa: F811
    old, recent, running = purchase(world), purchase(world), purchase(world)
    upload(world, old, b"only here")
    upload(world, old, b"shared")
    upload(world, recent, b"shared")
    for case in (old, recent):
        world.act("manager", case, "approve")
    age(old, days=100, finished_days=40)
    age(recent, days=100, finished_days=5)
    age(running, days=100)

    def stored():
        return sorted(p.read_bytes() for p in (db_manager.path / "attachments").iterdir())

    wf = world.ids["Purchase request"]
    url = f"/admin/retention/{wf}"
    assert world.get("admin", url, days=30)["expired"] == 1  # a preview changes nothing
    maintain(db_manager)
    assert stored() == [b"only here", b"shared"]  # no rule, nothing removed

    response = world.api.client.put(url, headers=world.people["admin"], json={"days": 30})
    assert response.json()["expired"] == 1
    maintain(db_manager)
    assert world.case(old)["form_data"] in ({}, "{}")
    assert world.case(recent)["form_data"] not in ({}, "{}")
    assert world.case(running)["form_data"] not in ({}, "{}")
    assert world.get("admin", f"/workflows/{old}/attachments") == []
    assert stored() == [b"shared"]  # another case still uses it
    actions = [a["action"] for a in world.get("admin", f"/workflows/{old}/audit")]
    assert actions[-1] == "Data removed" and "approve" in " ".join(actions).lower()
    assert world.get("admin", "/admin/audit/verify")["ok"]
    maintain(db_manager)  # once is enough
    assert [a["action"] for a in world.get("admin", f"/workflows/{old}/audit")] == actions


def test_a_file_that_could_not_be_deleted_is_tried_again(world, monkeypatch):  # noqa: F811
    case = purchase(world)
    upload(world, case, b"secret")
    world.act("manager", case, "approve")
    age(case, days=100, finished_days=40)
    ops.set_retention(db_manager, world.ids["Purchase request"], 30)
    delete = files.delete

    def broken(*args):
        raise OSError("storage is away")

    monkeypatch.setattr(files, "delete", broken)
    maintain(db_manager)
    assert list((db_manager.path / "attachments").iterdir())
    actions = [a["action"] for a in world.get("admin", f"/workflows/{case}/audit")]
    monkeypatch.setattr(files, "delete", delete)
    maintain(db_manager)
    assert not list((db_manager.path / "attachments").iterdir())
    assert [a["action"] for a in world.get("admin", f"/workflows/{case}/audit")] == actions


def test_nothing_is_sent_about_a_cleared_case(world):  # noqa: F811
    case = purchase(world)
    world.act("manager", case, "approve")
    age(case, days=100, finished_days=40)
    with db_manager.transaction() as tx:
        for job in tx.read("SELECT job_id FROM jobs WHERE instance_id = ?", (case,)):
            tx.update("jobs", job["job_id"], {"status": "failed"})
    ops.set_retention(db_manager, world.ids["Purchase request"], 30)
    maintain(db_manager)
    jobs = db_manager.execute_read("SELECT status FROM jobs WHERE instance_id = ?", (case,))
    assert jobs and {j["status"] for j in jobs} == {"cancelled"}


def test_a_past_date_does_not_borrow_a_later_holder(world):  # noqa: F811
    case = purchase(world)
    age(case, days=10)
    task = db_manager.execute_read_one("SELECT task_id FROM tasks WHERE status = 'open'")["task_id"]
    world.post("manager", f"/tasks/{task}/claim")
    sql = "SELECT assignee, roles FROM tasks WHERE step = 'manager'"
    then = str(now().date() - timedelta(days=5))
    assert table(world, sql, as_of=then) == [{"assignee": "not recorded", "roles": "not recorded"}]
    assert table(world, sql)[0]["assignee"] == "manager"


def test_a_past_date_shows_every_parallel_step_and_infinity_is_not_an_error(world):  # noqa: F811
    case = world.start("Supplier onboarding")
    world.act("requester", case, "submit", supplier="Acme", handles_data="No")
    both = [{"step": "finance, legal"}]
    assert table(world, "SELECT step FROM cases") == both
    assert table(world, "SELECT step FROM cases", as_of=str(now().date())) == both
    assert run(world, "SELECT 'inf'::DOUBLE AS x, '-inf'::DOUBLE AS y")["rows"] == [[None, None]]
