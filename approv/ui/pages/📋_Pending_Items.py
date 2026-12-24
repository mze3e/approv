"""Pending workflow items for the logged-in user."""

from datetime import date, datetime, timedelta

import streamlit as st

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

everyone, delegations = {}, []
try:
    everyone = {p["username"]: p["user_id"] for p in client.get_people()}
    delegations = client.get_delegations()
except Exception as e:
    st.error(f"Failed to load people: {e}")
me = st.session_state.user["user_id"]
admin = "ADMIN" in st.session_state.user.get("roles", [])


def do(call, *args):
    try:
        call(*args)
    except Exception as e:
        st.error(str(e))
    else:
        st.rerun()


if not tasks:
    st.info("No pending items for you.")
for task in tasks:
    with st.container(border=True):
        col1, col2, col3, col4 = st.columns([3, 2, 2, 1])
        col1.write(f"**{task['wf_def_name']}** #{task['instance_id']}")
        col1.caption(f"From {task['started_by']}" + (
            f" · for {task['acting_for']}" if task.get("acting_for") else ""))
        col2.write(f"Step: `{task.get('step') or task['current_status']}`")
        if task.get("claimed_by"):
            col2.caption(f"Claimed by {task['claimed_by_name']}")
        col3.write(f"Due: {task['due_at'][:16]} UTC" if task.get("due_at") else "No due date")
        if col4.button("Open", key=f"open_{task['task_id']}"):
            st.session_state.active_instance_id = task["instance_id"]
            st.session_state.active_task_id = task["task_id"]
            st.switch_page("Home.py")
        if task.get("can_claim") and col4.button("Claim", key=f"claim_{task['task_id']}"):
            do(client.claim_task, task["task_id"])
        if task.get("claimed_by") == me and col4.button("Release", key=f"release_{task['task_id']}"):
            do(client.release_task, task["task_id"])
        if admin or task.get("claimed_by") == me:
            with st.expander("Give to someone else"):
                name = st.selectbox("Person", list(everyone), key=f"to_{task['task_id']}")
                if st.button("Reassign", key=f"give_{task['task_id']}", disabled=not everyone):
                    do(client.reassign_task, task["task_id"], everyone[name])

if admin:
    with st.expander("Pass on anyone's task"):
        st.caption("For a task whose holder is away or has left.")
        try:
            held = {t["task_id"]: t for t in client.get_open_tasks()}
        except Exception as e:
            st.error(f"Failed to load open tasks: {e}")
            held = {}
        chosen = st.selectbox("Task", list(held), format_func=lambda i: (
            f"{held[i]['wf_def_name']} #{held[i]['instance_id']} · {held[i]['step']} · "
            f"{held[i]['claimed_by_name'] or 'not claimed'}"))
        name = st.selectbox("Give it to", list(everyone), key="pass_to")
        if st.button("Pass on", disabled=not (held and everyone)):
            do(client.reassign_task, chosen, everyone[name])

st.divider()
st.subheader("Out of office")
st.caption("Someone else can act on your tasks while you are away. They never approve their own requests.")
for item in delegations:
    col1, col2 = st.columns([6, 1])
    col1.write(f"{item['delegate_name']} stands in for {item['username']}, "
               f"{item['starts_at'][:10]} to {(datetime.fromisoformat(item['ends_at']) - timedelta(seconds=1)).date()}")
    if (item["user_id"] == me or admin) and col2.button("Remove", key=f"end_{item['delegation_id']}"):
        do(client.end_delegation, item["delegation_id"])
with st.form("delegate"):
    others = [n for n, i in everyone.items() if i != me]
    name = st.selectbox("Who stands in for you", others)
    col1, col2 = st.columns(2)
    first = col1.date_input("From", value=date.today())
    last = col2.date_input("Until (inclusive)", value=date.today() + timedelta(days=7))
    if st.form_submit_button("Save") and name:
        do(client.add_delegation, {
            "delegate_id": everyone[name], "starts_at": f"{first}T00:00:00", "ends_at": f"{last + timedelta(days=1)}T00:00:00",
        })
