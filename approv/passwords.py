"""Password hashing."""

from __future__ import annotations

import bcrypt

MAX_PASSWORD_BYTES = 72  # bcrypt ignores or rejects anything longer


def password_problem(password: str) -> str | None:
    """Why ``password`` cannot be set, or ``None`` if it can."""
    if not 8 <= len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES:
        return f"Password must be 8 to {MAX_PASSWORD_BYTES} bytes (some characters take more than one)"
    return None


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    # Older bcrypt releases cut long passwords at this length when hashing, so
    # cutting here keeps those accounts working.
    secret = password.encode("utf-8")[:MAX_PASSWORD_BYTES]
    return bcrypt.checkpw(secret, password_hash.encode("utf-8"))
