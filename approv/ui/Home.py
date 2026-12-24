"""ApproV - Home page: Login + Workflow interaction."""

import streamlit as st
import os

from approv.ui.api_client import ApprovClient, ValidationError
from approv.ui.form_renderer import render_form, render_audit_trail

st.set_page_config(page_title="ApproV", page_icon="🏠", layout="wide")

API_URL = os.environ.get("APPROV_API_URL", "http://localhost:8000")

# Initialize API client
if "api_client" not in st.session_state:
    st.session_state.api_client = ApprovClient(API_URL)

client: ApprovClient = st.session_state.api_client


def show_setup(status: dict):
    """First run: name the organisation and create the administrator."""
    st.title("Set up ApproV")
    st.write("The setup code is printed in the window where ApproV was started.")

    with st.form("setup_form"):
        code = st.text_input("Setup code")
        organisation = st.text_input("Organisation name")
        if status.get("storage"):
            st.caption(f"Data is copied to {status['storage']}")
            storage = ""
        else:
            storage = st.text_input(
                "Copy data to (optional)",
                placeholder="s3://bucket/approv",
                help="An S3 location or a folder. Leave empty to keep data only on this server.",
            )
        username = st.text_input("Administrator username", value="admin")
        password = st.text_input("Password", type="password")
        again = st.text_input("Password again", type="password")

        if st.form_submit_button("Finish setup", width="stretch"):
            if password != again:
                st.error("The passwords differ.")
                return
            try:
                client.run_setup({
                    "code": code, "organisation": organisation, "username": username,
                    "password": password, "storage": storage or None,
                })
            except Exception as e:
                st.error(str(e))
                return
            st.success("Setup is done. Sign in.")
            st.rerun()


def show_password_form():
    with st.form("login_form"):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Login", width="stretch")

        if submitted:
            try:
                data = client.login(username, password)
                st.session_state.token = data["access_token"]
                st.session_state.user = data["user"]
                st.rerun()
            except Exception as e:
                st.error(f"Login failed: {e}")


def show_login(title: str):
    """Render the sign-in page."""
    st.title(title)
    try:
        sso = client.auth_config()["sso"]
    except Exception as e:
        st.error(f"Cannot reach the ApproV server: {e}")
        return
    if not sso:
        st.subheader("Login")
        show_password_form()
        return

    signed_in = getattr(st.user, "is_logged_in", False)
    if signed_in:
        try:
            data = client.sso_login(st.user.tokens["id"])
        except Exception as e:
            st.error(f"Sign-in failed: {e}")
            if st.button("Sign in again"):
                st.logout()
        else:
            st.session_state.token = data["access_token"]
            st.session_state.user = data["user"]
            st.rerun()
    elif st.button("Sign in with your organisation account", type="primary"):
        st.login()

    with st.expander("Sign in with a local account"):
        show_password_form()


def show_sidebar():
    """Show user info and logout in sidebar."""
    user = st.session_state.user
    with st.sidebar:
        st.write(f"**{user['username']}**")
        st.caption(f"Roles: {', '.join(user.get('roles', []))}")
        if st.button("Logout"):
            for key in ["token", "user", "active_instance_id", "active_task_id"]:
                st.session_state.pop(key, None)
            client.token = None
            if getattr(st.user, "is_logged_in", False):
                st.logout()
            st.rerun()


def show_attachments(instance_id: int, running: bool):
    st.subheader("Attachments")
    try:
        held = client.get_attachments(instance_id)
    except Exception as e:
        st.error(f"Could not list attachments: {e}")
        return
    for item in held:
        col1, col2, col3 = st.columns([5, 1, 1])
        col1.write(f"{item['name']} ({max(1, round(item['size'] / 1024))} KB), added by {item['uploaded_by']}")
        ready = f"file_{item['attachment_id']}"
        if ready in st.session_state:
            col2.download_button("Save", st.session_state[ready], file_name=item["name"], key=f"save_{ready}")
        elif col2.button("Get", key=f"get_{ready}"):
            try:
                st.session_state[ready] = client.download_attachment(instance_id, item["attachment_id"])
                st.rerun()
            except Exception as e:
                st.error(str(e))
        if item["can_remove"] and col3.button("Remove", key=f"remove_{ready}"):
            try:
                client.remove_attachment(instance_id, item["attachment_id"])
                st.rerun()
            except Exception as e:
                st.error(str(e))
    if not held:
        st.caption("None yet.")
    if running:
        with st.form(f"attach_{instance_id}", clear_on_submit=True):
            upload = st.file_uploader("Add a file")
            if st.form_submit_button("Upload") and upload is not None:
                try:
                    client.add_attachment(instance_id, upload.name, upload.getvalue())
                    st.rerun()
                except Exception as e:
                    st.error(f"Upload failed: {e}")


def show_agent_runs(instance_id: int):
    """What agents were given and answered, so a person can judge it."""
    try:
        runs = client.get_agent_runs(instance_id)
    except Exception as e:
        st.caption(f"Cannot show the agents' work: {e}")
        return
    if not runs:
        return
    with st.expander("What agents did"):
        for run in runs:
            cost = "" if run["cost_usd"] is None else f" · ${run['cost_usd']:.4f}"
            st.markdown(f"**{run['step']}** · confidence {run['confidence']:.0%}{cost}")
            st.caption(f"{run['model'] or 'no model'} · {run['at'][:16]} UTC · "
                       f"{run['input_tokens']} tokens in, {run['output_tokens']} out")
            if run["reason"]:
                st.text(run["reason"])
            st.json({"given": run["inputs"], "answered": run["outputs"]}, expanded=False)


