"""A hash chain over the audit trail, so that later edits can be detected.

Each entry's hash covers the entry and the hash before it. Someone who can
write to the data could still recompute the whole chain, so record the latest
hash somewhere else from time to time if that matters.
"""

from __future__ import annotations

import hashlib
import json

FIELDS = ["audit_id", "instance_id", "status", "action", "description", "user_id", "role_name", "created_at"]
HEAD = "audit_head"


def entry_hash(previous: str, row: dict) -> str:
    """``row`` holds its time as text, as the API returns it."""
    body = json.dumps([previous, *(row.get(f) for f in FIELDS)], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def verify(rows: list[dict], head: str | None) -> dict:
    """Check every entry, oldest first, and that none is missing from the end."""
    previous = ""
    for row in rows:
        previous = entry_hash(previous, row)
        if previous != row["hash"]:
            return {"ok": False, "entries": len(rows), "first_bad": row["audit_id"], "head": head}
    return {"ok": previous == (head or ""), "entries": len(rows), "first_bad": None, "head": head}


def check(read) -> dict:
    """Verify using ``read(sql) -> list of rows`` with times as text."""
    # One statement, so an entry added meanwhile cannot make head and trail disagree.
    fields = ", ".join(f"a.{f}" for f in [*FIELDS, "hash"])
    rows = read(
        f"SELECT {fields}, s.value AS head FROM (SELECT 1) AS one "
        f"LEFT JOIN audit_trail a ON true LEFT JOIN settings s ON s.name = '{HEAD}' ORDER BY a.audit_id"
    )
    head = rows[0]["head"]
    return verify([r for r in rows if r["audit_id"] is not None], head)
