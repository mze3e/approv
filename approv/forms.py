"""Form behaviour beyond single fields: sections, show/hide, rows, lookups, required answers.

Pure functions over the parsed form YAML, shared by the API and the web page.
"""

from __future__ import annotations

import json

from approv import expr

SELECTS = ("radio", "selectbox", "multiselect", "select_slider")
COLUMN_TYPES = ("text", "number", "checkbox")
MAX_ROWS = 200
# Actions that need no answers: the person is not passing the request on.
NO_ANSWERS_NEEDED = ("save", "reject", "send_back")


class FormError(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


def check(form: dict) -> None:
    """Refuse a form that uses the settings above wrongly. Raises ``ValueError``."""
    body = form.get("form") or {}
    fields = body.get("fields") or {}
    if not isinstance(fields, dict):
        raise ValueError("Form fields need to be a mapping")
    totals = set()
    for name, field in fields.items():
        field = field or {}
        if "show_if" in field:
            expr.parse(field["show_if"])
        source = field.get("options_from")
        if source is not None and not (source == "users" or str(source).startswith(("role:", "list:"))):
            raise ValueError(f"Field '{name}': options_from is users, role:NAME or list:NAME")
        if field.get("type") == "table":
            columns = field.get("columns")
            if not isinstance(columns, dict) or not columns or any(
                (c or {}).get("type", "text") not in COLUMN_TYPES for c in columns.values()
            ):
                raise ValueError(f"Field '{name}' needs columns of type text, number or checkbox")
            for column, target in (field.get("totals") or {}).items():
                if (columns.get(column) or {}).get("type") != "number" or target not in fields:
                    raise ValueError(f"Field '{name}': totals add a number column into another field")
                totals.add(target)
    for section in body.get("sections") or []:
        unknown = [f for f in (section.get("fields") or []) if f not in fields]
        if unknown:
            raise ValueError(f"Section '{section.get('title')}' names unknown fields: {unknown}")


def fields_of(form: dict) -> dict:
    return {name: field or {} for name, field in (form.get("form", {}).get("fields") or {}).items()}


def computed(fields: dict) -> set[str]:
    """Fields that a table's totals fill in."""
    return {target for f in fields.values() for target in (f.get("totals") or {}).values()}


def visible(fields: dict, data: dict) -> set[str]:
    """The fields shown for ``data``. A hidden field counts as unanswered."""
    shown = set(fields)
    for _ in range(len(fields) + 1):
        known = {k: (v if k in shown or k not in fields else None) for k, v in data.items()}
        now_shown = {
            name for name, field in fields.items()
            if "show_if" not in field or expr.evaluate(field["show_if"], known)
        }
        if now_shown == shown:
            break
        shown = now_shown
    return shown


def options(read, form: dict, wf_def_id: int) -> dict[str, list[str]]:
    """The choices of fields that look them up, for one workflow. ``read`` runs a query."""
    found = {}
    for name, field in fields_of(form).items():
        source = field.get("options_from")
        if not source:
            continue
        kind, _, argument = str(source).partition(":")
        if kind == "users":
            rows = read("SELECT username AS v FROM users WHERE is_active = 1 ORDER BY username")
        elif kind == "role":
            rows = read(
                """SELECT DISTINCT u.username AS v FROM users u
                   JOIN (SELECT user_id, role_id, 0 AS wf_def_id FROM user_roles
                         UNION ALL SELECT user_id, role_id, wf_def_id FROM scoped_roles) g
                     ON g.user_id = u.user_id
                   JOIN roles r ON r.role_id = g.role_id
                   WHERE u.is_active = 1 AND r.role_name = ? AND g.wf_def_id IN (0, ?)
                   ORDER BY u.username""",
                (argument, wf_def_id),
            )
        else:
            saved = read("SELECT items_json FROM lookup_lists WHERE name = ?", (argument,))
            rows = [{"v": v} for v in json.loads(saved[0]["items_json"])] if saved else []
        found[name] = [r["v"] for r in rows]
    return found


def editable_names(builder, step: dict, roles: list[str]) -> set[str]:
    """Fields this person may change at this step."""
    names = set(builder.editable_values(dict.fromkeys(builder.form_fields), roles))
    names -= set(step.get("hidden", []))
    return names & set(step["fields"]) if "fields" in step else names


def clean(form: dict, step: dict, changes: dict, data: dict, action: str,
          editable: set[str], looked_up: dict[str, list[str]]) -> dict:
    """Check and tidy what a person sent. Raises :class:`FormError`."""
    fields = fields_of(form)
    totals = computed(fields)
    changes = {k: v for k, v in changes.items() if k not in totals}
    errors: dict[str, str] = {}
    for name, value in list(changes.items()):
        field = fields.get(name, {})
        if field.get("type") == "table":
            try:
                changes[name] = _rows(value, field["columns"])
            except ValueError as e:
                errors[name] = str(e)
                continue
        elif field.get("type") in SELECTS and value not in (None, "", []):
            allowed = looked_up.get(name, field.get("options"))
            chosen = value if isinstance(value, list) else [value]
            if allowed is not None and value != data.get(name) and any(c not in allowed for c in chosen):
                errors[name] = "Choose one of the offered values"

    def add_up():
        for name in editable - set(errors):
            for column, target in (fields.get(name, {}).get("totals") or {}).items():
                rows = changes.get(name, data.get(name)) or []
                changes[target] = sum(row.get(column) or 0 for row in rows) if rows else None

    # Totals first, as what is shown may depend on them. Clearing a hidden table
    # changes its totals, so go round until nothing more is cleared.
    add_up()
    cleared: set[str] = set()
    for _ in range(len(fields) + 1):
        shown = visible(fields, {**data, **changes})
        hide = {
            name for name in editable - shown - cleared
            if changes.get(name) is not None or data.get(name) not in (None, "", [])
        }
        if not hide:
            break
        cleared |= hide
        changes.update(dict.fromkeys(hide))
        add_up()
    if action not in NO_ANSWERS_NEEDED:
        merged = {**data, **changes}
        for name in editable & shown:
            field = fields[name]
            value = merged.get(name)
            # Zero is an answer; an unticked box is not.
            if field.get("required") and (value is None or value is False or value in ("", [])):
                errors.setdefault(name, "This needs an answer")
    if errors:
        raise FormError(errors)
    return changes


def edited_rows(saved: list, edits, columns: dict) -> list[dict]:
    """The rows a table editor now holds, from its saved rows and its record of edits."""
    if not isinstance(edits, dict):
        return saved
    changed = {int(i): row for i, row in (edits.get("edited_rows") or {}).items()}
    deleted = {int(i) for i in edits.get("deleted_rows") or []}
    rows = [{**row, **changed.get(i, {})} for i, row in enumerate(saved) if i not in deleted]
    try:
        return _rows(rows + list(edits.get("added_rows") or []), columns)
    except ValueError:
        return saved


def _rows(value, columns: dict) -> list[dict]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("Send a list of rows")
    if len(value) > MAX_ROWS:
        raise ValueError(f"At most {MAX_ROWS} rows")
    rows = []
    for row in value:
        tidy = {}
        for name, column in columns.items():
            kind, cell = (column or {}).get("type", "text"), row.get(name)
            if cell != cell:  # not-a-number, how an empty number cell arrives
                cell = None
            if kind == "number" and cell not in (None, ""):
                try:
                    cell = float(cell)
                except (TypeError, ValueError):
                    raise ValueError(f"'{name}' needs numbers")
                if not abs(cell) <= expr.MAX_NUMBER:
                    raise ValueError(f"'{name}' is too large")
            elif kind == "number":
                cell = None
            elif kind == "checkbox":
                cell = bool(cell)
            else:
                cell = "" if cell is None else str(cell)[:1000]
            tidy[name] = cell
        if any(v is not None and v is not False and v != "" for v in tidy.values()):  # 0 counts
            rows.append(tidy)
    return rows
