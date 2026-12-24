"""Copy a database made by an earlier version of ApproV (SQLite) into the store."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from approv import audit
from approv.access import ADMIN_ROLE
from approv.db import ID_COLUMNS, TABLES, Database, adopt_cases

OLD_TABLES = [
    "users", "roles", "user_roles", "permissions", "role_permissions",
    "workflow_definitions", "workflow_instances", "audit_trail",
]


def read_sqlite(path: str | Path) -> dict[str, list[dict]]:
    """Read and check an old database. Raises ``ValueError`` if it is unsound."""
    if not Path(path).is_file():
        raise ValueError(f"No file {path}")
    source = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        check = source.execute("PRAGMA integrity_check").fetchone()[0]
        found = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = set(OLD_TABLES) - found
        if check != "ok" or missing:
            raise ValueError(f"Not a usable ApproV database (missing: {sorted(missing)})")
        data = {
            table: [dict(r) for r in source.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in OLD_TABLES
        }
    except sqlite3.DatabaseError as e:
        raise ValueError(f"Not a SQLite database: {e}") from e
    finally:
        source.close()

    admins = {r["role_id"] for r in data["roles"] if r["role_name"] == ADMIN_ROLE and r["is_active"]}
    holders = {r["user_id"] for r in data["user_roles"] if r["role_id"] in admins}
    if not any(u["user_id"] in holders and u["is_active"] for u in data["users"]):
        raise ValueError("This database has no active administrator")
    return data


def import_sqlite(db: Database, path: str | Path) -> dict[str, int]:
    """Replace a new store's contents with the old database, all or nothing.

    Refuses a store that already has users or cases.
    """
    data = read_sqlite(path)
    with db.transaction() as tx:
        if tx.read_one("SELECT 1 FROM users LIMIT 1") or tx.read_one("SELECT 1 FROM workflow_instances LIMIT 1"):
            raise ValueError("The store already has users or cases; import into a new one")
        # Drop what a first start seeds, so the old ids can be kept.
        for table in reversed(OLD_TABLES):
            columns, key, _ = TABLES[table]
            keys = [key] if isinstance(key, str) else key
            for row in tx.read(f"SELECT {', '.join(keys)} FROM {table}"):
                tx.delete(table, [row[k] for k in keys])
        if tx.get("settings", audit.HEAD):
            tx.delete("settings", audit.HEAD)
        for table in OLD_TABLES:
            columns = TABLES[table][0]
            for row in data[table]:
                tx.insert(table, {
                    name: _convert(row[name], kind) for name, kind in columns.items() if name in row
                })
            if table in ID_COLUMNS:
                highest = max((row[ID_COLUMNS[table]] for row in data[table]), default=0)
                tx.set_counter(table, highest)
        adopt_cases(tx)
    return {table: len(rows) for table, rows in data.items()}


def _convert(value, kind: str):
    if value is not None and kind == "TIMESTAMP":
        return datetime.fromisoformat(value)
    return value
