"""JWT authentication utilities."""

from __future__ import annotations

import hashlib
import os
import secrets
import tempfile
from datetime import datetime, timedelta, timezone

import jwt

from approv import settings
from approv.passwords import hash_password, verify_password  # noqa: F401

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24
# Shorter, so that roles removed at the provider take effect the same working day.
SSO_TOKEN_EXPIRE_HOURS = 8


def secret_key() -> str:
    """Signing key from APPROV_SECRET_KEY, or a random one kept in the data folder."""
    key = os.environ.get("APPROV_SECRET_KEY")
    if key:
        return key
    path = str(settings.data_dir() / "secret.key")
    if not os.path.exists(path):
        _create_secret(path)
    with open(path) as f:
        key = f.read().strip()
    if not key:
        raise RuntimeError(f"Secret key file is empty: {path}")
    return key


def _create_secret(path: str) -> None:
    """Write the key elsewhere, then link it into place so no reader sees half of it."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))  # mode 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
        os.link(tmp, path)
    except FileExistsError:
        pass  # another request got there first
    finally:
        os.remove(tmp)


def session_mark(password_hash: str | None) -> str:
    """Changes when the password does, which ends the sessions signed in before."""
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:16]


def create_access_token(
    user_id: int, username: str, roles: list[str], password_hash: str | None = None,
    hours: int = ACCESS_TOKEN_EXPIRE_HOURS,
) -> str:
    expire = datetime.now(timezone.utc) + timedelta(hours=hours)
    payload = {"sub": str(user_id), "username": username, "roles": roles, "exp": expire,
               "mark": session_mark(password_hash)}
    return jwt.encode(payload, secret_key(), algorithm=ALGORITHM)


def verify_token(token: str) -> dict | None:
    """Decode and verify a JWT. Returns payload dict or None."""
    try:
        return jwt.decode(token, secret_key(), algorithms=[ALGORITHM])
    except jwt.InvalidTokenError:
        return None
