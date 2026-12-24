"""User and role administration."""

import streamlit as st
import pandas as pd

from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="User Admin", page_icon="👺", layout="wide")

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

st.title("👺 User & Role Administration")

tab_users, tab_roles, tab_db, tab_scoped, tab_mappings, tab_access, tab_audit = st.tabs(["Users", "Roles", "Backup", "Workflow roles", "Sign-in mappings", "Access check", "Audit"])

# --- Users Tab ---
with tab_users:
    try:
        users = client.get_users()
        roles = client.get_roles()
    except Exception as e:
        st.error(f"Failed to load data: {e}")
        users, roles = [], []

    if users:
        st.subheader("Users")
        user_data = []
        for u in users:
            user_data.append({
                "ID": u["user_id"],
                "Username": u["username"],
                "Email": u.get("email", ""),
                "Roles": ", ".join(u.get("roles", [])),
                "Sign-in": {"sso": "Single sign-on", "agent": "Agent"}.get(u.get("auth_source"), "Local"),
            })
        st.dataframe(pd.DataFrame(user_data), width="stretch")

    # Add user form
    st.subheader("Add User")
    with st.form("add_user"):
        username = st.text_input("Username")
        email = st.text_input("Email")
        phone = st.text_input("Phone")
        password = st.text_input("Password", type="password")
        role_options = {r["role_name"]: r["role_id"] for r in roles}
        selected_roles = st.multiselect("Roles", list(role_options.keys()))
        agent = st.checkbox(
            "This is an agent account", help="For software such as the MCP server. It cannot approve "
            "on a step unless the workflow allows agents there, and cannot be an administrator.")

        if st.form_submit_button("Create User", width="stretch"):
            if not username or not password:
                st.error("Username and password are required.")
            else:
                try:
                    role_ids = [role_options[r] for r in selected_roles]
                    client.create_user({
                        "username": username,
                        "email": email,
                        "phone": phone,
                        "password": password,
                        "role_ids": role_ids,
                        "agent": agent,
                    })
                    st.success(f"User '{username}' created.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Failed: {e}")

    # Edit user
    if users:
        st.subheader("Edit User")
        user_options = {u["username"]: u["user_id"] for u in users}
        selected_user = st.selectbox("Select User", list(user_options.keys()))
        user_id = user_options[selected_user]
        current = next(u for u in users if u["user_id"] == user_id)
        managed = current.get("auth_source") == "sso"
        if managed:
            st.info("Roles and password of this account are managed by your identity provider.")

        with st.form("edit_user"):
            new_email = st.text_input("Email", value=current.get("email", ""))
            new_phone = st.text_input("Phone")
            new_password = st.text_input("New Password (leave blank to keep)", type="password", disabled=managed)
            new_roles = st.multiselect(
                "Roles",
                list(role_options.keys()),
                default=current.get("roles", []),
                disabled=managed,
            )

            if st.form_submit_button("Update User", width="stretch"):
                try:
                    update_data = {"email": new_email}
                    if not managed:
                        update_data["role_ids"] = [role_options[r] for r in new_roles]
                    if new_phone:
                        update_data["phone"] = new_phone
                    if new_password:
                        update_data["password"] = new_password
                    client.update_user(user_id, update_data)
                    st.success("User updated.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Failed: {e}")

# --- Roles Tab ---
with tab_roles:
    try:
        roles = client.get_roles()
    except Exception as e:
        st.error(f"Failed to load roles: {e}")
        roles = []

    if roles:
        st.subheader("Roles")
        role_data = []
        for r in roles:
            role_data.append({
                "ID": r["role_id"],
                "Name": r["role_name"],
                "Description": r.get("description", ""),
                "Permissions": ", ".join(r.get("permissions", [])),
            })
        st.dataframe(pd.DataFrame(role_data), width="stretch")

    st.subheader("Add Role")
    with st.form("add_role"):
        role_name = st.text_input("Role Name")
        role_desc = st.text_input("Description")

        if st.form_submit_button("Create Role", width="stretch"):
            if not role_name:
                st.error("Role name is required.")
            else:
                try:
                    client.create_role({"role_name": role_name, "description": role_desc})
                    st.success(f"Role '{role_name}' created.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Failed: {e}")

