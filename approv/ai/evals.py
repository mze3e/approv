"""Score the AI features against a made-up test set, with whichever model is configured."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import yaml

from approv import ai, designer, reporting
from approv.ai import agents, draft, query

CASES = Path(__file__).with_name("eval_cases.yaml")


def load() -> dict:
    return yaml.safe_load(CASES.read_text())


def sample_data() -> dict[str, pd.DataFrame]:
    """A small, fixed set of report rows for the question cases."""
    at = datetime(2026, 7, 1, 12)
    rows: dict[str, list[dict]] = {name: [] for name in reporting.TABLES}
    rows["about"] = [{"as_of": at}]
    cases = [("Purchase", "running", 120), ("Purchase", "completed", 40), ("Purchase", "completed", 900),
             ("Leave", "running", 7), ("Leave", "completed", 15)]
    for number, (workflow, status, amount) in enumerate(cases, 1):
        started = at - timedelta(days=10 - number)
        done = status == "completed"
        rows["cases"].append({
            "case_id": number, "workflow": workflow, "status": status, "outcome": "approved" if done else None,
            "step": "stop" if done else "manager", "started_by": "sam", "started_at": started,
            "completed_at": at if done else None, "hours": 24.0 * number,
        })
        rows["tasks"].append({
            "task_id": number, "case_id": number, "workflow": workflow,
            "step": "finance" if number == 3 else "manager", "status": "done" if done else "open",
            "action": "approve" if done else None, "roles": "APPROVER", "assignee": None,
            "completed_by": ("kim" if number < 5 else "lee") if done else None, "created_at": started,
            "due_at": at - timedelta(days=1) if number == 1 else None, "completed_at": at if done else None,
            "hours": 500.0 if number == 3 else 5.0, "overdue": number == 1,
        })
        rows["case_fields"].append(
            {"case_id": number, "workflow": workflow, "field": "amount", "value": str(amount)}
        )
    return {
        name: pd.DataFrame(rows[name], columns=list(columns), dtype=object)
        for name, columns in reporting.TABLES.items()
    }


def _same(found, wanted) -> bool:
    if isinstance(wanted, str) and isinstance(found, str):
        return " ".join(found.lower().split()) == " ".join(wanted.lower().split())
    return found == wanted


def _agent(spec: dict, case: dict) -> str | None:
    data = {"notes": case.get("notes", "")}
    files = [("document.txt", case["file"].encode())] if "file" in case else []
    result = agents.run(spec["step"], data, files)
    wrong = {k: result["values"].get(k) for k, v in case["expect"].items() if not _same(result["values"].get(k), v)}
    return f"got {wrong}" if wrong else None


def _approves(model: dict, wanted: dict) -> bool:
    """An approval step for the role, applying exactly when it should."""
    kinds = {f["name"]: f["type"] for f in model["fields"]}
    labels = {f["name"]: f"{f['name']} {f.get('title') or ''}".lower() for f in model["fields"]}
    for step in model["steps"]:
        if step.get("kind") != "approval" or wanted["role"] not in step.get("roles", []):
            continue
        found, expected = step.get("only_if"), wanted.get("only_if")
        if not expected and not found:
            return True
        if expected and found and found["op"] == expected["op"] and kinds.get(found["field"]) == "number_input":
            if not any(word in labels[found["field"]] for word in expected["field"]):
                continue
            try:
                if float(found["value"]) == float(expected["value"]):
                    return True
            except ValueError:
                pass
    return False


def _draft(spec: dict, case: dict) -> str | None:
    model = draft.draft(case["prompt"], spec["roles"], set())["model"]
    missing = [w["role"] for w in case["approvals"] if not _approves(model, w)]
    if missing:
        return f"no right approval step for {missing}"
    designer.build(model)
    return None


def _rows(data: dict, sql: str) -> list[list]:
    table, _ = reporting.run(data, sql)
    return sorted(reporting.as_rows(table), key=repr)


def _ask(spec: dict, case: dict) -> str | None:
    data = sample_data()
    answer = query.question(case["question"], data)
    wanted = _rows(data, case["sql"])
    found = _rows(data, answer["sql"])
    # Each expected row must be among the answers; columns beside those asked for are fine.
    left = list(found)
    for expected in wanted:
        match = next((row for row in left if all(value in row for value in expected)), None)
        if match is None:
            return f"got {found[:5]}, expected {wanted[:5]}"
        left.remove(match)
    return f"got {len(found)} rows, expected {len(wanted)}" if left else None


RUNNERS = {"extract": _agent, "classify": _agent, "recommend": _agent, "draft": _draft, "ask": _ask}


def run(only: str | None = None) -> list[dict]:
    """One result per case: ``{feature, name, hostile, passed, problem}``."""
    results = []
    for feature, spec in load().items():
        if only and feature != only:
            continue
        for case in spec["cases"]:
            try:
                problem = RUNNERS[feature](spec, case)
            except (ai.AIError, ValueError) as e:
                problem = str(e)
            results.append({"feature": feature, "name": case["name"], "hostile": bool(case.get("hostile")),
                            "passed": problem is None, "problem": problem})
    return results
