"""Read and check workflow definitions.

Version 2 is the format the engine runs. Definitions written for ApproV 1.x are
converted when read (``approv convert`` prints the result).
"""

from __future__ import annotations

import json
import re

import yaml

from approv import expr, forms
from approv.ai import agents
from approv.worktime import Calendar, parse_duration

FORMAT = 2
END, JOIN = "stop", "join"
# The task on which a person confirms an agent step's work.
REVIEW = "__review"
# With require: all, these end the step as soon as one person chooses them.
ENDS_AT_ONCE = ("reject", "send_back")
# type -> (required settings, optional settings)
TYPES = {
    "task": ({"actions"}, {"title", "roles", "users", "assign", "require", "due", "remind_after",
                           "escalate_after", "escalate_to", "allow_self_approval", "fields",
                           "hidden", "strict_reject", "allow_agents"}),
    "decision": (set(), {"routes", "table"}),
    "set": ({"next"}, {"values"}),
    "parallel": ({"branches", "next"}, {"join"}),
    "timer": ({"wait", "next"}, set()),
    "email": ({"next"}, {"to", "to_field", "subject", "body", "on_error", "retries", "smtp"}),
    "sms": ({"next"}, {"to", "to_field", "message", "on_error", "retries"}),
    "http": ({"url", "next"}, {"method", "headers", "body", "save_as", "on_error", "retries"}),
    "subworkflow": ({"workflow", "next"}, {"input", "output"}),
    "agent": ({"mode", "instructions", "review", "next"},
              {"title", "input", "attachments", "output", "save_as", "choices", "confidence", "auto",
               "on_reject", "due"}),
    "end": (set(), {"outcome"}),
}


class DefinitionError(ValueError):
    pass


def load(workflow_yaml: str, form_yaml: str | None = None) -> dict:
    """Parse, convert if needed, and check a definition."""
    try:
        config = yaml.safe_load(workflow_yaml)
        form = yaml.safe_load(form_yaml) if form_yaml else {}
    except yaml.YAMLError as e:
        raise DefinitionError(str(e)) from e
    if not isinstance(config, dict):
        raise DefinitionError("The workflow needs to be a mapping")
    if config.get("format") != FORMAT:
        config = convert(config, form if isinstance(form, dict) else {})
    check(config)
    if isinstance(form, dict):
        try:
            forms.check(form)
        except (ValueError, TypeError, AttributeError) as e:
            raise DefinitionError(f"Form: {e}") from e
        _check_agent_fields(config, form)
    return _with_reviews(config)


def review_step(name: str) -> str:
    return name + REVIEW


def _with_reviews(config: dict) -> dict:
    """Give each agent step the ordinary task on which people confirm its values."""
    steps = dict(config["steps"])
    for name, step in config["steps"].items():
        if step["type"] != "agent":
            continue
        actions = {"accept": step["next"]}
        if "on_reject" in step:
            actions["reject"] = step["on_reject"]
        task = {
            "type": "task", "title": f"Check: {step.get('title') or name}", "roles": step["review"],
            "actions": actions, "fields": list(agents.outputs(step)),
        }
        if "due" in step:
            task["due"] = step["due"]
        steps[review_step(name)] = task
    return {**config, "steps": steps}


def _check_agent_fields(config: dict, form: dict) -> None:
    """An agent's values go into form fields, and never decide where data is sent."""
    fields = (form.get("form") or {}).get("fields") or {}
    written: set[str] = set()
    for name, step in config["steps"].items():
        if step["type"] != "agent":
            continue
        unknown = sorted((set(agents.outputs(step)) | set(step.get("input", []))) - set(fields))
        if unknown:
            raise DefinitionError(f"Step '{name}' names fields the form does not have: {unknown}")
        written |= set(agents.outputs(step))
    written = _derived(config["steps"], written)
    for name, step in config["steps"].items():
        # Otherwise a document could tell the agent where to send the case.
        sent_to = []
        if step["type"] in ("email", "sms"):
            # As services._recipient chooses it.
            default = "email" if step["type"] == "email" else "phone"
            sent_to = [str(step["to"])] if step.get("to") else ["{%s}" % step.get("to_field", default)]
        elif step["type"] == "http":
            sent_to = [str(step.get("url") or "")]
        used = sorted(f for f in written if any(re.search(r"\{%s\b" % f, v) for v in sent_to))
        if used:
            raise DefinitionError(f"Step '{name}' takes its address from a field an agent fills in: {used}")
        if step["type"] == "subworkflow" and _mentions(step.get("input"), written):
            # The other workflow might send something to it.
            raise DefinitionError(
                f"Step '{name}' passes on a field an agent fills in, so that workflow cannot be checked here")