def show_history(instance_id: int):
    """Comments, the drawing of the workflow and what has happened."""
    st.subheader("Comments and history")
    with st.form(f"comment_{instance_id}", clear_on_submit=True):
        text = st.text_area("Add a comment")
        if st.form_submit_button("Comment") and text.strip():
            try:
                client.add_comment(instance_id, text)
            except Exception as e:
                st.error(f"Could not add the comment: {e}")
    try:
        trail = client.get_workflow(instance_id).get("audit_trail", [])
    except Exception:
        return
    for entry in [e for e in trail if e["action"] == "Commented"]:
        with st.chat_message("user"):
            st.caption(f"{entry['user']} · {str(entry['timestamp'])[:16]} UTC")
            st.text(entry["description"])
    with st.expander("Timeline", expanded=True):
        render_audit_trail(trail)
    show_agent_runs(instance_id)
    with st.expander("Diagram"):
        try:
            st.graphviz_chart(client.get_diagram(instance_id))
        except Exception as e:
            st.caption(f"Cannot draw this workflow: {e}")


def show_home():
    """Main workflow interaction page."""
    show_sidebar()
    st.title("ApproV")
    try:
        if client.copy_pending():
            st.warning(
                "Recent changes are saved on the server but not yet copied to storage. "
                "Do not repeat them; this clears once the copy succeeds."
            )
    except Exception:
        pass
    if "action_error" in st.session_state:
        st.error(st.session_state.pop("action_error"))

    # Start new workflow section
    st.subheader("Start New Workflow")
    try:
        definitions = client.get_workflow_definitions()
    except Exception:
        definitions = []

    if definitions:
        options = {d["name"]: d["wf_def_id"] for d in definitions}
        selected = st.selectbox("Workflow", list(options.keys()))

        if st.button("Start Workflow"):
            try:
                result = client.start_workflow(options[selected])
                st.session_state.active_instance_id = result["instance_id"]
                st.session_state.pop("active_task_id", None)
                st.success(f"Workflow started (Instance #{result['instance_id']})")
                st.rerun()
            except Exception as e:
                st.error(f"Failed to start workflow: {e}")
    else:
        st.info("No workflow definitions available.")

    st.divider()

    # Active workflow section
    instance_id = st.session_state.get("active_instance_id")
    if instance_id:
        st.subheader(f"Workflow Instance #{instance_id}")

        try:
            form_spec = client.get_form_spec(instance_id, st.session_state.get("active_task_id"))
        except Exception as e:
            if st.session_state.pop("active_task_id", None) is not None:
                st.session_state.action_error = f"{e}. Showing the case as it is now."
                st.rerun()
            st.error(f"Failed to load form: {e}")
            return

        title = form_spec.get("step_title") or form_spec["status"]
        due = f" · due {form_spec['due_at'][:16]} UTC" if form_spec.get("due_at") else ""
        st.caption(f"Step: **{title}**{due}")
        if form_spec.get("acting_for"):
            st.info(f"You are standing in for {form_spec['acting_for']}.")

        if form_spec["status"] == "stop":
            try:
                wf = client.get_workflow(instance_id)
                st.success(f"Workflow finished: {wf.get('outcome') or 'completed'}.")
            except Exception:
                pass
            field_values, action_key = render_form(form_spec)
            show_attachments(instance_id, running=False)
            show_history(instance_id)
            if st.button("Clear"):
                del st.session_state.active_instance_id
                st.rerun()
            return

        if not form_spec.get("actions"):
            st.info("This workflow is waiting for someone else.")

        # Render dynamic form
        field_values, action_key = render_form(form_spec)

        if action_key and field_values is not None:
            try:
                result = client.submit_action(instance_id, action_key, field_values, form_spec.get("task_id"))
                st.session_state.active_instance_id = result["instance_id"]
                if action_key != "save":
                    st.session_state.pop("active_task_id", None)  # that task is done
                st.rerun()
            except ValidationError as e:
                st.session_state.validation_errors = e.errors
                st.rerun()
            except Exception as e:
                # Kept across the rerun so the page shows the current state with the reason.
                st.session_state.action_error = f"Action failed: {e}"
                st.rerun()

        if form_spec.get("can_cancel"):
            with st.expander("Cancel this request"):
                if st.button("Yes, cancel it"):
                    try:
                        client.cancel_workflow(instance_id)
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not cancel: {e}")

        st.divider()
        show_attachments(instance_id, running=True)
        show_history(instance_id)


# Main flow
# A link from an e-mail: remember which case it asks for until the person has signed in.
if "case" in st.query_params:
    try:
        st.session_state.active_instance_id = int(st.query_params["case"])
        task = st.query_params.get("task")
        st.session_state.active_task_id = int(task) if task else None
    except ValueError:
        pass
    st.query_params.clear()

if "token" not in st.session_state or not st.session_state.token:
    try:
        status = client.get_setup()
    except Exception as e:
        st.error(f"Cannot reach the ApproV server: {e}")
        st.stop()
    if status["needed"]:
        show_setup(status)
    else:
        show_login(status.get("organisation") or "ApproV")
else:
    client.token = st.session_state.token
    show_home()
