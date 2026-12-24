"""FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from flashduck import FencedError, NotConfirmedError, UniqueError

from approv import ops
from approv.api.routers import (
    admin_router, auth_router, form_router, reports_router, setup_router, tasks_router,
    workflow_router,
)
from approv.db import Database, db_manager, has_users, init_db, new_setup_code
from approv.worker import Worker, recover

logger = logging.getLogger(__name__)

DAY = 24 * 3600


# Held while the maintenance thread uses the store, which cancelling its task does not stop.
maintenance_lock = threading.Lock()


def maintain(db: Database) -> None:
    """Apply retention rules and keep the store small."""
    with maintenance_lock:
        if not db.is_open:
            return
        cleared = ops.apply_retention(db)
        if cleared:
            logger.info("Retention removed the data of %s cases", cleared)
        with db.files_lock:  # not while a backup is reading the files compaction removes
            db.store.compact(keep_days=float(os.environ.get("APPROV_HISTORY_DAYS", "30")))


def scheduled_backup(db: Database) -> None:
    """Write a backup if one is owed."""
    with maintenance_lock:
        if db.is_open and ops.backup_due(db):
            destination = os.environ["APPROV_BACKUP"]
            logger.info("Backup %s written to %s", ops.backup(db, destination), destination)


def flush(db: Database) -> None:
    with maintenance_lock:
        if db.is_open:
            db.flush()


async def retry_copy(db: Database):
    """After a failed upload, keep trying so the copy catches up without another save."""
    while True:
        await asyncio.sleep(30)
        if db.unconfirmed:
            try:
                await asyncio.to_thread(flush, db)
            except Exception:
                logger.warning("Still cannot copy to storage", exc_info=True)


async def daily_maintenance(db: Database):
    delay = 3600
    while True:
        await asyncio.sleep(delay)
        delay = DAY
        try:
            await asyncio.to_thread(maintain, db)
        except Exception:
            logger.exception("Maintenance failed; will try again tomorrow")


async def backups(db: Database):
    delay = 60
    while True:
        await asyncio.sleep(delay)
        delay = 600
        try:
            await asyncio.to_thread(scheduled_backup, db)
        except Exception:
            logger.exception("Backup failed; will try again")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db_manager.open()
    try:
        init_db(db_manager)
        app.state.setup_lock = threading.Lock()
        app.state.setup_code = None
        if not has_users(db_manager):
            app.state.setup_code = new_setup_code()
            logger.warning("Finish setup in the browser. Setup code: %s", app.state.setup_code)
            if os.path.exists("approv.db"):
                logger.warning(
                    "Found approv.db from an earlier version. To keep its data, stop ApproV "
                    "and run: approv import-sqlite approv.db"
                )
        tasks = [
            asyncio.create_task(daily_maintenance(db_manager)),
            asyncio.create_task(retry_copy(db_manager)),
            asyncio.create_task(backups(db_manager)),
        ]
        recover(db_manager)
        # 0 turns the worker off; tests then run due jobs themselves.
        interval = float(os.environ.get("APPROV_WORKER_SECONDS", "1"))
        worker = Worker(db_manager, interval) if interval else None
        if worker:
            worker.start()
        app.state.worker = worker
        try:
            yield
        finally:
            if worker:
                await asyncio.to_thread(worker.stop)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        with maintenance_lock:
            db_manager.close()


app = FastAPI(
    title="ApproV API",
    description="Workflow approval engine API",
    version="2.0.0",
    lifespan=lifespan,
)

# Streamlit calls the API from the server, so no browser origin needs access
# unless one is listed here (comma separated).
cors_origins = [o.strip() for o in os.environ.get("APPROV_CORS_ORIGINS", "").split(",") if o.strip()]
if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )


@app.exception_handler(UniqueError)
def already_exists(request: Request, exc: UniqueError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(NotConfirmedError)
def not_confirmed(request: Request, exc: NotConfirmedError):
    logger.error("%s", exc)
    detail = "Saved on the server, but not yet copied to storage. Reload before trying again."
    return JSONResponse(status_code=503, content={"detail": detail})


@app.exception_handler(FencedError)
def fenced(request: Request, exc: FencedError):
    logger.error("%s", exc)
    detail = "Another server has taken over this data. Restart ApproV."
    return JSONResponse(status_code=503, content={"detail": detail})


app.include_router(setup_router.router, prefix="/setup", tags=["Setup"])
app.include_router(auth_router.router, prefix="/auth", tags=["Authentication"])
app.include_router(workflow_router.router, prefix="/workflows", tags=["Workflows"])
app.include_router(form_router.router, prefix="/forms", tags=["Forms"])
app.include_router(tasks_router.router, prefix="/tasks", tags=["Tasks"])
app.include_router(reports_router.router, prefix="/reports", tags=["Reports"])
app.include_router(admin_router.router, prefix="/admin", tags=["Administration"])


@app.get("/health")
def health_check():
    return {"status": "ok", "unconfirmed": db_manager.unconfirmed}
