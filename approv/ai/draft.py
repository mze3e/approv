"""Turn a description into a designer draft. A person reviews it and publishes it.

The model fills in the designer's own choices and nothing else, so a draft can
hold only what the designer can build: no code, web calls or mail servers.
"""

from __future__ import annotations

import json

from approv import ai, designer

MAX_PROMPT = 4000

SYSTEM = """You design an approval workflow for ApproV from a person's description.

The workflow starts with the requester filling in a form. The steps you list
happen after that, in order. Rejecting at an approval step ends the request.

- Use only roles from this list: {roles}
- People who can be named in a step: only usernames the description mentions.
- Give a step only_if when it applies to some requests only, for example a
  second approval above an amount. The field it compares must be in your fields.
- who is "role", "users" or "starter". For kind "email", set "to" to an address
  or to {{field_name}} of a field that holds one.
- Ask for no more fields than the process needs.
- sample holds one realistic answer for every field, used to test the draft.
- notes says briefly what you assumed or could not express.

If a current draft is given, change it as the description asks and keep the rest."""


def _text(description: str = "") -> dict:
    return {"type": "string", **({"description": description} if description else {})}


def _list(item: dict) -> dict:
    return {"type": "array", "items": item}


def _schema(roles: list[str]) -> dict:
    role = {"type": "string", "enum": roles}
    column = ai.strict({
        "title": _text(), "type": {"type": "string", "enum": ["text", "number", "checkbox"]},
        "total_into": ai.optional(_text("Label of the number field this column adds up into")),
    })
    condition = ai.strict({
        "field": _text("Label of the field compared"),
        "op": {"type": "string", "enum": list(designer.OPERATORS)}, "value": _text(),
    })
    field = ai.strict({
        "title": _text("The label people see"),
        "type": {"type": "string", "enum": list(designer.FIELD_TYPES)},
        "required": {"type": "boolean"}, "choices": _list(_text()), "columns": _list(column),
    })
    step = ai.strict({
        "title": _text(), "kind": {"type": "string", "enum": ["approval", "task", "email"]},
        "who": {"type": "string", "enum": ["role", "users", "starter"]},
        "roles": _list(role), "users": _list(_text()), "everyone_must_approve": {"type": "boolean"},
        "due_working_days": {"type": "integer"}, "may_change": _list(_text("Field labels")),
        "may_send_back": {"type": "boolean"}, "only_if": ai.optional(condition),
        "to": ai.optional(_text()), "subject": ai.optional(_text()), "body": ai.optional(_text()),
    })
    return ai.strict({
        "name": _text(), "description": _text(), "starter_roles": _list(role),
        "fields": _list(field), "steps": _list(step), "notes": _text(),
        "sample": _list(ai.strict({"field": _text("Field label"), "value": _text()})),
    })


def _model(answer: dict) -> tuple[dict, dict]:
    """``(designer model, sample answers)`` from the model's reply."""
    fields, names = [], {}
    for item in answer["fields"]:
        name = designer.slug(item["title"])
        names[item["title"]] = names[name] = name
    for item in answer["fields"]:
        kind = designer.FIELD_TYPES[item["type"]]
        field = {"name": names[item["title"]], "title": item["title"], "type": kind,
                 "required": item["required"]}
        if item["choices"] and kind in ("selectbox", "multiselect"):
            field["options"] = item["choices"]
        if kind == "table":
            columns, totals = {}, {}
            for column in item["columns"]:
                key = designer.slug(column["title"])
                columns[key] = {"title": column["title"], "type": column["type"]}
                if column["total_into"]:
                    totals[key] = names.get(column["total_into"], column["total_into"])
            field["columns"] = columns
            if totals:
                field["totals"] = totals
        fields.append(field)

    steps = []
    for item in answer["steps"]:
        step = {"title": item["title"], "kind": item["kind"]}
        if item["kind"] == "email":
            step.update(to=item["to"] or "", subject=item["subject"] or "", body=item["body"] or "")
        else:
            step["who"] = item["who"]
            if item["who"] == "role":
                step["roles"] = item["roles"]
                step["everyone"] = item["everyone_must_approve"]
            elif item["who"] == "users":
                step["users"] = item["users"]
            step["due_days"] = max(item["due_working_days"], 0)
            step["edit"] = [names[f] for f in item["may_change"] if f in names]
            if item["kind"] == "approval":
                step["send_back"] = item["may_send_back"]
        if item["only_if"]:
            step["only_if"] = {**item["only_if"], "field": names.get(item["only_if"]["field"], "")}
        steps.append(step)

    model = {"name": answer["name"], "description": answer["description"], "fields": fields, "steps": steps}
    if answer["starter_roles"]:
        model["starter_roles"] = answer["starter_roles"]
    sample = {}
    kinds = {f["name"]: f["type"] for f in fields}
    for item in answer["sample"]:
        name = names.get(item["field"])
        if name:
            sample[name] = _answer(item["value"], kinds[name])
    return model, sample


