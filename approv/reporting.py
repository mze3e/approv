"""Reports: SQL over a private copy of the cases the reader may report on.

A query never touches the store. The rows the reader is allowed to see are
copied into a throwaway in-memory database, which has no access to files or the
network and holds no passwords, and the query runs there.
"""

from __future__ import annotations

import csv
import io
import json
import math
import threading
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from approv.access import ADMIN_ROLE, AUDIT_PERMISSION
from approv.db import Database, now

SHOWN_ROWS = 2_000
EXPORTED_ROWS = 200_000
TIMEOUT_SECONDS = 30

TABLES = {
    "cases": {
        "case_id": "BIGINT", "workflow": "VARCHAR", "status": "VARCHAR", "outcome": "VARCHAR",
        "step": "VARCHAR", "started_by": "VARCHAR", "started_at": "TIMESTAMP",
        "completed_at": "TIMESTAMP", "hours": "DOUBLE", "parent_case_id": "BIGINT",
    },
    "tasks": {
        "task_id": "BIGINT", "case_id": "BIGINT", "workflow": "VARCHAR", "step": "VARCHAR",
        "status": "VARCHAR", "action": "VARCHAR", "roles": "VARCHAR", "assignee": "VARCHAR",
        "completed_by": "VARCHAR", "created_at": "TIMESTAMP", "due_at": "TIMESTAMP",
        "completed_at": "TIMESTAMP", "hours": "DOUBLE", "overdue": "BOOLEAN",
    },
    "history": {
        "case_id": "BIGINT", "workflow": "VARCHAR", "step": "VARCHAR", "action": "VARCHAR",
        "description": "VARCHAR", "username": "VARCHAR", "at": "TIMESTAMP",
    },
    "case_fields": {"case_id": "BIGINT", "workflow": "VARCHAR", "field": "VARCHAR", "value": "VARCHAR"},
    "about": {"as_of": "TIMESTAMP"},
}

BUILTIN = [
    {
        "key": "stuck",
        "name": "Where requests get stuck",
        "description": "Time spent waiting at each step, longest first.",
        "sql": """SELECT workflow, step,
  count(*) FILTER (WHERE status = 'open') AS waiting_now,
  count(*) FILTER (WHERE status = 'done') AS done,
  round(median(hours) FILTER (WHERE status = 'done'), 1) AS median_hours,
  round(quantile_cont(hours, 0.9) FILTER (WHERE status = 'done'), 1) AS slowest_tenth_hours,
  round(max(hours) FILTER (WHERE status = 'open'), 1) AS oldest_waiting_hours,
  count(*) FILTER (WHERE overdue) AS late,
  round(sum(hours), 1) AS total_hours
FROM tasks WHERE status IN ('open', 'done')
GROUP BY workflow, step ORDER BY total_hours DESC""",
    },
    {
        "key": "cycle_time",
        "name": "Cycle time",
        "description": "How long a case takes from start to finish.",
        "sql": """SELECT workflow, count(*) AS started,
  count(*) FILTER (WHERE status = 'running') AS running,
  count(*) FILTER (WHERE status = 'completed') AS completed,
  count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
  round(median(hours) FILTER (WHERE status = 'completed'), 1) AS median_hours,
  round(quantile_cont(hours, 0.9) FILTER (WHERE status = 'completed'), 1) AS slowest_tenth_hours
FROM cases GROUP BY workflow ORDER BY started DESC""",
    },
    {
        "key": "overdue",
        "name": "Overdue tasks",
        "description": "Open tasks past their due time.",
        "sql": """SELECT case_id, workflow, step, coalesce(assignee, roles) AS waiting_on, due_at,
  round(date_diff('minute', due_at, (SELECT as_of FROM about)) / 60.0, 1) AS hours_late
FROM tasks WHERE status = 'open' AND overdue ORDER BY due_at""",
    },
    {
        "key": "workload",
        "name": "Workload",
        "description": "Open work per person or role, and what each finished in 30 days.",
        "sql": """SELECT CASE WHEN status = 'done' THEN completed_by
            ELSE coalesce(assignee, 'unclaimed: ' || roles) END AS who,
  count(*) FILTER (WHERE status = 'open') AS open_tasks,
  count(*) FILTER (WHERE status = 'open' AND overdue) AS late,
  count(*) FILTER (WHERE status = 'done'
                   AND completed_at >= (SELECT as_of FROM about) - INTERVAL 30 DAY) AS done_in_30_days
FROM tasks WHERE status IN ('open', 'done')
GROUP BY who HAVING open_tasks > 0 OR done_in_30_days > 0 ORDER BY open_tasks DESC, who""",
    },
]


