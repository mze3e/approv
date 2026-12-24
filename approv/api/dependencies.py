"""FastAPI dependencies for auth and database access."""

from __future__ import annotations

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from approv.api.auth import session_mark, verify_token
from approv.access import ADMIN_ROLE, AGENT
from approv.db import Database, db_manager, now
from approv.models import UserContext

security = HTTPBearer()


def get_db() -> Database:
    return db_manager


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Database = Depends(get_db),
) -> UserContext:
    """Verify the token, then read the account and roles from the database.

    Reading them on each request means that deactivating a user or removing a
    role takes effect at once.
    """
    payload = verify_token(credentials.credentials)
    user = payload and db.execute_read_one(
        "SELECT user_id, username, password_hash FROM users WHERE user_id = ? AND is_active = 1",
        (int(payload["sub"]),),
    )
    if (not user or user["username"] != payload["username"]
            or payload.get("mark") != session_mark(user["password_hash"])):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    return load_context(db, user["user_id"], user["username"])


def load_context(db: Database, user_id: int, username: str, stand_ins: bool = True) -> UserContext:
    """Everything the account may do, read now."""
    account = db.execute_read_one("SELECT auth_source FROM users WHERE user_id = ?", (user_id,))
    roles = db.execute_read(
        """SELECT r.role_name FROM roles r JOIN user_roles ur ON r.role_id = ur.role_id
           WHERE ur.user_id = ? AND r.is_active = 1 ORDER BY r.role_id""",
        (user_id,),
    )
    permissions = db.execute_read(
        """SELECT DISTINCT p.permission_name FROM permissions p
           JOIN role_permissions rp ON p.permission_id = rp.permission_id
           JOIN user_roles ur ON rp.role_id = ur.role_id
           JOIN roles r ON r.role_id = ur.role_id
           WHERE ur.user_id = ? AND r.is_active = 1""",
        (user_id,),
    )
    workflow_roles: dict[int, list[str]] = {}
    # ADMIN is system-wide only, whatever the data says.
    for row in db.execute_read(
        """SELECT s.wf_def_id, r.role_name FROM scoped_roles s JOIN roles r ON r.role_id = s.role_id
           WHERE s.user_id = ? AND r.is_active = 1 AND r.role_name != ? ORDER BY r.role_id""",
        (user_id, ADMIN_ROLE),
    ):
        workflow_roles.setdefault(row["wf_def_id"], []).append(row["role_name"])
    workflow_permissions: dict[int, list[str]] = {}
    for row in db.execute_read(
        """SELECT DISTINCT s.wf_def_id, p.permission_name FROM scoped_roles s
           JOIN roles r ON r.role_id = s.role_id
           JOIN role_permissions rp ON rp.role_id = s.role_id
           JOIN permissions p ON p.permission_id = rp.permission_id
           WHERE s.user_id = ? AND r.is_active = 1 AND r.role_name != ?""",
        (user_id, ADMIN_ROLE),
    ):
        workflow_permissions.setdefault(row["wf_def_id"], []).append(row["permission_name"])
    return UserContext(
        user_id=user_id,
        username=username,
        is_agent=bool(account) and account["auth_source"] == AGENT,
        # ADMIN is never an agent's, whatever the data says.
        roles=[r["role_name"] for r in roles
               if not (account and account["auth_source"] == AGENT and r["role_name"] == ADMIN_ROLE)],
        permissions=[p["permission_name"] for p in permissions],
        workflow_roles=workflow_roles,
        workflow_permissions=workflow_permissions,
        # One level only: standing in is not passed on.
        delegations=[
            load_context(db, row["user_id"], row["username"], stand_ins=False)
            for row in db.execute_read(
                """SELECT DISTINCT u.user_id, u.username FROM delegations d
                   JOIN users u ON u.user_id = d.user_id AND u.is_active = 1
                   WHERE d.delegate_id = ? AND d.starts_at <= ? AND d.ends_at > ?""",
                (user_id, now(), now()),
            )
        ] if stand_ins else [],
    )


def require_admin(user: UserContext = Depends(get_current_user)) -> UserContext:
    if ADMIN_ROLE not in user.roles:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator role required")
    return user
