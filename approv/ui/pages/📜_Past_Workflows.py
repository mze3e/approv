"""Historical workflows the user participated in or started."""

import streamlit as st
import pandas as pd

from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="Past Workflows", page_icon="📜", layout="wide")

if "token" not in st.session_state or not st.session_state.token:
    st.warning("Please login first.")
    st.stop()

client: ApprovClient = st.session_state.api_client
client.token = st.session_state.token

st.title("📜 Past Workflows")

# Pagination
col1, col2 = st.columns(2)
page = col1.number_input("Page", min_value=1, value=1, step=1)
page_size = col2.selectbox("Per page", [10, 25, 50], index=1)
offset = (page - 1) * page_size

try:
    workflows = client.get_past_workflows(limit=page_size, offset=offset)
except Exception as e:
    st.error(f"Failed to load workflows: {e}")
    st.stop()

if not workflows:
    st.info("No past workflows found.")
else:
    df = pd.DataFrame(workflows)
    display_cols = [c for c in ["instance_id", "wf_def_name", "current_status", "started_by", "created_at", "completed_at"] if c in df.columns]
    st.dataframe(df[display_cols], width="stretch")

    # View details
    st.subheader("View Details")
    instance_ids = [w["instance_id"] for w in workflows]
    selected_id = st.selectbox("Select workflow instance", instance_ids)

    if selected_id and st.button("Open"):
        st.session_state.active_instance_id = selected_id
        st.session_state.pop("active_task_id", None)
        st.switch_page("Home.py")
