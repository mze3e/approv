"""Build a workflow without writing YAML."""

import itertools

import pandas as pd
import streamlit as st

from approv import designer
from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="Designer", page_icon="🛠️", layout="wide")

if "token" not in st.session_state or not st.session_state.token:
    st.warning("Please login first.")
    st.stop()

client: ApprovClient = st.session_state.api_client
client.token = st.session_state.token

try:
    st.session_state.user = {**st.session_state.user, **client.get_me()}
    if "ADMIN" not in st.session_state.user.get("roles", []):
        st.warning("Administrators only.")
        st.stop()
    definitions = client.get_workflow_definitions()
    roles = [r["role_name"] for r in client.get_roles() if r["role_name"] != "ADMIN"]
    people = [p["username"] for p in client.get_people()]
except Exception as e:
    st.error(f"Could not load: {e}")
    st.stop()

TYPE_NAMES = {v: k for k, v in designer.FIELD_TYPES.items()}
FIELD_COLUMNS = ["Label", "Type", "Required", "Choices", "Choices from", "Columns", "Section",
                 "Show only when field", "Comparison", "Value"]
KINDS = {"approval": "Approval", "task": "Task (no approval)", "email": "E-mail"}
WHO = {"role": "Anyone with a role", "users": "Named people", "starter": "The requester"}


def field_rows(model: dict) -> list[dict]:
    titles = {f["name"]: f["title"] for f in model["fields"]}
    rows = []
    for field in model["fields"]:
        columns = []
        for key, column in (field.get("columns") or {}).items():
            text = column["title"] + (f":{column['type']}" if column["type"] != "text" else "")
            total = (field.get("totals") or {}).get(key)
            columns.append(text + (f"={titles.get(total, total)}" if total else ""))
        shown = field.get("shown_when") or {}
        rows.append({
            "Label": field["title"], "Type": TYPE_NAMES[field["type"]], "Required": bool(field.get("required")),
            "Choices": ", ".join(field.get("options") or []), "Choices from": field.get("options_from") or "",
            "Columns": ", ".join(columns), "Section": field.get("section") or "",
            "Show only when field": titles.get(shown.get("field"), ""), "Comparison": shown.get("op") or "",
            "Value": str(shown.get("value", "")),
        })
    return rows


def read_fields(table: pd.DataFrame) -> list[dict]:
    rows = [r for r in table.fillna("").to_dict("records") if str(r["Label"]).strip()]
    names = {str(r["Label"]).strip(): designer.slug(r["Label"]) for r in rows}
    fields = []
    for row in rows:
        field = {
            "name": names[str(row["Label"]).strip()], "title": str(row["Label"]).strip(),
            "type": designer.FIELD_TYPES.get(row["Type"], "text_input"), "required": bool(row["Required"]),
        }
        if str(row["Choices"]).strip():
            field["options"] = [c.strip() for c in str(row["Choices"]).split(",") if c.strip()]
        for key, column in (("options_from", "Choices from"), ("section", "Section")):
            if str(row[column]).strip():
                field[key] = str(row[column]).strip()
        if field["type"] == "table":
            columns, totals = {}, {}
            for part in str(row["Columns"]).split(","):
                text, _, total = part.partition("=")
                title, _, kind = text.partition(":")
                if not title.strip():
                    continue
                name = designer.slug(title)
                columns[name] = {"title": title.strip(), "type": kind.strip().lower() or "text"}
                if total.strip():
                    totals[name] = names.get(total.strip(), total.strip())
            field["columns"] = columns
            if totals:
                field["totals"] = totals
        if row["Show only when field"]:
            field["shown_when"] = {
                "field": names.get(str(row["Show only when field"]).strip(), row["Show only when field"]),
                "op": row["Comparison"], "value": row["Value"],
            }
        fields.append(field)
    return fields


def load(model: dict, wf_def_id: int | None):
    """Start editing ``model``; a new number gives every widget a fresh start."""
    number = st.session_state.get("design", {}).get("number", 0) + 1
    ids = itertools.count(1)
    st.session_state.design = {
        "number": number, "wf_def_id": wf_def_id, "model": model, "rows": field_rows(model),
        "steps": [{"uid": next(ids), **step} for step in model["steps"]], "next": next(ids),
    }


if "design" not in st.session_state:
    load(designer.empty(), None)

names = {"New workflow": None, **{d["name"]: d["wf_def_id"] for d in definitions}}
col1, col2 = st.columns([4, 1])
chosen = col1.selectbox("Open", list(names))
if col2.button("Open in designer", width="stretch"):
    if names[chosen] is None:
        load(designer.empty(), None)
        st.rerun()
    detail = client.get_workflow_definition(names[chosen])
    model = designer.parse(detail["workflow_yaml"], detail["form_yaml"])
    if model is None:
        st.error("This workflow was written or changed by hand. Edit it on the Workflow Admin page.")
    else:
        load(model, names[chosen])
        st.rerun()