def _mentions(value, fields: set[str]) -> bool:
    text = json.dumps(value, default=str)
    return any(re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(f), text) for f in fields)


def _derived(steps: dict, written: set[str]) -> set[str]:
    """``written`` and every field a later step computes from one of them."""
    found = set(written)
    while True:
        before = len(found)
        for step in steps.values():
            if step["type"] == "set":
                found |= {k for k, v in (step.get("values") or {}).items() if _mentions(v, found)}
            elif step["type"] == "http" and step.get("save_as"):
                if _mentions([step.get("body"), step.get("url")], found):
                    found.add(step["save_as"])
        if len(found) == before:
            return found


# --- Checking ---


def check(config: dict) -> None:
    steps = config.get("steps")
    start = config.get("start")
    if not isinstance(steps, dict) or not isinstance(start, dict) or "next" not in start:
        raise DefinitionError("The workflow needs 'start' (with 'next') and 'steps'")
    _flag(config, "The workflow")
    _names(start.get("roles"), "'start' roles")
    try:
        Calendar(config.get("calendar"))
    except (ValueError, TypeError) as e:
        raise DefinitionError(str(e)) from e
    _routes(start["next"], steps, "start", in_branch=False)
    branch_steps = _branch_steps(steps)
    for name, step in steps.items():
        if name in (END, JOIN) or not isinstance(name, str) or "," in name or _is_taken(name, steps):
            raise DefinitionError(f"'{name}' cannot be used as a step name")
        _check_step(name, step, steps, name in branch_steps)
    _check_joins(start["next"], steps)


def _is_taken(name: str, steps: dict) -> bool:
    """Whether an agent step's review task needs this name."""
    owner = steps.get(name[:-len(REVIEW)]) if name.endswith(REVIEW) else None
    return isinstance(owner, dict) and owner.get("type") == "agent"


def route(routes, data: dict) -> tuple[str, str | None]:
    """The first route that applies: (target, label for the audit trail)."""
    if isinstance(routes, str):
        return routes, None
    for item in routes:
        if "if" not in item or expr.evaluate(item["if"], data):
            return item["to"], item.get("label")
    raise ValueError("No route applies")


def next_step(step: dict, action: str, data: dict) -> tuple[str, str | None]:
    """Where a task's action leads."""
    routes = step["actions"][action]
    chosen = route(routes, {**data, "action": action})
    # With strict_reject, rejecting must lead somewhere that not rejecting would not.
    if action == "reject" and step.get("strict_reject") and chosen[0] == route(routes, {**data, "action": ""})[0]:
        raise ValueError("This step has no reject path")
    return chosen


def editable(step: dict, values: dict) -> dict:
    """Keep what may be changed at this step. ``fields`` names them; comments always can.
    A field in ``hidden`` is not on the page, so it cannot be changed there."""
    values = {k: v for k, v in values.items() if k not in step.get("hidden", [])}
    if "fields" not in step:
        return values
    return {k: v for k, v in values.items() if k in step["fields"] or k == "comments"}


def targets(routes) -> list[str]:
    if isinstance(routes, str):
        return [routes]
    return [r.get("to") for r in routes or [] if isinstance(r, dict)]


def _step_targets(step: dict) -> list[str]:
    found = []
    for routes in (step.get("actions") or {}).values():
        found += targets(routes)
    for key in ("next", "routes", "on_error", "on_reject"):
        found += targets(step.get(key))
    table = step.get("table") or {}
    found += [row[-1] for row in table.get("rules", []) if isinstance(row, list) and row]
    found += [table["default"]] if "default" in table else []
    return found


