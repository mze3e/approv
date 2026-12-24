"""Run workflow cases.

A case holds *tokens*, each on one step; a parallel step splits one token into
several. Everything a case is waiting for (a person, a timer, a service call, a
child case) is a row in the store, and every change happens inside one
transaction, so a restart loses nothing. The engine itself calls no service:
it records jobs, which the worker runs.
"""

from __future__ import annotations

import json
import os
from datetime import datetime

from approv import ai, expr
from approv import definition as definitions
from approv.definition import END, JOIN, cell_expression
from approv.worktime import Calendar

MAX_MOVES = 200
MAX_DEPTH = 5
SERVICES = ("email", "sms", "http")
DEFAULT_RETRIES = 3


class CaseError(ValueError):
    """The case cannot move as asked."""


def now() -> datetime:
    from approv.db import now as db_now

    return db_now()


def current_version(tx, wf_def_id: int, published_by: int | None = None) -> dict:
    """The version matching the definition as it is now, adding it if needed."""
    saved = tx.get("workflow_definitions", wf_def_id)
    latest = tx.read_one(
        "SELECT * FROM workflow_versions WHERE wf_def_id = ? ORDER BY number DESC LIMIT 1", (wf_def_id,)
    )
    content = {k: saved[k] for k in ("workflow_yaml", "form_yaml", "seed_data_json")}
    if latest and all(latest[k] == v for k, v in content.items()):
        return latest
    number = latest["number"] + 1 if latest else 1
    version_id = tx.insert("workflow_versions", {
        "wf_def_id": wf_def_id, "number": number, "published_by": published_by, **content,
    })
    return tx.get("workflow_versions", version_id)


def start_case(tx, wf_def_id: int, user_id: int, role: str = "", data: dict | None = None,
               parent: tuple[dict, str] | None = None) -> int:
    version = current_version(tx, wf_def_id)
    config = definitions.load(version["workflow_yaml"], version["form_yaml"])
    seed = json.loads(version["seed_data_json"]) if version["seed_data_json"] else {}
    depth = parent[0]["depth"] + 1 if parent else 0
    if depth > MAX_DEPTH:
        raise CaseError("Sub-workflows are nested too deeply")
    instance_id = tx.insert("workflow_instances", {
        "wf_def_id": wf_def_id, "version_id": version["version_id"], "current_status": "start",
        "form_data": json.dumps({**seed, **(data or {})}), "started_by": user_id, "status": "running",
        "state_json": json.dumps({"tokens": {}, "forks": {}, "seq": 0}), "depth": depth,
        "parent_id": parent[0]["instance_id"] if parent else None,
        "parent_token": parent[1] if parent else None,
    })
    case = Case(tx, instance_id, user_id, role, config)
    case.record("start", "Workflow Initiated")
    case.record("start", "Started")
    token = case.new_token(None)
    target, _ = definitions.route(config["start"]["next"], case.data)
    case.move(token, target, "start")
    case.save()
    return instance_id


