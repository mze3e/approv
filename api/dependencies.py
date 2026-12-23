"""FastAPI dependencies for auth and database access."""

from __future__ import annotations

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from api.auth import verify_token
from approv.access import ADMIN_ROLE
from approv.db import DatabaseManager, db_manager
from approv.models import UserContext

security = HTTPBearer()


def get_db() -> DatabaseManager:
    return db_manager


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: DatabaseManager = Depends(get_db),
) -> UserContext:
    """Verify the token, then read the account and roles from the database.

    Reading them on each request means that deactivating a user or removing a
    role takes effect at once.
    """
    payload = verify_token(credentials.credentials)
    user = payload and db.execute_read_one(
        "SELECT user_id, username FROM users WHERE user_id = ? AND is_active = 1",
        (int(payload["sub"]),),
    )
    if not user or user["username"] != payload["username"]:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    roles = db.execute_read(
        """SELECT r.role_name FROM roles r JOIN user_roles ur ON r.role_id = ur.role_id
           WHERE ur.user_id = ? AND r.is_active = 1 ORDER BY r.role_id""",
        (user["user_id"],),
    )
    permissions = db.execute_read(
        """SELECT DISTINCT p.permission_name FROM permissions p
           JOIN role_permissions rp ON p.permission_id = rp.permission_id
           JOIN user_roles ur ON rp.role_id = ur.role_id
           JOIN roles r ON r.role_id = ur.role_id
           WHERE ur.user_id = ? AND r.is_active = 1""",
        (user["user_id"],),
    )
    return UserContext(
        user_id=user["user_id"],
        username=user["username"],
        roles=[r["role_name"] for r in roles],
        permissions=[p["permission_name"] for p in permissions],
    )


def require_admin(user: UserContext = Depends(get_current_user)) -> UserContext:
    if ADMIN_ROLE not in user.roles:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator role required")
    return user
