"""Is ApproV all right: storage, backups, jobs and how long data is kept."""

import streamlit as st

from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="Health", page_icon="🩺", layout="wide")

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

st.title("🩺 Health")

try:
    health = client.health()
except Exception as e:
    st.error(f"The API is not answering: {e}")
    st.stop()

if health["warnings"]:
    for warning in health["warnings"]:
        st.warning(warning)
else:
    st.success("Everything checks out.")

figures = st.columns(4)
figures[0].metric("Running cases", health["cases"].get("running", 0))
figures[1].metric("Waiting jobs", health["jobs"].get("pending", 0))
figures[2].metric("Failed jobs", health["jobs"].get("failed", 0))
figures[3].metric("Data on this server", f"{health['data_bytes'] / 1024 / 1024:.1f} MB")
st.caption(
    f"Version {health['version']} · Storage: {health['storage'] or 'this server only'} · "
    f"Audit trail: {health['audit']['entries']} entries, "
    f"{'verified' if health['audit']['ok'] else 'ALTERED'}"
)

st.header("Backups")
backup = health["backup"]
if not backup["destination"]:
    st.info(
        "Set APPROV_BACKUP to a folder or s3:// address, apart from the data's storage, "
        "and restart. A backup is then written every APPROV_BACKUP_HOURS (24)."
    )
else:
    last = backup["last"]
    st.write(
        f"Every {backup['every_hours']:g} hours to `{backup['destination']}`. "
        + (f"Last: copy {last['copy']} at {last['at']} UTC." if last else "None written yet.")
    )
    left, right = st.columns(2)
    if left.button("Back up now"):
        try:
            st.success(client.backup_db()["message"])
        except Exception as e:
            st.error(str(e))
    if right.button("Test restoring it", help="Restores into a temporary folder. Live data is not touched."):
        try:
            with st.spinner("Restoring and checking..."):
                client.restore_drill()
            st.rerun()
        except Exception as e:
            st.error(str(e))

drill = health["drill"]
if drill and drill["ok"]:
    st.success(
        f"Restore tested {drill['at']} UTC: {drill['users']} users, {drill['workflows']} workflows, "
        f"{drill['cases']} cases."
    )
elif drill:
    st.error(f"Restore test failed {drill['at']} UTC: {drill['error']}")

with st.expander("How to restore for real"):
    st.markdown(
        "1. Stop ApproV.\n"
        "2. Move the data folder aside; restore needs an empty one.\n"
        f"3. Run `approv restore {backup['destination'] or '<backup folder or s3:// address>'}`"
        " (add `--copy N` for an older copy).\n"
        "4. Run `approv start`."
    )

st.header("Keeping data")
st.caption(
    "Once a day, finished cases older than a workflow's limit lose their answers and attached "
    "files. This cannot be undone here. The audit trail, including comments, is kept. Backups "
    "and history still hold the data until they expire."
)
rules = client.retention()
if rules:
    names = {r["name"]: r for r in rules}
    name = st.selectbox("Workflow", list(names))
    rule = names[name]
    st.write(
        f"Now: remove data {rule['days']} days after a case finishes."
        if rule["days"] else "Now: kept for ever."
    )
    keep = st.checkbox("Keep for ever", value=not rule["days"], key=f"keep_{rule['wf_def_id']}")
    if keep:
        if rule["days"] and st.button("Save rule"):
            client.set_retention(rule["wf_def_id"], None)
            st.rerun()
    else:
        days = st.number_input(
            "Days after finishing", min_value=1, max_value=36500, value=rule["days"] or 365,
            key=f"days_{rule['wf_def_id']}",
        )
        count = client.preview_retention(rule["wf_def_id"], int(days))["expired"]
        st.write(f"{count} finished cases would lose their data at the next daily run.")
        sure = not count or st.checkbox(f"Yes, remove the data of {count} cases", key=f"sure_{name}_{days}")
        if st.button("Save rule", disabled=not sure):
            client.set_retention(rule["wf_def_id"], int(days))
            st.rerun()