class Case:
    def __init__(self, tx, instance_id: int, user_id: int | None = None, role: str = "",
                 config: dict | None = None):
        self.tx = tx
        self.row = tx.get("workflow_instances", instance_id)
        self.instance_id = instance_id
        self.user_id = user_id
        self.role = role
        self.on_behalf: tuple[int, str] | None = None  # who the user is standing in for
        if config is None:
            version = tx.get("workflow_versions", self.row["version_id"])
            config = definitions.load(version["workflow_yaml"], version["form_yaml"])
        self.config = config
        self.calendar = Calendar(config.get("calendar"))
        self.data = json.loads(self.row["form_data"])
        self.state = json.loads(self.row["state_json"])
        self.finished: str | None = None  # the status once the case ends
        self.outcome: str | None = None
        self.moves = 0

    # --- Bookkeeping ---

    def record(self, step: str, action: str, description: str = "", system: bool = False):
        self.tx.insert("audit_trail", {
            "instance_id": self.instance_id, "status": step, "action": action, "description": description,
            "user_id": None if system else self.user_id, "role_name": "" if system else self.role,
        })

    def save(self):
        if self.row["completed_at"] is not None:
            return  # already written as finished
        steps = sorted({t["step"] for t in self.state["tokens"].values()})
        first = self.tx.read_one(
            "SELECT roles_json FROM tasks WHERE instance_id = ? AND status = 'open' ORDER BY task_id LIMIT 1",
            (self.instance_id,),
        )
        roles = json.loads(first["roles_json"]) if first else []
        current = END if self.finished else ", ".join(steps)
        self.data["status"] = current
        self.tx.update("workflow_instances", self.instance_id, {
            "current_status": current, "form_data": json.dumps(self.data),
            "state_json": json.dumps(self.state), "status": self.finished or "running",
            "outcome": self.outcome, "assigned_role": roles[0] if roles else None,
            "completed_at": now() if self.finished else None,
        })
        if self.finished and self.row["parent_id"]:
            self._resume_parent()

    def new_token(self, fork: str | None) -> str:
        self.state["seq"] += 1
        token = str(self.state["seq"])
        self.state["tokens"][token] = {"step": "start", "fork": fork}
        return token

    def _open_tasks(self, token: str) -> list[dict]:
        return self.tx.read(
            "SELECT * FROM tasks WHERE instance_id = ? AND token_id = ? AND status = 'open' ORDER BY task_id",
            (self.instance_id, token),
        )

    def _job(self, token: str, step: str, kind: str, run_at: datetime | None = None,
             task_id: int | None = None, payload: dict | None = None, max_attempts: int = 1):
        self.tx.insert("jobs", {
            "instance_id": self.instance_id, "token_id": token, "task_id": task_id, "kind": kind,
            "step": step, "run_at": run_at or now(), "status": "pending", "attempts": 0,
            "max_attempts": max_attempts, "payload_json": json.dumps(payload or {}), "last_error": "",
        })

    def _drop(self, token: str):
        """Cancel everything a token waits for."""
        for task in self._open_tasks(token):
            self._close_task(task, "cancelled")
        for job in self.tx.read(
            "SELECT job_id FROM jobs WHERE instance_id = ? AND token_id = ? "
            "AND status IN ('pending', 'running', 'failed')",
            (self.instance_id, token),
        ):
            self.tx.update("jobs", job["job_id"], {"status": "cancelled"})
        for child in self.tx.read(
            "SELECT instance_id FROM workflow_instances WHERE parent_id = ? AND parent_token = ? "
            "AND completed_at IS NULL", (self.instance_id, token),
        ):
            Case(self.tx, child["instance_id"], self.user_id, self.role).cancel(by_parent=True)
        self.state["tokens"].pop(token, None)

    def _close_task(self, task: dict, status: str, action: str | None = None,
                    on_behalf_of: int | None = None):
        self.tx.update("tasks", task["task_id"], {
            "on_behalf_of": on_behalf_of,
            "status": status, "action": action, "completed_at": now(),
            "completed_by": self.user_id if status == "done" else None,
        })
        for job in self.tx.read(
            "SELECT job_id FROM jobs WHERE task_id = ? AND status IN ('pending', 'running', 'failed')",
            (task["task_id"],),
        ):
            self.tx.update("jobs", job["job_id"], {"status": "cancelled"})

    # --- Moving ---

    def move(self, token: str, target: str, source: str):
        """Take ``token`` to ``target`` and on, until it has to wait."""
        while True:
            if self.finished or token not in self.state["tokens"]:
                return
            self.moves += 1
            if self.moves > MAX_MOVES:
                raise CaseError("Workflow definition loops without waiting for a user")
            if target == JOIN:
                return self._join(token)
            if target == END:
                return self.finish("completed", "completed", "Workflow stopped")
            step = self.config["steps"][target]
            self.state["tokens"][token]["step"] = source = target
            self.data["status"] = target
            kind = step["type"]
            if kind == "end":
                outcome = step.get("outcome", "completed")
                status = "cancelled" if outcome == "cancelled" else "completed"
                return self.finish(status, outcome, "Workflow cancelled" if status == "cancelled"
                                   else "Workflow stopped")
            if kind == "set":
                for name, value in step.get("values", {}).items():
                    self.data[name] = expr.evaluate(value, self.data)
                target, _ = definitions.route(step["next"], self.data)
                self.record(source, "Simple step executed")
            elif kind == "decision":
                target, label = self._decide(step)
                self.record(source, label or "Decision made")
            elif kind == "parallel":
                return self._split(token, target, step)
            elif kind == "task":
                return self._create_tasks(token, target, step)
            elif kind == "timer":
                return self._job(token, target, "timer", self.calendar.add(now(), step["wait"]))
            elif kind in SERVICES:
                return self._job(token, target, kind, max_attempts=1 + step.get("retries", DEFAULT_RETRIES))
            elif kind == "agent":
                if ai.available():
                    return self._job(token, target, "agent", max_attempts=1 + DEFAULT_RETRIES)
                self.record(target, "AI is off", "A person fills this in", system=True)
                target = definitions.review_step(target)
            else:
                return self._start_child(token, target, step)

    def _decide(self, step: dict) -> tuple[str, str | None]:
        if "routes" in step:
            return definitions.route(step["routes"], self.data)
        table = step["table"]
        for number, row in enumerate(table["rules"], 1):
            cells = zip(table["columns"], row[:-1])
            if all(c == "*" or expr.evaluate(cell_expression(column, c), self.data) for column, c in cells):
                return row[-1], f"Decision made: rule {number}"
        return table["default"], "Decision made: default"

    def _split(self, token: str, name: str, step: dict):
        parent = self.state["tokens"].pop(token)["fork"]
        self.state["seq"] += 1
        fork = f"f{self.state['seq']}"
        self.state["forks"][fork] = {
            "step": name, "parent": parent, "join": step.get("join", "all"), "waiting": len(step["branches"]),
        }
        self.record(name, "Branches started", ", ".join(step["branches"]), system=True)
        tokens = [(self.new_token(fork), branch) for branch in step["branches"]]
        for child, branch in tokens:
            self.state["tokens"][child]["step"] = branch
        for child, branch in tokens:
            self.move(child, branch, name)

    def _join(self, token: str):
        fork_id = self.state["tokens"].pop(token)["fork"]
        fork = self.state["forks"][fork_id]
        fork["waiting"] -= 1
        if fork["join"] == "all" and fork["waiting"]:
            return
        for other in [t for t in self.state["tokens"] if self._inside(t, fork_id)]:
            self._drop(other)
        del self.state["forks"][fork_id]
        self.record(fork["step"], "Branches joined", system=True)
        merged = self.new_token(fork["parent"])
        self.state["tokens"][merged]["step"] = fork["step"]
        target, _ = definitions.route(self.config["steps"][fork["step"]]["next"], self.data)
        self.move(merged, target, fork["step"])

    def _inside(self, token: str, fork_id: str) -> bool:
        fork = self.state["tokens"][token]["fork"]
        while fork is not None:
            if fork == fork_id:
                return True
            fork = self.state["forks"][fork]["parent"]
        return False

    def finish(self, status: str, outcome: str, action: str):
        for token in list(self.state["tokens"]):
            self._drop(token)
        self.state["forks"] = {}
        self.finished, self.outcome = status, outcome
        self.data["status"] = END
        self.record(END, action)
        if os.environ.get("SMTP_HOST") and not self.row["depth"]:
            self._job("", END, "finished", max_attempts=1 + DEFAULT_RETRIES)

    def cancel(self, by_parent: bool = False):
        if self.row["completed_at"] is not None:
            raise CaseError("Workflow is already completed")
        if by_parent:
            self.row["parent_id"] = None  # the parent is already moving on
        self.finish("cancelled", "cancelled", "Workflow cancelled")
        self.save()

    # --- People ---

    def _create_tasks(self, token: str, name: str, step: dict):
        allow_self = step.get("allow_self_approval", self.config.get("allow_self_approval", False))
        roles = step.get("roles") or []
        self.state["seq"] += 1  # tells apart the tasks of one visit to a step
        common = {
            "activation": self.state["seq"],
            "instance_id": self.instance_id, "wf_def_id": self.row["wf_def_id"], "token_id": token,
            "step": name, "allow_self": 1 if allow_self else 0, "status": "open",
            "due_at": self.calendar.add(now(), step["due"]) if "due" in step else None,
        }
        assignments = []
        if step.get("users"):
            for username in step["users"]:
                user = self.tx.read_one("SELECT user_id FROM users WHERE username = ?", (username,))
                if not user:
                    raise CaseError(f"Step '{name}' names an unknown user: {username}")
                assignments.append(([], user["user_id"]))
        elif roles:
            groups = [[r] for r in roles] if step.get("require") == "all" else [roles]
            assignments = [(group, None) for group in groups]
        else:
            assignments = [([], self.row["started_by"])]
        for task_roles, assignee in assignments:
            task_id = self.tx.insert("tasks", {
                **common, "roles_json": json.dumps(task_roles), "assignee_id": assignee,
            })
            if os.environ.get("SMTP_HOST"):
                self._job(token, name, "notify", task_id=task_id, max_attempts=1 + DEFAULT_RETRIES)
            if "remind_after" in step:
                self._job(token, name, "remind", self.calendar.add(now(), step["remind_after"]), task_id)
            if "escalate_after" in step:
                self._job(token, name, "escalate", self.calendar.add(now(), step["escalate_after"]), task_id)

    def complete_task(self, task: dict, action: str, values: dict):
        """Apply a person's action to their task."""
        token, name = task["token_id"], task["step"]
        step = self.config["steps"][name]
        actions = step["actions"]
        if action != "save" and action not in actions:
            if action == "reject":
                raise CaseError(f"Step '{name}' has no reject path")
            raise CaseError(f"Step '{name}' has no action '{action}'")
        self.data.update(values)
        self.data["action"] = action
        if self.on_behalf:
            self.record(name, "Acted for someone", f"On behalf of {self.on_behalf[1]}")
        if self.data.get("comments"):
            self.record(name, "Commented", self.data["comments"])
            self.data["comments"] = ""
        if action == "save":
            self.record(name, "Saved")
            return self.save()
        target, label = definitions.next_step(step, action, self.data)
        self.record(name, label or f"Chose {action}")
        if target == name:
            return self.save()  # nothing to do yet: the task stays
        remaining = [t for t in self._open_tasks(token) if t["task_id"] != task["task_id"]]
        waits_for_all = step.get("require") == "all" and action not in definitions.ENDS_AT_ONCE
        self._close_task(task, "done", action, self.on_behalf[0] if self.on_behalf else None)
        if waits_for_all and remaining:
            return self.save()
        for other in remaining:
            self._close_task(other, "cancelled")
        self.move(token, target, name)
        self.save()

    # --- Jobs and child cases ---

    def job_succeeded(self, job: dict, result: dict | None = None, note: str = ""):
        step = self.config["steps"][job["step"]]
        if result and step.get("save_as"):
            self.data[step["save_as"]] = result["response"]
        self.record(job["step"], note or "Timer elapsed", system=True)
        target, _ = definitions.route(step["next"], self.data)
        self.move(job["token_id"], target, job["step"])
        self.save()

    def agent_finished(self, job: dict, values: dict, note: str, sure: bool = False):
        """Keep an agent's values and go on, to a person unless the step allows otherwise."""
        name = job["step"]
        step = self.config["steps"][name]
        self.data.update(values)
        self.record(name, "Agent filled in" if values else "Agent gave no answer", note, system=True)
        if values and sure and step.get("auto"):
            target, _ = definitions.route(step["next"], self.data)
        else:
            target = definitions.review_step(name)
        self.move(job["token_id"], target, name)
        self.save()

    def job_gave_up(self, job: dict, note: str) -> bool:
        """Follow ``on_error`` if the step has one; an agent's work goes to a person."""
        if job["kind"] == "agent":
            self.agent_finished(job, {}, note)
            return True
        self.record(job["step"], note, system=True)
        step = self.config["steps"][job["step"]]
        if "on_error" not in step:
            return False
        target, _ = definitions.route(step["on_error"], self.data)
        self.move(job["token_id"], target, job["step"])
        self.save()
        return True

    def escalate(self, task: dict):
        step = self.config["steps"][task["step"]]
        roles = json.loads(task["roles_json"])
        added = [r for r in step["escalate_to"] if r not in roles]
        # Whoever it was assigned to keeps it; the new roles may act too, so a claim ends.
        self.tx.update("tasks", task["task_id"], {
            "roles_json": json.dumps(roles + added), "claimed_by": None,
        })
        if os.environ.get("SMTP_HOST"):
            self._job(task["token_id"], task["step"], "notify", task_id=task["task_id"],
                      max_attempts=1 + DEFAULT_RETRIES)
        self.record(task["step"], "Escalated", ", ".join(step["escalate_to"]), system=True)

    def _start_child(self, token: str, name: str, step: dict):
        child = self.tx.read_one(
            "SELECT wf_def_id FROM workflow_definitions WHERE name = ? AND is_active = 1", (step["workflow"],)
        )
        if not child:
            raise CaseError(f"Step '{name}' needs an active workflow called '{step['workflow']}'")
        data = {k: expr.evaluate(v, self.data) for k, v in step.get("input", {}).items()}
        self.record(name, "Sub-workflow started", step["workflow"], system=True)
        # Written first, so that a child ending at once finds its parent waiting.
        self.tx.update("workflow_instances", self.instance_id, {
            "state_json": json.dumps(self.state), "form_data": json.dumps(self.data),
        })
        start_case(self.tx, child["wf_def_id"], self.row["started_by"], data=data,
                   parent=(self.row, token))
        fresh = self.tx.get("workflow_instances", self.instance_id)
        if fresh["state_json"] != json.dumps(self.state):
            self._reload(fresh)

    def _reload(self, row: dict):
        self.row = row
        self.state = json.loads(row["state_json"])
        self.data = json.loads(row["form_data"])
        if row["completed_at"] is not None:
            self.finished, self.outcome = row["status"], row["outcome"]

    def _resume_parent(self):
        parent = Case(self.tx, self.row["parent_id"], self.user_id, self.role)
        token = self.row["parent_token"]
        if parent.row["completed_at"] is not None or token not in parent.state["tokens"]:
            return
        name = parent.state["tokens"][token]["step"]
        step = parent.config["steps"][name]
        source = {**self.data, "child_outcome": self.outcome}
        for key, value in step.get("output", {}).items():
            parent.data[key] = expr.evaluate(value, source)
        parent.data["child_outcome"] = self.outcome
        parent.record(name, "Sub-workflow finished", self.outcome or "", system=True)
        target, _ = definitions.route(step["next"], parent.data)
        parent.move(token, target, name)
        parent.save()
