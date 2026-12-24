"""Workflow definition administration."""

import streamlit as st

from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="Workflow Admin", page_icon="⚙️", layout="wide")

if "token" not in st.session_state or not st.session_state.token:
    st.warning("Please login first.")
    st.stop()

client: ApprovClient = st.session_state.api_client
client.token = st.session_state.token

try:
    # Roles can change after sign-in.
    st.session_state.user = {**st.session_state.user, **client.get_me()}
except Exception as e:
    st.error(f"Could not check your access: {e}")
    st.stop()

if "ADMIN" not in st.session_state.user.get("roles", []):
    st.warning("Administrators only.")
    st.stop()

st.title("⚙️ Workflow Administration")

# List definitions
try:
    definitions = client.get_workflow_definitions()
except Exception as e:
    st.error(f"Failed to load definitions: {e}")
    definitions = []

tab_edit, tab_create, tab_templates, tab_jobs, tab_lists = st.tabs(
    ["Edit Existing", "Create New", "Templates", "Jobs", "Lists"]
)

with tab_edit:
    if not definitions:
        st.info("No workflow definitions found.")
    else:
        options = {d["name"]: d["wf_def_id"] for d in definitions}
        selected_name = st.selectbox("Select Workflow Definition", list(options.keys()))
        wf_def_id = options[selected_name]

        try:
            detail = client.get_workflow_definition(wf_def_id)
        except Exception as e:
            st.error(f"Failed to load definition: {e}")
            st.stop()

        st.caption("Saving a changed workflow or form makes a new version. Running cases keep theirs.")
        st.subheader("Workflow YAML")
        workflow_yaml = st.text_area(
            "workflow.yaml",
            value=detail.get("workflow_yaml", ""),
            height=400,
            key="edit_workflow_yaml",
        )

        st.subheader("Form YAML")
        form_yaml = st.text_area(
            "form.yaml",
            value=detail.get("form_yaml", ""),
            height=300,
            key="edit_form_yaml",
        )

        st.subheader("Seed Data JSON")
        seed_data = st.text_area(
            "data.json",
            value=detail.get("seed_data_json", "") or "",
            height=200,
            key="edit_seed_data",
        )

        col1, col2 = st.columns(2)
        if col1.button("Save Changes", width="stretch"):
            try:
                client.update_workflow_definition(wf_def_id, {
                    "workflow_yaml": workflow_yaml,
                    "form_yaml": form_yaml,
                    "seed_data_json": seed_data if seed_data.strip() else None,
                })
                st.success("Workflow definition updated.")
            except Exception as e:
                st.error(f"Save failed: {e}")

        is_active = detail.get("is_active", True)
        if col2.button("Deactivate" if is_active else "Activate", width="stretch"):
            try:
                client.update_workflow_definition(wf_def_id, {"is_active": not is_active})
                st.success("Status updated.")
                st.rerun()
            except Exception as e:
                st.error(f"Update failed: {e}")

with tab_create:
    st.subheader("Create New Workflow Definition")

    with st.form("create_wf_def"):
        name = st.text_input("Name")
        description = st.text_area("Description", height=80)
        wf_yaml = st.text_area("Workflow YAML", height=300)
        f_yaml = st.text_area("Form YAML", height=200)
        s_data = st.text_area("Seed Data JSON (optional)", height=100)

        if st.form_submit_button("Create", width="stretch"):
            if not name or not wf_yaml or not f_yaml:
                st.error("Name, Workflow YAML, and Form YAML are required.")
            else:
                try:
                    client.create_workflow_definition({
                        "name": name,
                        "description": description,
                        "workflow_yaml": wf_yaml,
                        "form_yaml": f_yaml,
                        "seed_data_json": s_data if s_data.strip() else None,
                    })
                    st.success(f"Workflow '{name}' created.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Creation failed: {e}")

with tab_templates:
    try:
        shipped = client.get_templates()
    except Exception as e:
        st.error(f"Failed to load templates: {e}")
        shipped = []
    for template in shipped:
        col1, col2 = st.columns([5, 1])
        col1.write(f"**{template['name']}**: {template['description']}")
        if template["installed"]:
            col2.caption("Installed")
        elif col2.button("Install", key=f"install_{template['key']}"):
            try:
                client.install_template(template["key"])
                st.rerun()
            except Exception as e:
                st.error(f"Install failed: {e}")

with tab_jobs:
    st.caption("Timers, reminders and calls to other services.")
    shown = st.selectbox("Show", ["failed", "pending", "done", "skipped", "cancelled"])
    try:
        jobs = client.get_jobs(shown)
    except Exception as e:
        st.error(f"Failed to load jobs: {e}")
        jobs = []
    if not jobs:
        st.info(f"No {shown} jobs.")
    for job in jobs:
        with st.container(border=True):
            st.write(f"Case #{job['instance_id']} · {job['wf_def_name']} · step `{job['step']}` · {job['kind']}")
            st.caption(f"Attempts: {job['attempts']}. Run at {job.get('run_at') or '-'} UTC. {job.get('last_error') or ''}")
            if shown == "failed":
                col1, col2 = st.columns(2)
                for column, label, call in ((col1, "Retry", client.retry_job), (col2, "Skip", client.skip_job)):
                    if column.button(label, key=f"{label}_{job['job_id']}"):
                        try:
                            call(job["job_id"])
                            st.rerun()
                        except Exception as e:
                            st.error(f"{label} failed: {e}")

with tab_lists:
    st.caption("Choices that forms can look up, such as suppliers or cost centres.")
    try:
        held = {item["name"]: item["items"] for item in client.get_lists()}
    except Exception as e:
        st.error(f"Failed to load lists: {e}")
        held = {}
    chosen = st.selectbox("List", ["New list", *held])
    name = st.text_input("Name", value="" if chosen == "New list" else chosen, key=f"list_name_{chosen}")
    items = st.text_area("One value per line", value="\n".join(held.get(chosen, [])), key=f"list_items_{chosen}")
    if st.button("Save list"):
        try:
            client.save_list(name, items.splitlines())
            st.success("Saved.")
        except Exception as e:
            st.error(f"Save failed: {e}")
