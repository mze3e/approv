"""ApproV's data, kept in a FlashDuck store.

One process writes. Reads are SQL; writes go through :meth:`Database.transaction`.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import yaml
from flashduck import NotConfirmedError, Store
from flashduck.remote import open_remote

from approv import audit, files, settings
from approv.access import ADMIN_ROLE
from approv.passwords import hash_password, password_problem, verify_password

logger = logging.getLogger(__name__)

TEXT, NUMBER, TIME = "VARCHAR", "BIGINT", "TIMESTAMP"

# table -> (columns, key, unique groups), as first created. Change it only by migration.
_INITIAL = {
    "users": ({
        "user_id": NUMBER, "username": TEXT, "email": TEXT, "phone": TEXT, "password_hash": TEXT,
        "is_active": NUMBER, "created_at": TIME, "updated_at": TIME,
    }, "user_id", ["username"]),
    "roles": ({
        "role_id": NUMBER, "role_name": TEXT, "description": TEXT, "is_active": NUMBER, "created_at": TIME,
    }, "role_id", ["role_name"]),
    "user_roles": ({"user_id": NUMBER, "role_id": NUMBER, "assigned_at": TIME}, ["user_id", "role_id"], []),
    "permissions": ({
        "permission_id": NUMBER, "permission_name": TEXT, "description": TEXT,
    }, "permission_id", ["permission_name"]),
    "role_permissions": ({"role_id": NUMBER, "permission_id": NUMBER}, ["role_id", "permission_id"], []),
    "workflow_definitions": ({
        "wf_def_id": NUMBER, "name": TEXT, "description": TEXT, "workflow_yaml": TEXT,
        "form_yaml": TEXT, "seed_data_json": TEXT, "is_active": NUMBER, "created_at": TIME,
        "updated_at": TIME,
    }, "wf_def_id", ["name"]),
    "workflow_instances": ({
        "instance_id": NUMBER, "wf_def_id": NUMBER, "current_status": TEXT, "form_data": TEXT,
        "started_by": NUMBER, "assigned_role": TEXT, "created_at": TIME, "updated_at": TIME,
        "completed_at": TIME,
    }, "instance_id", []),
    "audit_trail": ({
        "audit_id": NUMBER, "instance_id": NUMBER, "status": TEXT, "action": TEXT,
        "description": TEXT, "user_id": NUMBER, "role_name": TEXT, "created_at": TIME,
    }, "audit_id", []),
    "settings": ({"name": TEXT, "value": TEXT}, "name", []),
    "counters": ({"name": TEXT, "value": NUMBER}, "name", []),
}

# Columns and tables added since, by migration 002.
_NEW_COLUMNS = {"users": {"auth_source": TEXT, "external_id": TEXT}, "audit_trail": {"hash": TEXT}}
_NEW_TABLES = {
    "scoped_roles": (
        {"user_id": NUMBER, "role_id": NUMBER, "wf_def_id": NUMBER}, ["user_id", "role_id", "wf_def_id"], [],
    ),
    # wf_def_id 0 grants the role for every workflow.
    "role_mappings": (
        {"mapping_id": NUMBER, "value": TEXT, "role_id": NUMBER, "wf_def_id": NUMBER},
        "mapping_id", [["value", "role_id", "wf_def_id"]],
    ),
}

# Added by migration 003, for the workflow engine.
_ENGINE_COLUMNS = {"workflow_instances": {
    "version_id": NUMBER, "state_json": TEXT, "status": TEXT, "outcome": TEXT, "parent_id": NUMBER,
    "parent_token": TEXT, "depth": NUMBER,
}}
_ENGINE_TABLES = {
    "workflow_versions": ({
        "version_id": NUMBER, "wf_def_id": NUMBER, "number": NUMBER, "workflow_yaml": TEXT,
        "form_yaml": TEXT, "seed_data_json": TEXT, "published_by": NUMBER, "created_at": TIME,
    }, "version_id", [["wf_def_id", "number"]]),
    "tasks": ({
        "task_id": NUMBER, "instance_id": NUMBER, "wf_def_id": NUMBER, "token_id": TEXT, "step": TEXT,
        "activation": NUMBER, "roles_json": TEXT, "assignee_id": NUMBER, "allow_self": NUMBER,
        "due_at": TIME, "status": TEXT, "action": TEXT, "completed_by": NUMBER, "created_at": TIME,
        "completed_at": TIME,
    }, "task_id", []),
    "jobs": ({
        "job_id": NUMBER, "instance_id": NUMBER, "token_id": TEXT, "task_id": NUMBER, "kind": TEXT,
        "step": TEXT, "run_at": TIME, "status": TEXT, "attempts": NUMBER, "max_attempts": NUMBER,
        "last_error": TEXT, "payload_json": TEXT, "created_at": TIME, "updated_at": TIME,
    }, "job_id", []),
}

# Added by migration 004, for the inbox, attachments and lookup lists.
_USE_COLUMNS = {"tasks": {"claimed_by": NUMBER, "on_behalf_of": NUMBER}}
_USE_TABLES = {
    "delegations": ({
        "delegation_id": NUMBER, "user_id": NUMBER, "delegate_id": NUMBER, "starts_at": TIME,
        "ends_at": TIME, "created_at": TIME,
    }, "delegation_id", []),
    "attachments": ({
        "attachment_id": NUMBER, "instance_id": NUMBER, "name": TEXT, "size": NUMBER, "sha256": TEXT,
        "uploaded_by": NUMBER, "removed_at": TIME, "created_at": TIME,
    }, "attachment_id", []),
    "lookup_lists": ({"name": TEXT, "items_json": TEXT}, "name", []),
}

# Added by migration 005, for reports and retention.
_REPORT_COLUMNS = {"workflow_instances": {"purged_at": TIME}}
_REPORT_TABLES = {
    "reports": ({
        "report_id": NUMBER, "name": TEXT, "description": TEXT, "sql": TEXT, "created_by": NUMBER,
        "created_at": TIME, "updated_at": TIME,
    }, "report_id", ["name"]),
}

# Added by migration 006, for agent steps.
_AGENT_TABLES = {
    "agent_runs": ({
        "run_id": NUMBER, "instance_id": NUMBER, "step": TEXT, "model": TEXT, "inputs_json": TEXT,
        "outputs_json": TEXT, "confidence_pct": NUMBER, "reason": TEXT, "input_tokens": NUMBER,
        "output_tokens": NUMBER, "cost_microusd": NUMBER, "created_at": TIME,
    }, "run_id", []),
}

_DEFINED = {
    **{
        name: ({**columns, **_NEW_COLUMNS.get(name, {}), **_ENGINE_COLUMNS.get(name, {})}, key, unique)
        for name, (columns, key, unique) in _INITIAL.items()
    },
    **_NEW_TABLES,
    **_ENGINE_TABLES,
    **_USE_TABLES,
    **_REPORT_TABLES,
    **_AGENT_TABLES,
}
TABLES = {
    name: ({**columns, **_USE_COLUMNS.get(name, {}), **_REPORT_COLUMNS.get(name, {})}, key, unique)
    for name, (columns, key, unique) in _DEFINED.items()
}

# Tables whose key is a number that ApproV assigns.
ID_COLUMNS = {
    "users": "user_id", "roles": "role_id", "permissions": "permission_id",
    "workflow_definitions": "wf_def_id", "workflow_instances": "instance_id",
    "audit_trail": "audit_id", "role_mappings": "mapping_id",
    "workflow_versions": "version_id", "tasks": "task_id", "jobs": "job_id",
    "delegations": "delegation_id", "attachments": "attachment_id", "reports": "report_id",
    "agent_runs": "run_id",
}


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _plain(rows: list[dict]) -> list[dict]:
    """Times as text, in UTC, which is what the API returns."""
    for row in rows:
        for name, value in row.items():
            if isinstance(value, datetime):
                row[name] = value.isoformat(" ", "seconds")
    return rows


class Tx:
    """Reads and writes that are saved together or not at all."""

    def __init__(self, inner):
        self._inner = inner

    def read(self, sql: str, params: tuple = ()) -> list[dict]:
        return _plain(self._inner.query(sql, list(params)))

    def read_one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.read(sql, params)
        return rows[0] if rows else None

    def get(self, table: str, key) -> dict | None:
        row = self._inner.get(table, key)
        return _plain([row])[0] if row else None

    def insert(self, table: str, row: dict) -> int | None:
        """Add a row. Numbers its key and stamps it; returns the key if numbered."""
        columns = TABLES[table][0]
        row = dict(row)
        for stamp in ("created_at", "updated_at", "assigned_at"):
            if stamp in columns:
                row.setdefault(stamp, now())
        if "is_active" in columns:
            row.setdefault("is_active", 1)
        id_column = ID_COLUMNS.get(table)
        if id_column:
            if row.get(id_column) is None:
                row[id_column] = self._next_id(table)
        if table == "audit_trail":
            row["hash"] = self._chain(row)
        self._inner.insert(table, row)
        return row[id_column] if id_column else None

    def update(self, table: str, key, changes: dict) -> None:
        if "updated_at" in TABLES[table][0]:
            changes = {"updated_at": now(), **changes}
        self._inner.update(table, key, changes)

    def delete(self, table: str, key) -> None:
        self._inner.delete(table, key)

    def set_setting(self, name: str, value: str) -> None:
        if self._inner.get("settings", name):
            self._inner.update("settings", name, {"value": value})
        else:
            self._inner.insert("settings", {"name": name, "value": value})

    def set_counter(self, table: str, value: int) -> None:
        if self._inner.get("counters", table):
            self._inner.update("counters", table, {"value": value})
        else:
            self._inner.insert("counters", {"name": table, "value": value})

    def _chain(self, row: dict) -> str:
        """Extend the audit hash chain with ``row``."""
        head = self._inner.get("settings", audit.HEAD)
        value = audit.entry_hash(head["value"] if head else "", _plain([dict(row)])[0])
        self.set_setting(audit.HEAD, value)
        return value

    def _next_id(self, table: str) -> int:
        counter = self._inner.get("counters", table)
        value = (counter["value"] if counter else 0) + 1
        self.set_counter(table, value)
        return value


def _create_tables(tx) -> None:
    for name, (columns, key, unique) in _INITIAL.items():
        tx.create_table(name, columns, key, unique)


def _add_access_and_audit_chain(tx) -> None:
    for table, columns in _NEW_COLUMNS.items():
        for column, kind in columns.items():
            tx.add_column(table, column, kind)
    for name, (columns, key, unique) in _NEW_TABLES.items():
        tx.create_table(name, columns, key, unique)
    # Chain what was recorded before the chain existed.
    wrapped = Tx(tx)
    previous = ""
    for row in wrapped.read(f"SELECT {', '.join(audit.FIELDS)} FROM audit_trail ORDER BY audit_id"):
        previous = audit.entry_hash(previous, row)
        tx.update("audit_trail", row["audit_id"], {"hash": previous})
    if previous:
        wrapped.set_setting(audit.HEAD, previous)


def adopt_cases(tx: Tx) -> None:
    """Give cases made before the engine had tasks their version and their task."""
    from approv import engine

    for row in tx.read("SELECT instance_id FROM workflow_instances WHERE version_id IS NULL ORDER BY 1"):
        case = tx.get("workflow_instances", row["instance_id"])
        version = engine.current_version(tx, case["wf_def_id"])
        done = case["completed_at"] is not None
        step = case["current_status"]
        tokens = {} if done else {"1": {"step": step, "fork": None}}
        changes = {
            "version_id": version["version_id"], "depth": 0,
            "status": "completed" if done else "running",
            "state_json": json.dumps({"tokens": tokens, "forks": {}, "seq": 1}),
        }
        tx.update("workflow_instances", case["instance_id"], changes)
        if done:
            continue
        try:
            moved = engine.Case(tx, case["instance_id"])
            config = moved.config["steps"].get(step)
            if not config or config["type"] != "task":
                raise ValueError(f"Step '{step}' is not waiting for a user")
            moved._create_tasks("1", step, config)
            moved.save()
        except ValueError as e:
            logger.error("Case %s needs attention: %s", case["instance_id"], e)
            tx.update("workflow_instances", case["instance_id"], {"status": "failed"})


def _add_engine(tx) -> None:
    for table, columns in _ENGINE_COLUMNS.items():
        for column, kind in columns.items():
            tx.add_column(table, column, kind)
    for name, (columns, key, unique) in _ENGINE_TABLES.items():
        tx.create_table(name, columns, key, unique)
    adopt_cases(Tx(tx))


def _add_everyday_use(tx) -> None:
    for table, columns in _USE_COLUMNS.items():
        for column, kind in columns.items():
            tx.add_column(table, column, kind)
    for name, (columns, key, unique) in _USE_TABLES.items():
        tx.create_table(name, columns, key, unique)


def _add_reports(tx) -> None:
    for table, columns in _REPORT_COLUMNS.items():
        for column, kind in columns.items():
            tx.add_column(table, column, kind)
    for name, (columns, key, unique) in _REPORT_TABLES.items():
        tx.create_table(name, columns, key, unique)


def _add_agents(tx) -> None:
    for name, (columns, key, unique) in _AGENT_TABLES.items():
        tx.create_table(name, columns, key, unique)


MIGRATIONS = [
    ("001_initial", _create_tables),
    ("002_access_and_audit_chain", _add_access_and_audit_chain),
    ("003_workflow_engine", _add_engine),
    ("004_everyday_use", _add_everyday_use),
    ("005_reports_and_retention", _add_reports),
    ("006_agents", _add_agents),
]


class Database:
    def __init__(self):
        self._store: Store | None = None
        self.path: Path | None = None
        # True while a save is on this server but not yet in its remote.
        self.unconfirmed = False
        # Held while attached files are added, copied or removed, so that a
        # backup never loses a file it has just listed, nor an upload its file.
        self.files_lock = threading.RLock()

    def open(self, path: str | os.PathLike | None = None, remote: str | None = None) -> None:
        """Open the store, creating it and its tables if needed."""
        self.close()
        self.path = Path(path or settings.data_dir())
        self._store = Store.open(
            self.path,
            remote or os.environ.get("APPROV_REMOTE") or None,
            endpoint_url=os.environ.get("APPROV_S3_ENDPOINT") or None,
            cache=True,  # One request reads dozens of times.
        )
        try:
            self._store.migrate(MIGRATIONS)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._store is not None:
            store, self._store = self._store, None
            store.close()
        self.unconfirmed = False

    @property
    def is_open(self) -> bool:
        return self._store is not None

    def flush(self) -> None:
        """Copy anything still pending to the remote."""
        self.store.flush()
        self.unconfirmed = False

    @property
    def store(self) -> Store:
        if self._store is None:
            raise RuntimeError("The database is not open")
        return self._store

    @property
    def remote_url(self) -> str | None:
        return None if self.store.remote is None else self.store.remote.url

    def execute_read(self, sql: str, params: tuple = ()) -> list[dict]:
        return _plain(self.store.query(sql, list(params)))

    def execute_read_one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.execute_read(sql, params)
        return rows[0] if rows else None

    def setting(self, name: str) -> str | None:
        row = self.store.get("settings", name)
        return row["value"] if row else None

    @contextmanager
    def transaction(self):
        """Run several writes atomically; nothing is saved if the block raises."""
        wrote = False
        try:
            with self.store.transaction() as inner:
                yield Tx(inner)
                wrote = True
        except NotConfirmedError:
            self.unconfirmed = True
            raise
        # A confirmed save carries every earlier one with it.
        if wrote and self.remote_url:
            self.unconfirmed = False

    # --- Storage ---

    def use_remote(self, url: str) -> None:
        """Start copying a store that has no remote to ``url``.

        Raises ``ValueError`` if ``url`` cannot be used.
        """
        if self.remote_url:
            raise ValueError("Storage is already set")
        _check_remote(url)
        path = self.path
        files.copy_out(path, open_remote(url, os.environ.get("APPROV_S3_ENDPOINT") or None))
        try:
            self.open(path, url)
        except BaseException:
            # FlashDuck remembers the remote before its first upload, so forget it again.
            (path / "flashduck.json").write_text(json.dumps({"remote": None, "endpoint_url": None}))
            self.open(path)
            raise

    def backup(self, destination: str) -> int:
        """Copy the store to a folder or ``s3://`` URL; return the copy number."""
        with self.files_lock:
            endpoint = os.environ.get("APPROV_S3_ENDPOINT") or None
            # A server recovered from storage may not have every file yet. Fetch them
            # first, so a backup either holds them all or fails.
            for row in self.execute_read("SELECT sha256 FROM attachments WHERE removed_at IS NULL"):
                files.load(self.path, row["sha256"], self.store.remote)
            number = self.store.backup(destination, endpoint)
            files.copy_out(self.path, open_remote(destination, endpoint))
            return number

    def export_zip(self) -> bytes:
        """A backup of the store as one file, for download."""
        with tempfile.TemporaryDirectory() as tmp:
            self.backup(os.path.join(tmp, "copy"))
            archive = shutil.make_archive(os.path.join(tmp, "approv"), "zip", os.path.join(tmp, "copy"))
            return Path(archive).read_bytes()