def _branch_steps(steps: dict) -> set[str]:
    """Steps that run inside a parallel branch, where 'join' is allowed."""
    pending = []
    for step in steps.values():
        if isinstance(step, dict) and step.get("type") == "parallel":
            pending += step.get("branches") or []
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if isinstance(name, str) and name in steps and name not in seen:
            seen.add(name)
            step = steps[name]
            if isinstance(step, dict):
                pending += _step_targets(step)
    return seen


def _check_joins(first, steps: dict) -> None:
    """Refuse a path that reaches 'join' without having gone through a parallel step."""
    pending = [(target, False) for target in targets(first)]
    seen: set[tuple[str, bool]] = set()
    while pending:
        name, inside = pending.pop()
        if (name, inside) in seen or name not in steps:
            continue
        seen.add((name, inside))
        step = steps[name]
        following = _step_targets(step)
        if JOIN in following and not inside:
            raise DefinitionError(f"Step '{name}' can reach 'join' outside a parallel branch")
        pending += [(target, inside) for target in following]
        if step["type"] == "parallel":
            pending += [(branch, True) for branch in step["branches"]]


def _flag(settings: dict, where: str) -> None:
    if not isinstance(settings.get("allow_self_approval", False), bool):
        raise DefinitionError(f"{where} needs 'allow_self_approval' to be true or false")


def _names(value, where: str) -> None:
    if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
        raise DefinitionError(f"{where} needs to be a list of names")


def _routes(routes, steps: dict, name: str, in_branch: bool) -> None:
    if not isinstance(routes, str):
        if not isinstance(routes, list) or not routes or not all(isinstance(r, dict) for r in routes):
            raise DefinitionError(f"Step '{name}' needs a step name or a list of routes")
        for route in routes:
            if set(route) - {"if", "to", "label"} or not isinstance(route.get("to"), str):
                raise DefinitionError(f"Step '{name}' has a route that is not {{if, to, label}}")
            if "if" in route:
                _expression(route["if"], name)
        if "if" in routes[-1]:
            raise DefinitionError(f"Step '{name}' needs a last route without 'if'")
    for target in targets(routes):
        _target(target, steps, name, in_branch)


def _target(target, steps: dict, name: str, in_branch: bool) -> None:
    if target == JOIN and not in_branch:
        raise DefinitionError(f"Step '{name}' goes to 'join' outside a parallel branch")
    if target not in (END, JOIN) and target not in steps:
        raise DefinitionError(f"Step '{name}' goes to unknown step '{target}'")


def _expression(source, name: str) -> None:
    try:
        expr.parse(source)
    except expr.ExprError as e:
        raise DefinitionError(f"Step '{name}': {e}") from e


def _check_step(name: str, step, steps: dict, in_branch: bool) -> None:
    if not isinstance(step, dict) or step.get("type") not in TYPES:
        raise DefinitionError(f"Step '{name}' needs a type: one of {sorted(TYPES)}")
    required, optional = TYPES[step["type"]]
    missing = required - set(step)
    unknown = set(step) - required - optional - {"type"}
    if missing or unknown:
        raise DefinitionError(f"Step '{name}': missing {sorted(missing)}, unknown {sorted(unknown)}")
    kind = step["type"]
    for key in ("next", "on_error", "on_reject"):
        if key in step:
            _routes(step[key], steps, name, in_branch)
    if kind == "task":
        _check_task(name, step, steps, in_branch)
    elif kind == "decision":
        if ("routes" in step) == ("table" in step):
            raise DefinitionError(f"Step '{name}' needs either 'routes' or 'table'")
        if "routes" in step:
            _routes(step["routes"], steps, name, in_branch)
        else:
            _check_table(name, step["table"], steps, in_branch)
    elif kind == "parallel":
        branches = step["branches"]
        _names(branches, f"Step '{name}' branches")
        if not branches or len(set(branches)) != len(branches) or any(b not in steps for b in branches):
            raise DefinitionError(f"Step '{name}' needs different, existing branch steps")
        if step.get("join", "all") not in ("all", "any"):
            raise DefinitionError(f"Step '{name}' needs 'join' to be all or any")
    elif kind == "agent":
        _names(step["review"], f"Step '{name}' review")
        if not step["review"]:
            raise DefinitionError(f"Step '{name}' needs roles in 'review'")
        if "due" in step:
            _duration(step["due"], name)
        try:
            agents.check(name, step)
        except ValueError as e:
            raise DefinitionError(str(e)) from e
    elif kind == "timer":
        _duration(step["wait"], name)
    elif kind in ("set", "subworkflow"):
        for key in ("values", "input", "output"):
            mapping = step.get(key, {})
            if not isinstance(mapping, dict):
                raise DefinitionError(f"Step '{name}' needs '{key}' to be a mapping")
            for value in mapping.values():
                _expression(value, name)
    if not isinstance(step.get("retries", 0), int):
        raise DefinitionError(f"Step '{name}' needs 'retries' to be a number")


