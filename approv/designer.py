"""Build a workflow and its form from plain choices, and draw any workflow.

The designer keeps its choices inside the workflow YAML (``designer:``), so a
workflow it made can be opened in it again, unless the YAML was edited by hand.
"""

from __future__ import annotations

import re

import yaml

FIELD_TYPES = {
    "Short text": "text_input", "Long text": "text_area", "Number": "number_input", "Date": "date_input",
    "Yes/no tick": "checkbox", "Choice": "selectbox", "Several choices": "multiselect",
    "Rows of items": "table",
}
# How a condition reads -> (expression operator, the operator that means "skip").
OPERATORS = {
    "is more than": (">", "<="), "is at least": (">=", "<"), "is less than": ("<", ">="),
    "is at most": ("<=", ">"), "is": ("==", "!="), "is not": ("!=", "=="),
}
RESERVED = ("stop", "join", "request", "approved", "rejected", "status", "action", "comments")


def empty() -> dict:
    return {"name": "", "description": "", "fields": [], "steps": []}


def slug(text: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    return name if name[:1].isalpha() else f"f_{name}".rstrip("_")


def _expression(condition: dict, fields: dict) -> tuple[str, str]:
    """``(field name, expression that is true when it can be left out)``."""
    name = condition.get("field")
    if name not in fields:
        raise ValueError(f"A condition uses '{name}', which is not a field")
    if condition.get("op") not in OPERATORS:
        raise ValueError(f"Choose how '{fields[name]['title']}' is compared")
    value = condition.get("value")
    kind = fields[name]["type"]
    if kind in ("table", "multiselect"):
        raise ValueError(f"'{fields[name]['title']}' holds several answers, so a condition cannot compare it")
    if kind == "number_input":
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"'{fields[name]['title']}' is compared with a number")
        value = int(value) if value.is_integer() else value
    elif kind == "checkbox":
        value = str(value).strip().lower() in ("yes", "true", "1", "ticked")
    else:
        value = str(value if value is not None else "")
    return name, value


def _fields(model: dict) -> dict:
    fields: dict[str, dict] = {}
    for field in model.get("fields") or []:
        title = str(field.get("title") or "").strip()
        if not title:
            raise ValueError("Every field needs a label")
        name = field.get("name") or slug(title)
        if name in RESERVED or name in fields or not name.isidentifier():
            raise ValueError(f"Use another label than '{title}': it is taken")
        kind = field.get("type", "text_input")
        if kind not in FIELD_TYPES.values():
            raise ValueError(f"'{title}' has an unknown type")
        if kind in ("selectbox", "multiselect") and not (field.get("options") or field.get("options_from")):
            raise ValueError(f"'{title}' needs some choices")
        if kind == "table" and not field.get("columns"):
            raise ValueError(f"'{title}' needs columns")
        fields[name] = {**field, "name": name, "title": title, "type": kind}
    if not fields:
        raise ValueError("Add at least one field for people to fill in")
    return fields


def _form(model: dict, fields: dict, needed: set[str]) -> dict:
    spec = {"status": {"title": "Status", "type": "text_input", "editable": False}}
    totals = {t for f in fields.values() for t in (f.get("totals") or {}).values()}
    sections: dict[str, list[str]] = {}
    for name, field in fields.items():
        item = {"title": field["title"], "type": field["type"]}
        for key in ("options", "options_from", "columns", "totals"):
            if field.get(key):
                item[key] = field[key]
        if (field.get("required") or name in needed) and name not in totals:
            item["required"] = True
        shown = field.get("shown_when")
        if shown:
            other, value = _expression(shown, fields)
            item["show_if"] = f"{other} {OPERATORS[shown['op']][0]} {value!r}"
        spec[name] = item
        if field.get("section"):
            sections.setdefault(field["section"], []).append(name)
    spec["comments"] = {"title": "Comments", "type": "text_area"}
    actions = {key: {"title": title} for key, title in (
        ("save", "Save"), ("submit", "Submit"), ("approve", "Approve"), ("done", "Done"),
        ("send_back", "Send back"), ("reject", "Reject"),
    )}
    form = {"fields": spec, "actions": actions, "permissions": {}}
    if sections:
        rest = [n for n in spec if not any(n in names for names in sections.values())]
        form["sections"] = [{"title": title, "fields": names} for title, names in sections.items()]
        form["sections"].append({"title": "Other", "fields": rest})
    return {"form": form}


