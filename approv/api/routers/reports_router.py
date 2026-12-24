"""Ready-made and saved reports."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from approv import ai, reporting
from approv.ai import query as ai_query
from approv.access import ADMIN_ROLE
from approv.api.dependencies import get_current_user, get_db
from approv.api.schemas import Answer, AskRequest, ReportRequest, SavedReport
from approv.db import Database
from approv.models import UserContext

router = APIRouter()

MEDIA = {"csv": "text/csv", "parquet": "application/vnd.apache.parquet"}


def reporter(user: UserContext = Depends(get_current_user)) -> UserContext:
    if reporting.workflows_for(user) == []:
        raise HTTPException(status_code=403, detail="You may not read reports")
    return user


@router.get("")
def list_reports(current_user: UserContext = Depends(reporter), db: Database = Depends(get_db)):
    saved = db.execute_read(
        """SELECT r.report_id, r.name, r.description, r.sql, r.created_by, u.username AS author
           FROM reports r LEFT JOIN users u ON u.user_id = r.created_by ORDER BY r.name"""
    )
    admin = ADMIN_ROLE in current_user.roles
    for report in saved:
        report["mine"] = admin or report.pop("created_by") == current_user.user_id
        report.pop("created_by", None)
    return {
        "builtin": reporting.BUILTIN, "saved": saved,
        "tables": {name: list(columns) for name, columns in reporting.TABLES.items()},
    }


@router.post("/run")
def run_report(
    req: ReportRequest,
    current_user: UserContext = Depends(reporter),
    db: Database = Depends(get_db),
):
    limit = reporting.SHOWN_ROWS if req.format == "json" else reporting.EXPORTED_ROWS
    try:
        table, more = reporting.run(reporting.dataset(db, current_user, req.as_of), req.sql, limit)
    except reporting.ReportError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if req.format == "json":
        return {"columns": table.column_names, "rows": reporting.as_rows(table), "more": more}
    content = reporting.to_csv(table) if req.format == "csv" else reporting.to_parquet(table)
    return Response(
        content=content, media_type=MEDIA[req.format],
        headers={"Content-Disposition": f"attachment; filename=report.{req.format}"},
    )


@router.post("/ask", response_model=Answer)
def ask(
    req: AskRequest,
    current_user: UserContext = Depends(reporter),
    db: Database = Depends(get_db),
):
    """Write a query for a question. It is returned to be read, then run like any other."""
    if not ai.available():
        raise HTTPException(status_code=409, detail="AI features are off: no API key is set")
    if not req.question.strip():
        raise HTTPException(status_code=422, detail="Ask a question")
    try:
        return ai_query.question(req.question, reporting.dataset(db, current_user, req.as_of))
    except ai.AIError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("")
def save_report(
    req: SavedReport,
    current_user: UserContext = Depends(reporter),
    db: Database = Depends(get_db),
):
    """Save a new report, or change your own of the same name."""
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Give the report a name")
    values = {"description": req.description.strip(), "sql": req.sql}
    with db.transaction() as tx:
        found = tx.read_one("SELECT report_id, created_by FROM reports WHERE name = ?", (name,))
        if found:
            _must_own(current_user, found)
            tx.update("reports", found["report_id"], values)
            return {"report_id": found["report_id"]}
        row = {"name": name, "created_by": current_user.user_id, **values}
        return {"report_id": tx.insert("reports", row)}


@router.delete("/{report_id}")
def delete_report(
    report_id: int,
    current_user: UserContext = Depends(reporter),
    db: Database = Depends(get_db),
):
    with db.transaction() as tx:
        found = tx.get("reports", report_id)
        if not found:
            raise HTTPException(status_code=404, detail="No such report")
        _must_own(current_user, found)
        tx.delete("reports", report_id)
    return {"message": "Deleted"}


def _must_own(user: UserContext, report: dict) -> None:
    if ADMIN_ROLE not in user.roles and report["created_by"] != user.user_id:
        raise HTTPException(status_code=403, detail="Only its author or an administrator may change it")