class ReportError(ValueError):
    pass


def workflows_for(user) -> list[int] | None:
    """The workflows ``user`` may report on: ``None`` for all, empty for none."""
    if ADMIN_ROLE in user.roles or AUDIT_PERMISSION in user.permissions:
        return None
    return sorted(wf for wf, held in user.workflow_permissions.items() if AUDIT_PERMISSION in held)


def moment(as_of: date | None) -> datetime:
    """The end of the day asked about, in UTC, or now."""
    if as_of is None:
        return now()
    return min(datetime.combine(as_of, time()) + timedelta(days=1, seconds=-1), now())


def dataset(db: Database, user, as_of: date | None = None) -> dict[str, pd.DataFrame]:
    """The rows ``user`` may report on, as they stood at the end of ``as_of``."""
    allowed = workflows_for(user)
    if allowed == []:
        raise ReportError("You may not report on any workflow")
    scope = "" if allowed is None else f" AND i.wf_def_id IN ({', '.join(str(int(w)) for w in allowed)})"
    at = moment(as_of)
    read = db.store.query

    cases = read(f"""
        SELECT i.instance_id AS case_id, d.name AS workflow,
          CASE WHEN i.completed_at > $1 THEN 'running' ELSE i.status END AS status,
          CASE WHEN i.completed_at > $1 THEN NULL ELSE i.outcome END AS outcome,
          i.current_status AS step, u.username AS started_by, i.created_at AS started_at,
          CASE WHEN i.completed_at > $1 THEN NULL ELSE i.completed_at END AS completed_at,
          date_diff('second', i.created_at, least(coalesce(i.completed_at, $1), $1)) / 3600.0 AS hours,
          i.parent_id AS parent_case_id
        FROM workflow_instances i
        JOIN workflow_definitions d ON d.wf_def_id = i.wf_def_id
        LEFT JOIN users u ON u.user_id = i.started_by
        WHERE i.created_at <= $1{scope} ORDER BY i.instance_id""", [at])

    tasks = read(f"""
        SELECT t.task_id, t.instance_id AS case_id, d.name AS workflow, t.step,
          CASE WHEN t.completed_at > $1 THEN 'open' ELSE t.status END AS status,
          CASE WHEN t.completed_at > $1 THEN NULL ELSE t.action END AS action,
          t.roles_json AS roles, a.username AS assignee,
          CASE WHEN t.completed_at > $1 THEN NULL ELSE c.username END AS completed_by,
          t.created_at, t.due_at,
          CASE WHEN t.completed_at > $1 THEN NULL ELSE t.completed_at END AS completed_at,
          date_diff('second', t.created_at, least(coalesce(t.completed_at, $1), $1)) / 3600.0 AS hours,
          coalesce(t.due_at < least(coalesce(t.completed_at, $1), $1), false) AS overdue
        FROM tasks t
        JOIN workflow_instances i ON i.instance_id = t.instance_id
        JOIN workflow_definitions d ON d.wf_def_id = i.wf_def_id
        LEFT JOIN users a ON a.user_id = coalesce(t.claimed_by, t.assignee_id)
        LEFT JOIN users c ON c.user_id = t.completed_by
        WHERE t.created_at <= $1{scope} ORDER BY t.task_id""", [at])
    if as_of is not None:
        # Who holds a task is only stored as it is now. Say so where that changed since.
        changed = {(r["instance_id"], r["status"]) for r in read(
            "SELECT instance_id, status FROM audit_trail WHERE created_at > $1 "
            "AND action IN ('Claimed', 'Released', 'Reassigned', 'Escalated')", [at])}
        for task in tasks:
            if (task["case_id"], task["step"]) in changed:
                task["assignee"], task["roles"] = "not recorded", '["not recorded"]'
    for task in tasks:
        task["roles"] = ", ".join(json.loads(task["roles"] or "[]"))

    history = read(f"""
        SELECT h.instance_id AS case_id, d.name AS workflow, h.status AS step, h.action,
          h.description, u.username, h.created_at AS at
        FROM audit_trail h
        JOIN workflow_instances i ON i.instance_id = h.instance_id
        JOIN workflow_definitions d ON d.wf_def_id = i.wf_def_id
        LEFT JOIN users u ON u.user_id = h.user_id
        WHERE h.created_at <= $1{scope} ORDER BY h.audit_id""", [at])

    fields = []
    if as_of is None:
        rows = read(f"""
            SELECT i.instance_id AS case_id, d.name AS workflow, i.form_data
            FROM workflow_instances i JOIN workflow_definitions d ON d.wf_def_id = i.wf_def_id
            WHERE true{scope} ORDER BY i.instance_id""")
        # Only the cases already read, not one started in between.
        known = {case["case_id"] for case in cases}
        for row in (r for r in rows if r["case_id"] in known):
            for name, value in json.loads(row["form_data"] or "{}").items():
                if value is not None and not isinstance(value, str):
                    value = json.dumps(value)
                fields.append({
                    "case_id": row["case_id"], "workflow": row["workflow"], "field": name, "value": value,
                })
    else:
        # The step a case waited at then, not the one it is at now.
        last = {entry["case_id"]: entry["step"] for entry in history}
        waiting: dict[int, set[str]] = {}
        for task in tasks:
            if task["status"] == "open":
                waiting.setdefault(task["case_id"], set()).add(task["step"])
        for case in cases:
            if case["status"] == "running":
                steps = ", ".join(sorted(waiting.get(case["case_id"], ())))
                case["step"] = steps or last.get(case["case_id"])

    rows = {"cases": cases, "tasks": tasks, "history": history, "case_fields": fields,
            "about": [{"as_of": at}]}
    return {
        name: pd.DataFrame(rows[name], columns=list(columns), dtype=object)
        for name, columns in TABLES.items()
    }