def _check_remote(url: str) -> None:
    """Fail before reopening the store if ``url`` is unusable."""
    try:
        remote = open_remote(url, os.environ.get("APPROV_S3_ENDPOINT") or None)
        if remote.list("manifests/"):
            raise ValueError("That location already holds data; use 'approv restore' instead")
        probe = f"probe-{uuid.uuid4().hex}"
        remote.put(probe, b"1", if_absent=True)
        remote.delete(probe)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Cannot write to {url}: {e}") from e


# --- Seeding ---


def init_db(db: Database) -> None:
    """Seed roles, the sample workflow and, if configured, the first users."""
    config_dir = settings.config_dir()
    seed = _load_yaml(config_dir / "users_and_roles.yaml")
    with db.transaction() as tx:
        if not tx.read_one("SELECT 1 FROM roles LIMIT 1"):
            _seed_roles(tx, seed)
        if not tx.read_one("SELECT 1 FROM workflow_definitions LIMIT 1"):
            if (config_dir / "workflow.yaml").exists():
                _seed_workflow_definition(tx, config_dir)
            else:
                from approv import templates

                for template in templates.all_templates():
                    templates.install(tx, template)
        if not tx.read_one("SELECT 1 FROM users LIMIT 1"):
            if os.environ.get("APPROV_SEED_DEMO") == "1":
                _seed_demo_users(tx, seed)
            elif os.environ.get("APPROV_ADMIN_PASSWORD"):
                password = os.environ["APPROV_ADMIN_PASSWORD"]
                problem = password_problem(password)
                if problem:
                    raise ValueError(f"APPROV_ADMIN_PASSWORD: {problem}")
                create_admin(tx, "admin", password)
    _warn_default_passwords(db)


