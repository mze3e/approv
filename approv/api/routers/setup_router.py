"""First-run setup: organisation name, storage and the first administrator."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from approv.api.dependencies import get_db
from approv.db import Database, create_admin, has_users
from approv.passwords import password_problem

router = APIRouter()


class SetupStatus(BaseModel):
    needed: bool
    organisation: str | None = None
    storage: str | None = None


class SetupRequest(BaseModel):
    code: str
    organisation: str
    username: str
    password: str
    storage: str | None = None


@router.get("", response_model=SetupStatus)
def setup_status(db: Database = Depends(get_db)):
    needed = not has_users(db)
    return SetupStatus(
        needed=needed,
        organisation=db.setting("organisation"),
        # Where the data goes is nobody's business once setup is over.
        storage=db.remote_url if needed else None,
    )


@router.post("", response_model=SetupStatus)
def run_setup(req: SetupRequest, request: Request, db: Database = Depends(get_db)):
    if has_users(db):
        raise HTTPException(status_code=409, detail="Setup is already done")
    code = request.app.state.setup_code
    if not code or not hmac.compare_digest(req.code.strip().encode(), code.encode()):
        raise HTTPException(status_code=403, detail="Wrong setup code; it is printed where ApproV was started")
    organisation, username = req.organisation.strip(), req.username.strip()
    if not organisation or not username:
        raise HTTPException(status_code=422, detail="Organisation and username are required")
    problem = password_problem(req.password)
    if problem:
        raise HTTPException(status_code=422, detail=problem)

    with request.app.state.setup_lock:
        # Checked again here: a request that lost the race must change nothing.
        if has_users(db):
            raise HTTPException(status_code=409, detail="Setup is already done")
        if req.storage and req.storage.strip():
            try:
                db.use_remote(req.storage.strip())
            except Exception as e:
                raise HTTPException(status_code=422, detail=f"Cannot use that storage: {e}")
        with db.transaction() as tx:
            if tx.read_one("SELECT 1 FROM users LIMIT 1"):
                raise HTTPException(status_code=409, detail="Setup is already done")
            create_admin(tx, username, req.password)
            tx.set_setting("organisation", organisation)

    request.app.state.setup_code = None
    return SetupStatus(needed=False, organisation=organisation)