st.title("🛠️ Designer")
design = st.session_state.design
if st.session_state.user.get("ai"):
    with st.expander("Describe it and let AI draft it"):
        st.caption("A draft only. Read it, try it and publish it below. What you type here, and the "
                   "current draft, are sent to the AI service.")
        wanted = st.text_area("What should the workflow do, or what should change?", key="ai_prompt")
        if st.button("Draft", disabled=not wanted.strip()):
            # What is on the page now, edits included.
            current = design.get("edited")
            current = current if current and (current["fields"] or current["steps"]) else None
            try:
                with st.spinner("Drafting..."):
                    drafted = client.draft_workflow(wanted, current)
            except Exception as e:
                st.error(f"Could not draft it: {e}")
            else:
                load(drafted["model"], design["wf_def_id"])
                st.session_state.design.update(drafted=True, note=drafted)
                st.rerun()
        note = design.get("note")
        if note:
            st.info(note["notes"] or "Drafted.")
            st.write("Test run of the draft:")
            for line in note["path"]:
                st.write(line)
            st.write(f"**Ends: {note['outcome']}**")
model, n = design["model"], design["number"]

name = st.text_input("Name", value=model["name"], key=f"name_{n}")
description = st.text_input("Description", value=model.get("description", ""), key=f"description_{n}")
starter_roles = st.multiselect(
    "Who may start it (everyone if empty)", roles, default=model.get("starter_roles", []), key=f"starters_{n}"
)

st.subheader("1. What people fill in")
st.caption(
    "Choices are separated by commas. Choices from: users, role:NAME or list:NAME. "
    "Columns of a table: Item, Quantity:number, Cost:number=Total (adds the column into the field Total)."
)
table = st.data_editor(
    pd.DataFrame(design["rows"], columns=FIELD_COLUMNS), key=f"fields_{n}", num_rows="dynamic",
    hide_index=True, width="stretch",
    column_config={
        "Type": st.column_config.SelectboxColumn(options=list(designer.FIELD_TYPES), default="Short text"),
        "Required": st.column_config.CheckboxColumn(default=False),
        "Comparison": st.column_config.SelectboxColumn(options=list(designer.OPERATORS)),
    },
)
fields = read_fields(table)
labels = {f["name"]: f["title"] for f in fields}

st.subheader("2. What happens after the request is sent in")
steps = []
for position, step in enumerate(design["steps"]):
    key = f"{n}_{step['uid']}"
    with st.container(border=True):
        col1, col2, col3, col4 = st.columns([4, 3, 1, 1])
        result = {"title": col1.text_input("Step name", value=step.get("title", ""), key=f"title_{key}")}
        result["kind"] = col2.selectbox(
            "Kind", list(KINDS), index=list(KINDS).index(step.get("kind", "approval")),
            format_func=KINDS.get, key=f"kind_{key}",
        )
        if position and col3.button("Up", key=f"up_{key}"):
            order = design["steps"]
            order[position - 1], order[position] = order[position], order[position - 1]
            st.rerun()
        if col4.button("Remove", key=f"drop_{key}"):
            design["steps"].pop(position)
            st.rerun()
        if result["kind"] == "email":
            result["to"] = st.text_input(
                "To (an address, or {field} with an address in it)", value=step.get("to", ""), key=f"to_{key}"
            )
            result["subject"] = st.text_input("Subject", value=step.get("subject", ""), key=f"subject_{key}")
            result["body"] = st.text_area("Message", value=step.get("body", ""), key=f"body_{key}")
        else:
            result["who"] = st.radio(
                "Who", list(WHO), index=list(WHO).index(step.get("who", "role")), format_func=WHO.get,
                horizontal=True, key=f"who_{key}",
            )
            if result["who"] == "role":
                result["roles"] = st.multiselect(
                    "Roles", roles, default=[r for r in step.get("roles", []) if r in roles], key=f"roles_{key}"
                )
                result["everyone"] = st.checkbox(
                    "Each of these roles must approve", value=step.get("everyone", False), key=f"all_{key}"
                )
            elif result["who"] == "users":
                result["users"] = st.multiselect(
                    "People", people, default=[u for u in step.get("users", []) if u in people], key=f"users_{key}"
                )
            result["due_days"] = st.number_input(
                "Due in working days (0 for no due date)", min_value=0, value=step.get("due_days", 0),
                key=f"due_{key}",
            )
            result["edit"] = st.multiselect(
                "May change these fields", list(labels), default=[f for f in step.get("edit", []) if f in labels],
                format_func=labels.get, key=f"edit_{key}",
            )
            if result["kind"] == "approval":
                result["send_back"] = st.checkbox(
                    "May send it back to the requester", value=step.get("send_back", True), key=f"back_{key}"
                )
        condition = step.get("only_if") or {}
        if st.checkbox("Only in some cases", value=bool(condition), key=f"cond_{key}") and labels:
            col1, col2, col3 = st.columns(3)
            options = list(labels)
            result["only_if"] = {
                "field": col1.selectbox(
                    "When", options, format_func=labels.get, key=f"cfield_{key}",
                    index=options.index(condition["field"]) if condition.get("field") in options else 0,
                ),
                "op": col2.selectbox(
                    "Comparison", list(designer.OPERATORS), key=f"cop_{key}",
                    index=list(designer.OPERATORS).index(condition.get("op", "is more than")),
                ),
                "value": col3.text_input("Value", value=str(condition.get("value", "")), key=f"cvalue_{key}"),
            }
        steps.append(result)

