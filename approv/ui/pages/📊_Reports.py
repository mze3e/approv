"""Where requests wait, how long they take, and questions of your own."""

import pandas as pd
import streamlit as st

from approv.ui.api_client import ApprovClient

st.set_page_config(page_title="Reports", page_icon="📊", layout="wide")

if "token" not in st.session_state or not st.session_state.token:
    st.warning("Please login first.")
    st.stop()

client: ApprovClient = st.session_state.api_client
client.token = st.session_state.token

st.title("📊 Reports")

try:
    ai_on = client.get_me().get("ai")
    catalogue = client.reports()
except Exception as e:
    if "403" in str(e):
        st.info("Reports are for administrators and for people who may read audit records.")
    else:
        st.error(f"Could not load reports: {e}")
    st.stop()

with st.sidebar:
    past = st.toggle("Look at a past date", help="Shows how cases and tasks stood at the end of that day (UTC).")
    as_of = str(st.date_input("As of")) if past else None

builtin = {r["key"]: r for r in catalogue["builtin"]}


def fetch(sql: str) -> pd.DataFrame:
    result = client.run_report(sql, as_of)
    if result["more"]:
        st.caption("Only the first 2,000 rows are shown. A download holds up to 200,000; "
                   "narrow the query if there are more.")
    return pd.DataFrame(result["rows"], columns=result["columns"])


def downloads(sql: str, name: str) -> None:
    left, right = st.columns(2)
    for column, kind in ((left, "csv"), (right, "parquet")):
        # Built only when asked for, then offered to save.
        if column.button(f"Prepare {kind.upper()}", key=f"prepare_{name}_{kind}"):
            column.download_button(
                f"Save {name}.{kind}", client.export_report(sql, kind, as_of),
                file_name=f"{name}.{kind}", key=f"save_{name}_{kind}",
            )


dashboard, query = st.tabs(["Dashboard", "Query"])

with dashboard:
    try:
        cycle = fetch(builtin["cycle_time"]["sql"])
        stuck = fetch(builtin["stuck"]["sql"])
        late = fetch(builtin["overdue"]["sql"])
        workload = fetch(builtin["workload"]["sql"])
        # Counted apart, because the list below is cut off when long.
        overdue = fetch("SELECT count(*) AS n FROM tasks WHERE status = 'open' AND overdue")["n"][0]
    except Exception as e:
        st.error(f"Could not run the dashboard: {e}")
    else:
        if cycle.empty:
            st.info("No cases yet.")
        else:
            figures = st.columns(4)
            figures[0].metric("Cases", int(cycle["started"].sum()))
            figures[1].metric("Running", int(cycle["running"].sum()))
            figures[2].metric("Completed", int(cycle["completed"].sum()))
            figures[3].metric("Overdue tasks", int(overdue))

            st.subheader(builtin["stuck"]["name"])
            st.caption("Total hours cases have waited at each step. The longest bar is the place to look first.")
            if stuck.empty:
                st.info("No tasks yet.")
            else:
                chart = stuck.head(15).assign(where=lambda f: f["workflow"] + " · " + f["step"])
                st.bar_chart(chart, x="where", y="total_hours", horizontal=True,
                             x_label="", y_label="Hours", sort="-total_hours",
                             height=100 + 40 * len(chart))
                st.dataframe(stuck, hide_index=True, width="stretch")
                downloads(builtin["stuck"]["sql"], "stuck")

            for key, frame, empty in (
                ("cycle_time", cycle, ""), ("overdue", late, "Nothing is overdue."),
                ("workload", workload, "No open or recent work."),
            ):
                st.subheader(builtin[key]["name"])
                st.caption(builtin[key]["description"])
                if frame.empty:
                    st.info(empty)
                else:
                    st.dataframe(frame, hide_index=True, width="stretch")
                    downloads(builtin[key]["sql"], key)

with query:
    saved = {r["name"]: r for r in catalogue["saved"]}
    choices = {f"Ready-made: {r['name']}": r for r in catalogue["builtin"]}
    choices.update({f"Saved: {name}": r for name, r in saved.items()})
    picked = st.selectbox("Start from", ["A new query", *choices])
    report = choices.get(picked)
    if report is None and ai_on:
        question = st.text_input("Ask a question in plain words",
                                 help="The AI service gets your question and the names of workflows, steps "
                                 "and fields, never the rows. It writes a query for you to check.")
        if st.button("Write the query", disabled=not question.strip()):
            try:
                with st.spinner("Writing..."):
                    answer = client.ask(question, as_of)
            except Exception as e:
                st.error(str(e))
            else:
                st.session_state.report_answer = answer
                if answer["sql"]:
                    st.session_state.report_sql = answer["sql"]  # run it, with the SQL in view
    answer = st.session_state.get("report_answer") if report is None else None
    if answer:
        st.info(answer["explanation"])
    if report:
        by = f" Saved by {report['author']}." if report.get("author") else ""
        st.caption((report["description"] + by).strip())

    with st.expander("Tables you can query"):
        for table, columns in catalogue["tables"].items():
            st.markdown(f"**{table}**: {', '.join(columns)}")
        st.caption("You see only the workflows you may report on. Times are UTC. SQL is DuckDB's.")

    start = report["sql"] if report else "SELECT * FROM cases ORDER BY started_at DESC"
    if answer and answer["sql"]:
        start = answer["sql"]  # shown with its result, and yours to change
    sql = st.text_area("SQL", value=start, height=220, key=f"sql_{picked}_{hash(start)}")
    if st.button("Run", type="primary"):
        st.session_state.report_sql = sql
    # Kept so that the result survives the next button press.
    if st.session_state.get("report_sql") == sql:
        try:
            result = fetch(sql)
        except Exception as e:
            st.error(str(e))
        else:
            st.dataframe(result, hide_index=True, width="stretch")
            downloads(sql, "report")

    with st.expander("Save this query"):
        mine = bool(report and report.get("mine"))
        name = st.text_input("Name", value=report["name"] if mine else "", key=f"name_{picked}")
        about = st.text_input("What it shows", value=report["description"] if mine else "", key=f"about_{picked}")
        if st.button("Save", disabled=not name.strip()):
            try:
                client.save_report(name, about, sql)
                st.rerun()
            except Exception as e:
                st.error(str(e))
        if mine and st.button(f"Delete “{report['name']}”"):
            client.delete_report(report["report_id"])
            st.rerun()