def _answer(value: str, kind: str):
    if kind == "number_input":
        try:
            return float(value)
        except ValueError:
            return None
    if kind == "checkbox":
        return value.strip().lower() in ("yes", "true", "1")
    if kind == "multiselect":
        return [v.strip() for v in value.split(",") if v.strip()]
    if kind == "table":
        try:
            rows = json.loads(value)
        except ValueError:
            return []
        return rows if isinstance(rows, list) else []
    return value


def _keep_settings(model: dict, current: dict | None) -> None:
    """Carry over field settings the model is not asked about, so an edit keeps them."""
    before = {f["name"]: f for f in (current or {}).get("fields", []) if f.get("name")}
    names = {f["name"] for f in model["fields"]}
    for field in model["fields"]:
        old = before.get(field["name"])
        if not old or old.get("type") != field["type"]:
            continue
        if old.get("section"):
            field["section"] = old["section"]
        if old.get("options_from") and not field.get("options"):
            field["options_from"] = old["options_from"]
        if old.get("shown_when") and old["shown_when"].get("field") in names:
            field["shown_when"] = old["shown_when"]


def draft(description: str, roles: list[str], people: set[str], current: dict | None = None,
          try_out=None) -> dict:
    """A checked draft: ``{model, sample, notes, ...}``.

    ``try_out(workflow_yaml, form_yaml, sample)`` runs the test run. A draft that
    cannot be built or run is sent back to the model once, with the reason.
    """
    if not roles:
        raise ValueError("Create a role first: nobody could approve anything")
    content = [ai.text("Description:\n" + description[:MAX_PROMPT])]
    if current:
        content.append(ai.text("Current draft:\n" + json.dumps(current, ensure_ascii=False)))
    system = SYSTEM.format(roles=", ".join(roles))
    schema = _schema(roles)
    for attempt in (1, 2):
        answer = ai.ask(system, content, schema).data
        try:
            model, sample = _model(answer)
            _keep_settings(model, current)
            unknown = sorted({u for s in model["steps"] for u in s.get("users", [])} - people)
            if unknown:
                raise ValueError(f"No such users: {', '.join(unknown)}")
            named = {r for s in model["steps"] for r in s.get("roles", [])} | set(model.get("starter_roles", []))
            wrong = sorted(named - set(roles))
            if wrong:
                raise ValueError(f"No such roles: {', '.join(wrong)}")
            workflow_yaml, form_yaml = designer.build(model)
            result = {"model": model, "notes": str(answer.get("notes") or ""),
                      "workflow_yaml": workflow_yaml, "form_yaml": form_yaml}
            if try_out:
                result["path"], result["outcome"] = try_out(workflow_yaml, form_yaml, sample)
            return result
        except (ValueError, KeyError, TypeError) as e:
            if attempt == 2:
                raise ValueError(f"The draft does not work yet: {e}") from e
            content.append(ai.text(f"That draft failed: {e}\nDraft again, correcting this."))
