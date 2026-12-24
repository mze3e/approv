"""Try a definition: run one case inside a transaction that is then thrown away."""

from __future__ import annotations

import uuid

from approv.engine import SERVICES, Case, start_case

LIMIT = 100


class _Discard(Exception):
    pass


def run(db, workflow_yaml: str, form_yaml: str, values: dict, user_id: int) -> tuple[list[str], str]:
    """``(what happened, how it ended)`` when the starter gives ``values`` and everyone approves.

    Nothing is saved, no service is called and timers elapse at once.
    """
    path: list[str] = []
    try:
        with db.transaction() as tx:
            wf_def_id = tx.insert("workflow_definitions", {
                "name": f"test-{uuid.uuid4().hex}", "workflow_yaml": workflow_yaml, "form_yaml": form_yaml,
            })
            case_id = start_case(tx, wf_def_id, user_id)
            given = False
            for _ in range(LIMIT):
                if tx.get("workflow_instances", case_id)["completed_at"]:
                    break
                # Sub-workflows have higher case numbers.
                task = tx.read_one(
                    "SELECT * FROM tasks WHERE instance_id >= ? AND status = 'open' ORDER BY task_id LIMIT 1",
                    (case_id,),
                )
                if task:
                    case = Case(tx, task["instance_id"], user_id)
                    step = case.config["steps"][task["step"]]
                    action = _way_forward(step["actions"])
                    who = ", ".join(step.get("roles") or step.get("users") or ["the requester"])
                    path.append(f"{step.get('title') or task['step']}: {who} chooses {action}")
                    case.complete_task(task, action, {} if given else values)
                    given = True
                    continue
                marks = ", ".join(f"'{k}'" for k in (*SERVICES, "timer"))
                job = tx.read_one(
                    f"SELECT * FROM jobs WHERE instance_id >= ? AND status = 'pending' AND kind IN ({marks}) "
                    "ORDER BY job_id LIMIT 1", (case_id,),
                )
                if not job:
                    break
                tx.update("jobs", job["job_id"], {"status": "done"})
                what = "wait passes" if job["kind"] == "timer" else f"{job['kind']} (not sent)"
                path.append(f"{job['step']}: {what}")
                Case(tx, job["instance_id"]).job_succeeded(job, {"response": {}}, "Test run")
            case = tx.get("workflow_instances", case_id)
            outcome = case["outcome"] if case["completed_at"] else f"still waiting at {case['current_status']}"
            raise _Discard
    except _Discard:
        return path, outcome


def _way_forward(actions: dict) -> str:
    for preferred in ("submit", "approve", "done"):
        if preferred in actions:
            return preferred
    return next((a for a in actions if a not in ("reject", "send_back")), next(iter(actions)))
