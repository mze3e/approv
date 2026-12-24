"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from approv import ai, oidc, sso, throttle
from approv.api.auth import SSO_TOKEN_EXPIRE_HOURS, create_access_token, hash_password, verify_password
from approv.api.dependencies import get_current_user, get_db, load_context
from approv.api.schemas import LoginRequest, LoginResponse, SsoRequest, UserInfo
from approv.db import Database, has_users
from approv.models import UserContext

router = APIRouter()

# Checked when there is no such account, so that the answer takes as long.
NO_PASSWORD = hash_password("no account has this password")


@router.post("/login", response_model=LoginResponse)
def login(req: LoginRequest, db: Database = Depends(get_db)):
    user = db.execute_read_one(
        "SELECT user_id, username, email, password_hash, is_active, auth_source FROM users "
        "WHERE username = ? AND COALESCE(auth_source, 'local') IN ('local', 'agent')",
        (req.username,),
    )
    delay = throttle.wait(req.username)
    if delay:
        raise HTTPException(
            status_code=429, detail=f"Too many wrong passwords. Try again in {delay // 60 + 1} minutes.",
            headers={"Retry-After": str(delay)},
        )
    right = verify_password(req.password, user["password_hash"] if user else NO_PASSWORD)
    if not user or not right:
        throttle.failed(req.username)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    throttle.passed(req.username)
    # Said only to someone who knows the password.
    if not user["is_active"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is disabled")

    # Get user roles
    roles = db.execute_read(
        """SELECT r.role_name FROM roles r
           JOIN user_roles ur ON r.role_id = ur.role_id
           WHERE ur.user_id = ?""",
        (user["user_id"],),
    )
    role_names = [r["role_name"] for r in roles]

    token = create_access_token(user["user_id"], user["username"], role_names, user["password_hash"])

    return LoginResponse(
        access_token=token,
        user=UserInfo(
            user_id=user["user_id"],
            username=user["username"],
            email=user.get("email"),
            roles=role_names,
            auth_source=user["auth_source"] or "local",
        ),
    )


@router.get("/config")
def sign_in_options():
    return {"sso": oidc.enabled()}


@router.post("/sso", response_model=LoginResponse)
def sso_login(req: SsoRequest, db: Database = Depends(get_db)):
    """Exchange a verified identity token for an ApproV token."""
    try:
        claims = oidc.verify_id_token(req.id_token)
    except oidc.TokenError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))
    # The local administrator from setup must exist before anyone signs in.
    if not has_users(db):
        raise HTTPException(status_code=409, detail="Finish setup first")
    values = claims.get(oidc.roles_claim()) or []
    values = [values] if isinstance(values, str) else [str(v) for v in values]
    try:
        with db.transaction() as tx:
            user_id = sso.sign_in(tx, claims, values)
    except sso.Refused as e:
        raise HTTPException(status_code=403, detail=str(e))
    user = db.execute_read_one("SELECT user_id, username, email FROM users WHERE user_id = ?", (user_id,))
    context = load_context(db, user_id, user["username"])
    token = create_access_token(user_id, user["username"], context.roles, hours=SSO_TOKEN_EXPIRE_HOURS)
    return LoginResponse(
        access_token=token,
        user=UserInfo(user_id=user_id, username=user["username"], email=user["email"], roles=context.roles),
    )


@router.get("/me", response_model=UserInfo)
def get_me(
    current_user: UserContext = Depends(get_current_user),
    db: Database = Depends(get_db),
):
    user = db.execute_read_one(
        "SELECT user_id, username, email, auth_source FROM users WHERE user_id = ?",
        (current_user.user_id,),
    )
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    return UserInfo(
        user_id=user["user_id"],
        username=user["username"],
        email=user.get("email"),
        roles=current_user.roles,
        permissions=current_user.permissions,
        auth_source=user["auth_source"] or "local",
        ai=ai.available(),
    )
