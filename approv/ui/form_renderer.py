"""
Generic form renderer: takes a FormSpec JSON from the API and renders Streamlit widgets.
This module has zero knowledge of workflow logic - it just renders what the API tells it.
"""

from __future__ import annotations

from datetime import datetime, date, time

import pandas as pd
import streamlit as st

from approv import expr, forms


def render_form(form_spec: dict) -> tuple[dict | None, str | None]:
    """
    Render Streamlit widgets from a FormSpec dict.

    Returns:
        (field_values, action_key) when an action button is pressed
        (None, None) if no action was taken
    """
    fields = form_spec.get("fields", [])
    actions = form_spec.get("actions", [])

    # Widget keys include the instance so values never carry over between cases.
    prefix = f"{form_spec.get('instance_id')}:"

    # What is shown follows what has been typed so far.
    data = dict(form_spec.get("data") or {})
    for field in fields:
        if prefix + field["name"] not in st.session_state:
            continue
        value = st.session_state[prefix + field["name"]]
        if field.get("type") == "table":
            rows = forms.edited_rows(field.get("value") or [], value, field.get("columns") or {})
            data[field["name"]] = rows
            for column, target in (field.get("totals") or {}).items():
                data[target] = sum(row.get(column) or 0 for row in rows) if rows else None
        else:
            data[field["name"]] = value.isoformat() if isinstance(value, (date, time)) else value
    try:
        shown = forms.visible(
            {f["name"]: ({"show_if": f["show_if"]} if f.get("show_if") else {}) for f in fields}, data
        )
    except expr.ExprError:
        shown = {f["name"] for f in fields}

    values, section = {}, None
    for field in fields:
        if field["name"] not in shown:
            continue
        if field.get("section") != section:
            section = field.get("section")
            if section:
                st.subheader(section)
        value = _render_field(field, prefix)
        if value is not _NOTHING:
            values[field["name"]] = value

    # Show validation errors if any
    if "validation_errors" in st.session_state:
        errors = st.session_state.validation_errors
        titles = {f["name"]: f.get("title") or f["name"] for f in fields}
        for field_name, error_msg in errors.items():
            st.error(f"{titles.get(field_name, field_name)}: {error_msg}")
        del st.session_state.validation_errors

    # Render action buttons
    if actions:
        cols = st.columns(len(actions))
        for i, action in enumerate(actions):
            if cols[i].button(action["title"], key=f"action_{action['key']}", width="stretch"):
                return values, action["key"]

    return None, None


_NOTHING = object()


def _plain(value):
    """Widget values as JSON can carry them."""
    return value.isoformat() if isinstance(value, (date, datetime, time)) else value


def _render_table(field: dict, prefix: str):
    columns = field.get("columns") or {}
    names = list(columns)
    frame = pd.DataFrame(field.get("value") or [], columns=names)
    config = {}
    for name in names:
        column = columns[name] or {}
        kind, title = column.get("type", "text"), column.get("title") or name
        if kind == "number":
            frame[name] = pd.to_numeric(frame[name])
            config[name] = st.column_config.NumberColumn(title)
        elif kind == "checkbox":
            frame[name] = frame[name].fillna(False).astype(bool)
            config[name] = st.column_config.CheckboxColumn(title, default=False)
        else:
            frame[name] = frame[name].astype("object")
            config[name] = st.column_config.TextColumn(title)
    st.write(field.get("title") or field["name"])
    edited = st.data_editor(
        frame, key=prefix + field["name"], column_config=config, hide_index=True, width="stretch",
        num_rows="fixed" if field.get("disabled") else "dynamic", disabled=bool(field.get("disabled")),
    )
    return [
        {k: (None if pd.api.types.is_scalar(v) and pd.isna(v) else v) for k, v in row.items()}
        for row in edited.to_dict("records")
    ]


def _render_field(field: dict, prefix: str):
    """Render a single field based on its type."""
    name = field["name"]
    title = field.get("title", name)
    field_type = field.get("type", "text_input")
    value = field.get("value")
    disabled = field.get("disabled", False)
    options = field.get("options")
    validation = field.get("validation")

    if field.get("required") and not disabled:
        title = f"{title} *"

    help_text = None
    if validation and validation.get("description"):
        help_text = validation["description"]

    if field_type == "checkbox":
        return st.checkbox(title, value=bool(value), key=prefix + name, disabled=disabled, help=help_text)

    elif field_type == "toggle":
        return st.toggle(title, value=bool(value), key=prefix + name, disabled=disabled, help=help_text)

    elif field_type == "radio":
        # A field with a configured default arrives with it; otherwise nothing is picked.
        idx = options.index(value) if options and value in options else None
        return _plain(st.radio(title, options=options or [], index=idx, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "selectbox":
        idx = options.index(value) if options and value in options else None
        return _plain(st.selectbox(title, options=options or [], index=idx, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "multiselect":
        default = value if isinstance(value, list) else []
        return _plain(st.multiselect(title, options=options or [], default=default, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "slider":
        min_val = field.get("min_value", 0.0)
        max_val = field.get("max_value", 100.0)
        step = field.get("step", 1.0)
        val = value if value is not None else min_val
        return _plain(st.slider(title, min_value=min_val, max_value=max_val, value=val, step=step, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "select_slider":
        opts = options or []
        if value not in opts:  # a slider cannot start empty
            return _plain(st.selectbox(
                title, options=opts, index=None, key=prefix + name, disabled=disabled, help=help_text))
        return _plain(st.select_slider(title, value=value, options=opts, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "text_input":
        return _plain(st.text_input(title, value=str(value) if value else "", key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "number_input":
        val = float(value) if value not in (None, "") else None
        return _plain(st.number_input(title, value=val, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "text_area":
        return _plain(st.text_area(title, value=str(value) if value else "", key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "date_input":
        if isinstance(value, str) and value:
            try:
                val = datetime.fromisoformat(value).date()
            except ValueError:
                val = date.today()
        else:
            val = date.today()
        return _plain(st.date_input(title, value=val, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "time_input":
        if isinstance(value, str) and value:
            try:
                parts = value.split(":")
                val = time(int(parts[0]), int(parts[1]))
            except (ValueError, IndexError):
                val = time(0, 0)
        else:
            val = time(0, 0)
        return _plain(st.time_input(title, value=val, key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "color_picker":
        return _plain(st.color_picker(title, value=value or "#ffffff", key=prefix + name, disabled=disabled, help=help_text))

    elif field_type == "file_uploader":
        st.caption(f"{title}: add the file under Attachments below.")
        return _NOTHING

    elif field_type == "table":
        return _render_table(field, prefix)

    elif field_type == "dataframe":
        if value:
            st.write(title)
            st.dataframe(value)
        return _NOTHING

    else:
        # Fallback to text input for unknown types
        return _plain(st.text_input(title, value=str(value) if value else "", key=prefix + name, disabled=disabled, help=help_text))


def render_audit_trail(audit_trail: list[dict]):
    """Render audit trail as a table."""
    if not audit_trail:
        st.info("No audit entries yet.")
        return

    df = pd.DataFrame(audit_trail)
    display_cols = [c for c in ["status", "action", "description", "timestamp", "user", "role"] if c in df.columns]
    st.dataframe(df[display_cols], width="stretch")