def _check_task(name: str, step: dict, steps: dict, in_branch: bool) -> None:
    _flag(step, f"Step '{name}'")
    if not isinstance(step.get("allow_agents", False), bool):
        raise DefinitionError(f"Step '{name}' needs 'allow_agents' to be true or false")
    for key in ("roles", "users", "escalate_to", "fields", "hidden"):
        _names(step.get(key), f"Step '{name}' {key}")
    if step.get("assign") not in (None, "starter"):
        raise DefinitionError(f"Step '{name}' can only 'assign: starter'")
    assigned = [bool(step.get("roles")), bool(step.get("users")), step.get("assign") == "starter"]
    if sum(assigned) > 1:
        raise DefinitionError(f"Step '{name}' needs only one of roles, users or assign")
    if step.get("require", "any") not in ("any", "all"):
        raise DefinitionError(f"Step '{name}' needs 'require' to be any or all")
    for key in ("due", "remind_after", "escalate_after"):
        if key in step:
            _duration(step[key], name)
    if bool(step.get("escalate_after")) != bool(step.get("escalate_to")):
        raise DefinitionError(f"Step '{name}' needs both 'escalate_after' and 'escalate_to'")
    actions = step["actions"]
    if not isinstance(actions, dict) or "save" in actions:
        raise DefinitionError(f"Step '{name}' needs 'actions' as a mapping, without 'save'")
    for routes in actions.values():
        _routes(routes, steps, name, in_branch)
    if step.get("require") == "all" and len(set(actions) - set(ENDS_AT_ONCE)) != 1:
        raise DefinitionError(
            f"Step '{name}' with 'require: all' needs one approving action besides {' and '.join(ENDS_AT_ONCE)}"
        )


def _check_table(name: str, table, steps: dict, in_branch: bool) -> None:
    if not isinstance(table, dict) or set(table) - {"columns", "rules", "default"}:
        raise DefinitionError(f"Step '{name}' needs a table with columns, rules and default")
    columns, rules = table.get("columns"), table.get("rules")
    _names(columns, f"Step '{name}' columns")
    if not columns or not isinstance(rules, list) or "default" not in table:
        raise DefinitionError(f"Step '{name}' needs columns, rules and a default")
    for row in rules:
        if not isinstance(row, list) or len(row) != len(columns) + 1:
            raise DefinitionError(f"Step '{name}': each rule needs one cell per column and a target")
        for column, cell in zip(columns, row):
            if cell != "*":
                _expression(cell_expression(column, cell), name)
        _target(row[-1], steps, name, in_branch)
    _target(table["default"], steps, name, in_branch)


def cell_expression(column: str, cell) -> str:
    """``"> 10"`` compares the column; any other value must equal it."""
    left = column if column.isidentifier() else f"field({column!r})"
    text = str(cell).strip()
    if isinstance(cell, str) and text.startswith(("==", "!=", ">", "<", "in ", "not in ")):
        return f"{left} {text}"
    return f"{left} == {cell!r}"