def build(model: dict) -> tuple[str, str]:
    """``(workflow YAML, form YAML)`` for the designer's choices. Raises ``ValueError``."""
    if not str(model.get("name") or "").strip():
        raise ValueError("Give the workflow a name")
    fields = _fields(model)
    steps = model.get("steps") or []
    if not steps:
        raise ValueError("Add at least one step after the request")

    ids, needed = [], set()
    for number, step in enumerate(steps, 1):
        name = slug(step.get("title") or "") or f"step_{number}"
        while name in ids or name in RESERVED:
            name += "_"
        ids.append(name)
        if step.get("only_if"):
            needed.add(_expression(step["only_if"], fields)[0])

    def onwards(index: int):
        """Where to go from step ``index`` on, leaving out steps whose condition says so."""
        routes = []
        for name, step in zip(ids[index:], steps[index:]):
            condition = step.get("only_if")
            if not condition:
                routes.append({"to": name})
                break
            field, value = _expression(condition, fields)
            # "not (opposite)" keeps the step when an ordering comparison has no value.
            opposite = OPERATORS[condition["op"]][1]
            keep = f"not ({field} {opposite} {value!r})"
            if opposite == "!=":  # no answer differs from everything, so say it outright
                keep = f"{field} == None or {field} == '' or {keep}"
            routes.append({"if": keep, "to": name})
        else:
            routes.append({"to": "approved"})
        return routes[0]["to"] if "if" not in routes[0] else routes

    built = {"request": {"type": "task", "title": "Fill in the request", "assign": "starter",
                         "actions": {"submit": onwards(0)}}}
    for index, (name, step) in enumerate(zip(ids, steps)):
        kind = step.get("kind", "approval")
        title = str(step.get("title") or f"Step {index + 1}")
        if kind == "email":
            to = str(step.get("to") or "").strip()
            if not to:
                raise ValueError(f"'{title}': say who gets the e-mail")
            built[name] = {
                "type": "email", "to": to, "subject": step.get("subject") or title,
                "body": step.get("body") or title, "next": onwards(index + 1), "on_error": onwards(index + 1),
            }
            continue
        task = {"type": "task", "title": title}
        who = step.get("who", "role")
        if who == "role":
            if not step.get("roles"):
                raise ValueError(f"'{title}': choose a role")
            task["roles"] = list(step["roles"])
            if step.get("everyone"):
                task["require"] = "all"
        elif who == "users":
            if not step.get("users"):
                raise ValueError(f"'{title}': choose who does it")
            task["users"] = list(step["users"])
        else:
            task["assign"] = "starter"
        task["fields"] = [f for f in step.get("edit") or [] if f in fields]
        if step.get("due_days"):
            days = int(step["due_days"])
            task["due"] = f"{days}wd"
            if days > 1:
                task["remind_after"] = f"{days - 1}wd"
        if kind == "task":
            task["actions"] = {"done": onwards(index + 1)}
        else:
            task["actions"] = {"approve": onwards(index + 1), "reject": "rejected"}
            if step.get("send_back"):
                task["actions"]["send_back"] = "request"
        built[name] = task
    built["approved"] = {"type": "end", "outcome": "approved"}
    built["rejected"] = {"type": "end", "outcome": "rejected"}
    workflow = {
        "format": 2, "name": model["name"].strip(), "description": model.get("description") or "",
        "start": {"next": "request"}, "steps": built, "designer": model,
    }
    if model.get("starter_roles"):
        workflow["start"]["roles"] = list(model["starter_roles"])
    dump = lambda value: yaml.safe_dump(value, sort_keys=False, allow_unicode=True)  # noqa: E731
    return dump(workflow), dump(_form(model, fields, needed))


def parse(workflow_yaml: str, form_yaml: str) -> dict | None:
    """The designer's choices behind a definition, or ``None`` if it was not (only) made here."""
    try:
        model = yaml.safe_load(workflow_yaml).get("designer")
        if model and build(model) == (workflow_yaml, form_yaml):
            return model
    except (yaml.YAMLError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


# --- Drawing ---


def _quote(text) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def diagram(config: dict, current: list[str] = ()) -> str:
    """A checked definition as Graphviz DOT; ``current`` steps are highlighted."""
    lines = ["digraph {", "rankdir=TB;", 'node [shape=box, style="rounded", fontsize=11];',
             "edge [fontsize=9];", '"__start" [label="Start", shape=circle];']
    used = set()

    def edges(source: str, routes, label: str = ""):
        routes = [{"to": routes}] if isinstance(routes, str) else routes
        for route in routes:
            text = " ".join(filter(None, [label, f"[{route['if']}]" if "if" in route else ""]))
            used.add(route["to"])
            lines.append(f"{_quote(source)} -> {_quote(route['to'])} [label={_quote(text)}];")

    edges("__start", config["start"]["next"])
    for name, step in config["steps"].items():
        kind = step["type"]
        title = step.get("title") or name
        who = step.get("roles") or step.get("users") or (["requester"] if step.get("assign") else [])
        label = f"{title}\n{', '.join(who)}" if kind == "task" else f"{title} ({kind})" if kind != "end" \
            else str(step.get("outcome", "completed"))
        extra = ', style="rounded,filled", fillcolor="#ffe08a"' if name in current else ""
        shape = {"end": "oval", "decision": "diamond"}.get(kind, "box")
        lines.append(f"{_quote(name)} [label={_quote(title if kind == 'decision' else label)}, "
                     f"shape={shape}{extra}];")
        for action, routes in (step.get("actions") or {}).items():
            edges(name, routes, action)
        for key in ("next", "routes"):
            if key in step:
                edges(name, step[key])
        if "on_error" in step and step["on_error"] != step.get("next"):
            edges(name, step["on_error"], "on error")
        for branch in step.get("branches", []):
            edges(name, branch)
        table = step.get("table")
        if table:
            for row in table["rules"]:
                edges(name, row[-1], "rule")
            edges(name, table["default"], "default")
    for special, label in (("stop", "End"), ("join", "Join")):
        if special in used:
            lines.append(f"{_quote(special)} [label={_quote(label)}, shape=oval];")
    return "\n".join(lines + ["}"])
