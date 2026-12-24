"""Pending workflow items for the logged-in user."""

import streamlit as st
import pandas as pd

from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="Pending Items", page_icon="📋", layout="wide")

if "token" not in st.session_state or not st.session_state.token:
    st.warning("Please login first.")
    st.stop()

client: ApprovClient = st.session_state.api_client
client.token = st.session_state.token

st.title("📋 Pending Items")
st.caption("Workflow items requiring your action")

try:
    tasks = client.get_pending_tasks()
except Exception as e:
    st.error(f"Failed to load pending tasks: {e}")
    st.stop()

if not tasks:
    st.info("No pending items for your role.")
else:
    for task in tasks:
        with st.container(border=True):
            col1, col2, col3, col4 = st.columns([3, 2, 2, 1])
            col1.write(f"**{task['wf_def_name']}**")
            col2.write(f"Step: `{task.get('step') or task['current_status']}`")
            col3.write(f"Due: {task['due_at'][:16]} UTC" if task.get("due_at") else "No due date")
            if col4.button("Open", key=f"open_{task['task_id']}"):
                st.session_state.active_instance_id = task["instance_id"]
                st.session_state.active_task_id = task["task_id"]
                st.switch_page("Home.py")

    st.divider()
    st.subheader("Summary")
    df = pd.DataFrame(tasks)
    display_cols = [c for c in ["instance_id", "wf_def_name", "step", "due_at", "updated_at"] if c in df.columns]
    st.dataframe(df[display_cols], width="stretch")
