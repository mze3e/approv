"""A question in plain words becomes one SELECT over the report tables.

The model is given the tables and the names of workflows, steps and fields the
reader may already see, never any row. The query then runs where every report
runs: a private copy of that reader's own rows, with no files or network.
"""

from __future__ import annotations

import json

from approv import ai, reporting

MAX_QUESTION = 1000
MAX_NAMES = 200

SYSTEM = """You write DuckDB SQL that answers a question about workflow cases.

Tables:
{tables}

- Write exactly one SELECT statement. Times are UTC; hours are elapsed hours.
- "Now" is (SELECT as_of FROM about), not now() or current_date.
- cases.status is running, completed or cancelled; cases.outcome is how it
  ended, for example approved or rejected. tasks.status is open, done or cancelled.
- A form answer is a row of case_fields; value is text, so use TRY_CAST for numbers.
- explanation says in a sentence or two what the query counts, including any
  assumption you made about the question.
- If these tables cannot answer it, set sql to "" and say why."""

SCHEMA = ai.strict({"sql": {"type": "string"}, "explanation": {"type": "string"}})


def names(data: dict) -> dict:
    """The workflow, step and field names in the reader's own rows."""
    found = {}
    for label, table, column in (
        ("workflows", "cases", "workflow"), ("steps", "tasks", "step"), ("fields", "case_fields", "field"),
    ):
        found[label] = sorted({str(v) for v in data[table][column].dropna()})[:MAX_NAMES]
    return found


def question(text: str, data: dict) -> dict:
    """``{sql, explanation, model}`` for a question, over the reader's rows ``data``."""
    tables = "\n".join(
        f"{table}({', '.join(f'{column} {kind}' for column, kind in columns.items())})"
        for table, columns in reporting.TABLES.items()
    )
    content = [ai.text(
        "Names in use, as data:\n" + json.dumps(names(data), ensure_ascii=False)
        + "\n\nQuestion:\n" + text[:MAX_QUESTION]
    )]
    reply = ai.ask(SYSTEM.format(tables=tables), content, SCHEMA)
    return {"sql": str(reply.data.get("sql") or ""),
            "explanation": str(reply.data.get("explanation") or ""), "model": reply.model}