def _sandbox(data: dict[str, pd.DataFrame]):
    conn = duckdb.connect(config={
        "enable_external_access": False, "autoinstall_known_extensions": False,
        "autoload_known_extensions": False, "python_enable_replacements": False,
        "memory_limit": "512MB", "threads": 2,
    })
    try:
        for name, columns in TABLES.items():
            spec = ", ".join(f'"{column}" {kind}' for column, kind in columns.items())
            conn.execute(f"CREATE TABLE {name} ({spec})")
            if len(data[name]):
                conn.register("incoming", data[name])
                casts = ", ".join(f'CAST("{column}" AS {kind})' for column, kind in columns.items())
                conn.execute(f"INSERT INTO {name} SELECT {casts} FROM incoming")
                conn.unregister("incoming")
        conn.execute("SET lock_configuration = true")
    except BaseException:
        conn.close()
        raise
    return conn


def run(data: dict[str, pd.DataFrame], sql: str, limit: int = SHOWN_ROWS) -> tuple[pa.Table, bool]:
    """Run one SELECT. Returns at most ``limit`` rows and whether there were more."""
    conn = _sandbox(data)
    timer = threading.Timer(TIMEOUT_SECONDS, conn.interrupt)
    try:
        statements = conn.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise ReportError("Write one SELECT statement")
        timer.start()
        table = conn.sql(statements[0].query).limit(limit + 1).to_arrow_table()
    except duckdb.InterruptException:
        raise ReportError(f"The query took longer than {TIMEOUT_SECONDS} seconds")
    except duckdb.Error as e:
        raise ReportError(str(e))
    finally:
        timer.cancel()
        conn.close()
    return table.slice(0, limit), table.num_rows > limit


def _plain(value):
    if isinstance(value, datetime):
        return value.isoformat(" ", "seconds")
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def as_rows(table: pa.Table) -> list[list]:
    columns = [column.to_pylist() for column in table.columns]
    return [[_plain(value) for value in row] for row in zip(*columns)]


def _safe_cell(value):
    """Stop a spreadsheet from running text that looks like a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_csv(table: pa.Table) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([_safe_cell(name) for name in table.column_names])
    writer.writerows([_safe_cell(v) for v in row] for row in as_rows(table))
    return out.getvalue().encode("utf-8-sig")


def to_parquet(table: pa.Table) -> bytes:
    out = io.BytesIO()
    pq.write_table(table, out)
    return out.getvalue()