def _duration(value, name: str) -> None:
    try:
        parse_duration(value)
    except ValueError as e:
        raise DefinitionError(f"Step '{name}': {e}") from e


# --- Converting the 1.x format ---

_CHOICES = ("ExclusiveChoice", "MultiChoice", "MutexChoice")
_OPERATORS = {"Equal": "==", "GreaterThan": ">", "LessThan": "<",
              "GreaterThanOrEqual": ">=", "LessThanOrEqual": "<="}


def convert(old: dict, form: dict) -> dict:
    """Turn a 1.x definition and its form into version 2."""
    steps = old.get("workflow")
    if not isinstance(steps, dict) or "start" not in steps:
        raise DefinitionError("Workflow YAML needs a 'workflow' section with a 'start' step")
    _flag(old, "The workflow")
    for name, step in steps.items():
        _check_old_step(name, step, steps)
    actions = (form.get("form") or {}).get("actions") or {}
    new: dict = {}
    first = steps["start"]
    start = {"roles": list(first.get("role") or []), "next": "start"}
    try:
        for name, step in steps.items():
            if step["class"] == "Stop" and name == END:
                continue
            if name == "start" and not step.get("require_user_action") and step["class"] in ("Start", "Simple"):
                start["next"] = _first_output(step)
            elif step.get("require_user_action"):
                _convert_task(name, step, steps, actions, new)
            else:
                new[name] = _convert_automatic(step)
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise DefinitionError(f"Step '{name}' is incomplete: {e!r}") from e
    # "stop" named a step before; now it is always the end.
    config = {"format": FORMAT, "start": start, "steps": new}
    for key in ("name", "description", "allow_self_approval"):
        if key in old:
            config[key] = old[key]
    return config


def _check_old_step(name, step, steps) -> None:
    if not isinstance(step, dict) or "class" not in step:
        raise DefinitionError(f"Step '{name}' needs a class")
    _flag(step, f"Step '{name}'")
    roles = step.get("role")
    if roles is not None:
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise DefinitionError(f"Step '{name}' needs 'role' to be a list of role names")
    target = step.get("on_reject")
    if target is not None and not isinstance(target, str):
        raise DefinitionError(f"Step '{name}' needs 'on_reject' to be a step name")
    if target and target != END and target not in steps:
        raise DefinitionError(f"Step '{name}' rejects to unknown step '{target}'")


def _first_output(step: dict) -> str:
    return (step.get("outputs") or [END])[0] or END


def _free_name(wanted: str, steps: dict, new: dict) -> str:
    while wanted in steps or wanted in new:
        wanted += "_"
    return wanted


def _convert_task(name: str, step: dict, steps: dict, actions: dict, new: dict) -> None:
    task: dict = {"type": "task", "actions": {}}
    if step.get("role"):
        task["roles"] = list(step["role"])
    else:
        task["assign"] = "starter"
    if "allow_self_approval" in step:
        task["allow_self_approval"] = step["allow_self_approval"]
    after = None
    if step["class"] == "Cancel":
        after = _free_name(f"{name}__cancelled", steps, new)
        new[after] = _convert_automatic(step)
    elif step["class"] not in (*_CHOICES, "Simple", "Start", "Stop"):
        # A step that calls a service does so once the person has acted.
        after = _free_name(f"{name}__run", steps, new)
        new[after] = _convert_automatic(step)
    for action in actions:
        if action == "save":
            continue
        rejecting = action == "reject"
        if rejecting and step.get("on_reject"):
            task["actions"][action] = [{"to": step["on_reject"], "label": "Rejected"}]
            continue
        if rejecting:
            # Without on_reject, only a branch that looks at the action can reject.
            routes = _old_routes(step, None, stay=name) if step["class"] in _CHOICES else []
            if any("action" in r.get("if", "") for r in routes):
                task["actions"][action], task["strict_reject"] = routes, True
            continue
        if step["class"] in _CHOICES:
            routes = _old_routes(step, action, stay=name)
        else:
            target = after or _first_output(step)
            routes = [{"to": target, "label": "Simple step executed"}]
        # An action that could only ever stay here is not an action.
        if any(t != name for t in targets(routes)):
            task["actions"][action] = routes
    new[name] = task