# --- Backup Tab ---
with tab_db:
    st.subheader("Backup")
    st.caption("To restore a backup, stop ApproV and run `approv restore`.")

    col1, col2 = st.columns(2)

    with col1:
        if st.button("Prepare download", width="stretch"):
            try:
                st.download_button(
                    "Save file",
                    data=client.export_db(),
                    file_name="approv-backup.zip",
                    mime="application/zip",
                )
            except Exception as e:
                st.error(f"Export failed: {e}")

    with col2:
        if st.button("Back up now", width="stretch"):
            try:
                st.success(client.backup_db()["message"])
            except Exception as e:
                st.error(f"Backup failed: {e}")


def load_names():
    workflows = {d["wf_def_id"]: d["name"] for d in client.get_workflow_definitions()}
    role_names = {r["role_id"]: r["role_name"] for r in client.get_roles()}
    return workflows, role_names


# --- Roles for one workflow ---
with tab_scoped:
    st.caption("A role given here counts only for cases of that workflow.")
    try:
        workflows, role_names = load_names()
        local = {u["username"]: u for u in client.get_users() if u.get("auth_source") != "sso"}
    except Exception as e:
        st.error(f"Failed to load: {e}")
        workflows, role_names, local = {}, {}, {}
    if local:
        person = local[st.selectbox("Person", list(local), key="scoped_person")]
        pairs = {
            f"{role} on {name}": (role_id, wf_def_id)
            for wf_def_id, name in workflows.items()
            for role_id, role in role_names.items() if role != "ADMIN"
        }
        held = {(a["role_id"], a["wf_def_id"]) for a in person["workflow_roles"]}
        chosen = st.multiselect(
            "Workflow roles", list(pairs), default=[label for label, pair in pairs.items() if pair in held],
            key=f"scoped_{person['user_id']}",
        )
        if st.button("Save workflow roles"):
            try:
                client.set_workflow_roles(person["user_id"], [
                    {"role_id": pairs[c][0], "wf_def_id": pairs[c][1]} for c in chosen
                ])
                st.success("Saved.")
            except Exception as e:
                st.error(f"Failed: {e}")

# --- Sign-in mappings ---
with tab_mappings:
    st.caption(
        "A role value from your identity provider grants the ApproV role of the same name. "
        "Add a mapping when the names differ, or to limit the role to one workflow."
    )
    try:
        workflows, role_names = load_names()
        mappings = client.get_role_mappings()
    except Exception as e:
        st.error(f"Failed to load: {e}")
        workflows, role_names, mappings = {}, {}, []
    for m in mappings:
        col1, col2 = st.columns([5, 1])
        scope = workflows.get(m["wf_def_id"], "every workflow")
        col1.write(f"`{m['value']}` grants **{role_names.get(m['role_id'], '?')}** on {scope}")
        if col2.button("Remove", key=f"unmap_{m['mapping_id']}"):
            client.delete_role_mapping(m["mapping_id"])
            st.rerun()
    with st.form("add_mapping"):
        value = st.text_input("Value sent by the provider")
        role_choice = st.selectbox("ApproV role", list(role_names.values()))
        scopes = {"Every workflow": 0, **{name: wf for wf, name in workflows.items()}}
        scope_choice = st.selectbox("For", list(scopes))
        if st.form_submit_button("Add mapping"):
            try:
                role_id = next(i for i, n in role_names.items() if n == role_choice)
                client.create_role_mapping({"value": value, "role_id": role_id, "wf_def_id": scopes[scope_choice]})
                st.rerun()
            except Exception as e:
                st.error(f"Failed: {e}")

# --- Access check ---
with tab_access:
    st.caption("Why can this person see this case?")
    people = {u["username"]: u["user_id"] for u in users}
    who = st.selectbox("Person", list(people), key="access_person")
    case = st.number_input("Case number", min_value=1, step=1)
    if st.button("Check access") and who:
        try:
            result = client.explain_access(int(case), people[who])
        except Exception as e:
            st.error(f"Failed: {e}")
        else:
            if result["can_view"]:
                st.success(f"{who} can see case {int(case)}" + (" and act on it." if result["can_act"] else "."))
            else:
                st.warning(f"{who} cannot see case {int(case)}.")
            for reason in result["reasons"]:
                st.write(f"- {reason}")

# --- Audit ---
with tab_audit:
    st.caption("Each audit entry is chained to the one before, so a later change shows.")
    if st.button("Verify audit trail"):
        try:
            result = client.verify_audit()
        except Exception as e:
            st.error(f"Failed: {e}")
        else:
            if result["ok"]:
                st.success(f"{result['entries']} entries are unchanged.")
                st.code(result["head"] or "no entries", language=None)
            else:
                st.error(f"The audit trail was altered (first problem: entry {result['first_bad'] or 'at the end'}).")