if st.button("Add a step"):
    design["steps"].append({"uid": design["next"]})
    design["next"] += 1
    st.rerun()

current = {"name": name, "description": description, "fields": fields, "steps": steps}
if starter_roles:
    current["starter_roles"] = starter_roles
design["edited"] = current

st.subheader("3. Check, try and publish")
try:
    workflow_yaml, form_yaml = designer.build(current)
    checked = client.check_definition(workflow_yaml, form_yaml)
except ValueError as e:
    st.info(str(e))
    st.stop()
except Exception as e:
    st.error(f"Could not check the workflow: {e}")
    st.stop()
if not checked["ok"]:
    st.error(checked["error"])
    st.stop()
st.success("The workflow is complete.")
st.graphviz_chart(checked["diagram"])

with st.expander("Test run"):
    st.caption("Runs one request with these answers, everyone approving. Nothing is saved or sent.")
    values = {}
    for field in fields:
        key, kind = f"test_{n}_{field['name']}", field["type"]
        if kind == "number_input":
            values[field["name"]] = st.number_input(field["title"], value=None, key=key)
        elif kind == "checkbox":
            values[field["name"]] = st.checkbox(field["title"], key=key)
        elif kind == "table":
            columns = [c.strip() for c in field["columns"]]
            st.write(field["title"])
            config = {}
            for column, spec in field["columns"].items():
                make = {"number": st.column_config.NumberColumn, "checkbox": st.column_config.CheckboxColumn}
                config[column] = make.get((spec or {}).get("type"), st.column_config.TextColumn)(
                    (spec or {}).get("title") or column)
            types = {"number": "float64", "checkbox": "bool"}
            empty = pd.DataFrame({
                column: pd.Series(dtype=types.get((field["columns"][column] or {}).get("type"), "object"))
                for column in columns
            })
            rows = st.data_editor(empty, key=key, column_config=config, hide_index=True, num_rows="dynamic")
            values[field["name"]] = [
                {k: v for k, v in row.items() if pd.api.types.is_scalar(v) and not pd.isna(v)}
                for row in rows.to_dict("records")
            ]
        elif kind == "multiselect" and field.get("options"):
            values[field["name"]] = st.multiselect(field["title"], field["options"], key=key)
        elif kind == "multiselect":
            typed = st.text_input(f"{field['title']} (comma separated)", key=key)
            values[field["name"]] = [v.strip() for v in typed.split(",") if v.strip()]
        elif kind == "selectbox" and field.get("options"):
            values[field["name"]] = st.selectbox(field["title"], field["options"], index=None, key=key)
        elif kind == "date_input":
            picked = st.date_input(field["title"], value=None, key=key)
            values[field["name"]] = picked.isoformat() if picked else None
        else:
            values[field["name"]] = st.text_input(field["title"], key=key)
    if st.button("Run the test"):
        result = client.test_definition(workflow_yaml, form_yaml, values)
        if result["ok"]:
            for line in result["path"]:
                st.write(line)
            st.write(f"**Ends: {result['outcome']}**")
        else:
            st.error(result["error"])

label = "Publish changes" if design["wf_def_id"] else "Publish"
if st.button(label, type="primary"):
    body = {"name": name.strip(), "description": description,
            "workflow_yaml": workflow_yaml, "form_yaml": form_yaml}
    try:
        if design["wf_def_id"]:
            client.update_workflow_definition(design["wf_def_id"], body)
        else:
            design["wf_def_id"] = client.create_workflow_definition(body)["wf_def_id"]
        st.success("Published. New requests use it; running ones keep the version they started on.")
    except Exception as e:
        st.error(f"Publishing failed: {e}")

with st.expander("The files this makes"):
    st.code(workflow_yaml, language="yaml")
    st.code(form_yaml, language="yaml")