def _convert_automatic(step: dict) -> dict:
    kind = step["class"]
    if kind in _CHOICES:
        return {"type": "decision", "routes": _old_routes(step, None)}
    if kind == "Cancel":
        return {"type": "end", "outcome": "cancelled"}
    if kind == "Stop":
        return {"type": "end"}
    following = _first_output(step)
    if kind in ("Start", "Simple") or (kind == "RESTCall" and not step.get("url")):
        return {"type": "set", "next": following}
    if kind == "RESTCall":
        new = {"type": "http", "url": step["url"], "next": following,
               "on_error": step.get("error_output", following)}
        for old_key, key in (("method", "method"), ("headers", "headers"),
                             ("body_template", "body"), ("response_field", "save_as")):
            if old_key in step:
                new[key] = step[old_key]
        return new
    if kind == "EmailNotify":
        new = {"type": "email", "next": following, "on_error": following,
               "to_field": step.get("to_field", "email"),
               "subject": step.get("subject_template", "Workflow Notification"),
               "body": step.get("body_template", "You have a workflow update.")}
        smtp = {k: v for k, v in step.items() if k.startswith("smtp_")}
        if smtp:
            new["smtp"] = smtp
        return new
    if kind == "SMSNotify":
        return {"type": "sms", "next": following, "on_error": following,
                "to_field": step.get("to_field", "phone"),
                "message": step.get("message_template", "Workflow notification")}
    raise DefinitionError(f"Unknown step class: {kind}")


def _old_condition(condition: dict) -> str:
    attribute, op, value = condition["attribute"], condition["operator"], condition["value"]
    left = attribute if str(attribute).isidentifier() else f"field({str(attribute)!r})"
    right = repr(value if isinstance(value, (bool, int, float, str, list, type(None))) else str(value))
    if op == "Contains":
        return f"{right} in {left}"
    if op == "InList":
        return f"{left} in {right}"
    if op not in _OPERATORS:
        raise DefinitionError(f"Unknown operator: {op}")
    return f"{left} {_OPERATORS[op]} {right}"


def _old_routes(step: dict, action: str | None, stay: str | None = None) -> list[dict]:
    """The branches of a choice step. With ``action`` given, settle what depends on it.

    ``stay`` is where a step a person acts on goes when it has no default: 1.x
    left the case where it was if no condition matched.
    """
    routes: list[dict] = []

    def settle(conditions: list[dict], any_of: bool) -> tuple[bool, str | None]:
        """(can match, expression); no expression means it always matches."""
        remaining = []
        for condition in conditions:
            if action is not None and condition["attribute"] == "action":
                true = expr.evaluate(_old_condition(condition), {"action": action})
                if true and any_of:
                    return True, None
                if not true and not any_of:
                    return False, None
            else:
                remaining.append(_old_condition(condition))
        if not remaining:
            return not any_of, None
        return True, (" or " if any_of else " and ").join(remaining)

    if step["class"] == "ExclusiveChoice":
        conditions = step["conditions"]
        branches = [(n, c["next_status"], [c], False) for n, c in conditions.items() if n != "default"]
        fallback = conditions.get("default", stay)
        if fallback is None:
            raise KeyError("default")
        default = (fallback, "Decision made: default")
        label = "Decision made: "
    else:
        any_of = step["class"] == "MutexChoice"
        branches = [(n, g["next_status"], g.get("conditions", []), any_of)
                    for n, g in step.get("condition_groups", {}).items()]
        default = (step.get("default_output") or step["outputs"][0], f"{step['class']}: default")
        label = "At least one condition met: " if any_of else "All conditions met: "
    for name, target, conditions, any_of in branches:
        matches, expression = settle(conditions, any_of)
        if not matches:
            continue
        route = {"to": target, "label": label + str(name)}
        if expression is None:
            return routes + [route]
        routes.append({"if": expression, **route})
    return routes + [{"to": default[0], "label": default[1]}]