def has_users(db: Database) -> bool:
    return db.execute_read_one("SELECT 1 FROM users LIMIT 1") is not None


def new_setup_code() -> str:
    return secrets.token_urlsafe(9)


def create_user(tx: Tx, username: str, password: str, email: str = "", phone: str = "") -> int:
    return tx.insert("users", {
        "username": username, "email": email, "phone": phone, "password_hash": hash_password(password),
        "auth_source": "local",
    })


def create_admin(tx: Tx, username: str, password: str) -> int:
    role = tx.read_one("SELECT role_id FROM roles WHERE role_name = ?", (ADMIN_ROLE,))
    user_id = create_user(tx, username, password)
    tx.insert("user_roles", {"user_id": user_id, "role_id": role["role_id"]})
    return user_id


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        logger.warning("Seed file not found: %s", path)
        return {}
    return yaml.safe_load(path.read_text()) or {}


def _seed_roles(tx: Tx, seed: dict) -> None:
    roles = dict(seed.get("Role") or {})
    roles.setdefault(ADMIN_ROLE, {"Permissions": ["full_system_access"]})
    permissions: dict[str, int] = {}
    for role_name, role in roles.items():
        role_id = tx.insert("roles", {
            "role_name": role_name, "description": role.get("Description") or f"Seeded role: {role_name}",
        })
        for name in role.get("Permissions") or []:
            if name not in permissions:
                permissions[name] = tx.insert("permissions", {"permission_name": name})
            tx.insert("role_permissions", {"role_id": role_id, "permission_id": permissions[name]})


