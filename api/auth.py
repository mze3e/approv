"""JWT authentication utilities."""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt

from approv.db import db_manager
from approv.passwords import hash_password, verify_password  # noqa: F401

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24


def secret_key() -> str:
    """Signing key from APPROV_SECRET_KEY, or a random one kept beside the database."""
    key = os.environ.get("APPROV_SECRET_KEY")
    if key:
        return key
    path = f"{db_manager.db_path}.secret"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        key = f.read().strip()
    if not key:
        raise RuntimeError(f"Secret key file is empty: {path}")
    return key


def create_access_token(user_id: int, username: str, roles: list[str]) -> str:
    expire = datetime.now(timezone.utc) + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    payload = {"sub": str(user_id), "username": username, "roles": roles, "exp": expire}
    return jwt.encode(payload, secret_key(), algorithm=ALGORITHM)


def verify_token(token: str) -> dict | None:
    """Decode and verify a JWT. Returns payload dict or None."""
    try:
        return jwt.decode(token, secret_key(), algorithms=[ALGORITHM])
    except JWTError:
        return None