def _seed_demo_users(tx: Tx, seed: dict) -> None:
    """Sample users whose passwords are their lowercase usernames. Demo only."""
    logger.warning("APPROV_SEED_DEMO=1: sample users have guessable passwords")
    users = {
        name: create_user(tx, name, name.lower(), info.get("email", ""), info.get("phone", ""))
        for name, info in (seed.get("User") or {}).items()
    }
    for role_name, role in (seed.get("Role") or {}).items():
        role_id = tx.read_one("SELECT role_id FROM roles WHERE role_name = ?", (role_name,))["role_id"]
        for name in role.get("Users") or []:
            if name in users:
                tx.insert("user_roles", {"user_id": users[name], "role_id": role_id})


def _warn_default_passwords(db: Database) -> None:
    """Earlier versions seeded passwords equal to the lowercase username."""
    if os.environ.get("APPROV_SEED_DEMO") == "1":
        return
    weak = [
        row["username"]
        for row in db.execute_read("SELECT username, password_hash FROM users WHERE is_active = 1")
        if row["password_hash"] and verify_password(row["username"].lower(), row["password_hash"])
    ]
    if weak:
        logger.warning("Change the default password for: %s", ", ".join(weak))


def _seed_workflow_definition(tx: Tx, config_dir: Path) -> None:
    workflow_path = config_dir / "workflow.yaml"
    form_path = config_dir / "form.yaml"
    data_path = config_dir / "data.json"
    if not workflow_path.exists() or not form_path.exists():
        logger.warning("Workflow or form config not found, skipping seed")
        return
    workflow_yaml = workflow_path.read_text()
    config = yaml.safe_load(workflow_yaml)
    tx.insert("workflow_definitions", {
        "name": config.get("name", "Default Workflow"),
        "description": config.get("description", "Default workflow"),
        "workflow_yaml": workflow_yaml,
        "form_yaml": form_path.read_text(),
        "seed_data_json": data_path.read_text() if data_path.exists() else None,
    })


# Global singleton
db_manager = Database()
