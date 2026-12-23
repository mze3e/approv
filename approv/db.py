from __future__ import annotations

import sqlite3
import os
import json
import logging
import secrets
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import yaml

from approv.access import ADMIN_ROLE
from approv.passwords import hash_password, password_problem, verify_password

logger = logging.getLogger(__name__)

_write_lock = threading.Lock()

REQUIRED_TABLES = {
    "users", "roles", "user_roles", "permissions", "role_permissions",
    "workflow_definitions", "workflow_instances", "audit_trail",
}


class DatabaseManager:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.environ.get("APPROV_DB_PATH", "approv.db")

    def get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        return conn

    def execute_write(self, sql: str, params: tuple = ()) -> int:
        """Thread-safe write operation. Returns lastrowid."""
        with _write_lock:
            conn = self.get_connection()
            try:
                cur = conn.execute(sql, params)
                conn.commit()
                return cur.lastrowid
            finally:
                conn.close()

    def execute_write_many(self, statements: list[tuple[str, tuple]]) -> None:
        """Execute multiple write statements in a single transaction."""
        with _write_lock:
            conn = self.get_connection()
            try:
                for sql, params in statements:
                    conn.execute(sql, params)
                conn.commit()
            finally:
                conn.close()

    def execute_read(self, sql: str, params: tuple = ()) -> list[dict]:
        """Read operation. Returns list of dicts."""
        conn = self.get_connection()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def execute_read_one(self, sql: str, params: tuple = ()) -> dict | None:
        """Read single row. Returns dict or None."""
        conn = self.get_connection()
        try:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        """Run several statements atomically; rolls back on any error."""
        with _write_lock:
            conn = self.get_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    # --- Backup / Export / Import ---

    def backup_to_file(self, backup_path: str):
        """Hot backup using sqlite3.backup() API."""
        src = sqlite3.connect(self.db_path)
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

    def backup_to_s3(self, bucket: str, prefix: str | None = None) -> str:
        """Backup DB to S3 with timestamped key. Returns the S3 key."""
        import boto3

        prefix = prefix or os.environ.get("APPROV_S3_PREFIX", "backups/approv")
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S_%f")
        with tempfile.TemporaryDirectory() as tmp:
            backup_path = os.path.join(tmp, "backup.db")
            self.backup_to_file(backup_path)
            key = f"{prefix}/approv_{timestamp}.db"
            boto3.client("s3").upload_file(backup_path, bucket, key)
        return key

    def restore_from_s3(self, bucket: str, key: str):
        """Download a backup from S3 and load it into the current DB."""
        import boto3

        with tempfile.TemporaryDirectory() as tmp:
            restore_path = os.path.join(tmp, "restore.db")
            boto3.client("s3").download_file(bucket, key, restore_path)
            self._load_from_file(restore_path)

    def list_s3_backups(self, bucket: str, prefix: str | None = None) -> list[dict]:
        """List available backups in S3."""
        import boto3

        prefix = prefix or os.environ.get("APPROV_S3_PREFIX", "backups/approv")
        s3 = boto3.client("s3")
        response = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
        backups = []
        for obj in response.get("Contents", []):
            backups.append({
                "key": obj["Key"],
                "size": obj["Size"],
                "last_modified": obj["LastModified"].isoformat(),
            })
        return sorted(backups, key=lambda x: x["last_modified"], reverse=True)

    def export_db(self) -> bytes:
        """Return DB file bytes for download."""
        with tempfile.TemporaryDirectory() as tmp:
            backup_path = os.path.join(tmp, "export.db")
            self.backup_to_file(backup_path)
            with open(backup_path, "rb") as f:
                return f.read()

    def import_db(self, db_bytes: bytes):
        """Replace the current data with an uploaded database."""
        with tempfile.TemporaryDirectory() as tmp:
            import_path = os.path.join(tmp, "import.db")
            with open(import_path, "wb") as f:
                f.write(db_bytes)
            self._load_from_file(import_path)

    def _load_from_file(self, path: str):
        """Check ``path`` is a sound ApproV database, then copy it over the live one.

        The SQLite backup API is used because replacing the file underneath an
        open write-ahead log can corrupt it. Raises ``ValueError`` if unsound.
        """
        source = sqlite3.connect(path)
        try:
            try:
                check = source.execute("PRAGMA integrity_check").fetchone()[0]
                tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            except sqlite3.DatabaseError as e:
                raise ValueError(f"Not a SQLite database: {e}") from e
            missing = REQUIRED_TABLES - tables
            if check != "ok" or missing:
                raise ValueError(f"Not a usable ApproV database (missing: {sorted(missing)})")
            admins = source.execute(
                """SELECT COUNT(*) FROM users u
                   JOIN user_roles ur ON ur.user_id = u.user_id
                   JOIN roles r ON r.role_id = ur.role_id
                   WHERE r.role_name = ? AND r.is_active = 1 AND u.is_active = 1""",
                (ADMIN_ROLE,),
            ).fetchone()[0]
            if not admins:
                raise ValueError("This database has no active administrator")
            with _write_lock:
                target = self.get_connection()
                try:
                    source.backup(target)
                finally:
                    target.close()
        finally:
            source.close()


def init_db(db_manager: DatabaseManager, config_dir: str | None = None):
    """Create all tables and seed initial data."""
    config_dir = config_dir or os.environ.get("APPROV_CONFIG_DIR", "config")

    conn = db_manager.get_connection()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                email TEXT,
                phone TEXT,
                password_hash TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS roles (
                role_id INTEGER PRIMARY KEY AUTOINCREMENT,
                role_name TEXT NOT NULL UNIQUE,
                description TEXT,
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS user_roles (
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                role_id INTEGER NOT NULL REFERENCES roles(role_id),
                assigned_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS permissions (
                permission_id INTEGER PRIMARY KEY AUTOINCREMENT,
                permission_name TEXT NOT NULL UNIQUE,
                description TEXT
            );

            CREATE TABLE IF NOT EXISTS role_permissions (
                role_id INTEGER NOT NULL REFERENCES roles(role_id),
                permission_id INTEGER NOT NULL REFERENCES permissions(permission_id),
                PRIMARY KEY (role_id, permission_id)
            );

            CREATE TABLE IF NOT EXISTS workflow_definitions (
                wf_def_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT,
                workflow_yaml TEXT NOT NULL,
                form_yaml TEXT NOT NULL,
                seed_data_json TEXT,
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS workflow_instances (
                instance_id INTEGER PRIMARY KEY AUTOINCREMENT,
                wf_def_id INTEGER NOT NULL REFERENCES workflow_definitions(wf_def_id),
                current_status TEXT NOT NULL DEFAULT 'start',
                form_data TEXT NOT NULL,
                started_by INTEGER NOT NULL REFERENCES users(user_id),
                assigned_role TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                completed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS audit_trail (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                instance_id INTEGER NOT NULL REFERENCES workflow_instances(instance_id),
                status TEXT NOT NULL,
                action TEXT NOT NULL,
                description TEXT,
                user_id INTEGER REFERENCES users(user_id),
                role_name TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );
        """)
        conn.commit()

        # Seed data from users_and_roles.yaml if tables are empty
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if user_count == 0:
            _seed_data(conn, config_dir)
        else:
            _warn_default_passwords(conn)

        # Seed workflow definition from config if empty
        wf_count = conn.execute("SELECT COUNT(*) FROM workflow_definitions").fetchone()[0]
        if wf_count == 0:
            _seed_workflow_definition(conn, config_dir)

        conn.commit()
    finally:
        conn.close()


def _seed_data(conn: sqlite3.Connection, config_dir: str):
    """Seed users, roles, and permissions from users_and_roles.yaml."""
    yaml_path = Path(config_dir) / "users_and_roles.yaml"
    if not yaml_path.exists():
        logger.warning(f"Seed file not found: {yaml_path}")
        return

    with open(yaml_path, "r") as f:
        data = yaml.safe_load(f)

    # Insert roles and collect permissions
    all_permissions = set()
    role_map = {}  # role_name -> role_id
    for role_name, role_data in data.get("Role", {}).items():
        conn.execute(
            "INSERT OR IGNORE INTO roles (role_name, description) VALUES (?, ?)",
            (role_name, f"Seeded role: {role_name}"),
        )
        row = conn.execute("SELECT role_id FROM roles WHERE role_name = ?", (role_name,)).fetchone()
        role_map[role_name] = row[0]

        for perm in role_data.get("Permissions", []):
            all_permissions.add(perm)

    # Insert permissions
    perm_map = {}  # perm_name -> perm_id
    for perm_name in all_permissions:
        conn.execute(
            "INSERT OR IGNORE INTO permissions (permission_name) VALUES (?)",
            (perm_name,),
        )
        row = conn.execute("SELECT permission_id FROM permissions WHERE permission_name = ?", (perm_name,)).fetchone()
        perm_map[perm_name] = row[0]

    # Link roles to permissions
    for role_name, role_data in data.get("Role", {}).items():
        role_id = role_map[role_name]
        for perm_name in role_data.get("Permissions", []):
            perm_id = perm_map[perm_name]
            conn.execute(
                "INSERT OR IGNORE INTO role_permissions (role_id, permission_id) VALUES (?, ?)",
                (role_id, perm_id),
            )

    if os.environ.get("APPROV_SEED_DEMO") == "1":
        _seed_demo_users(conn, data, role_map)
    else:
        _seed_admin(conn, role_map["ADMIN"])


def _create_user(conn, username: str, password: str, email: str = "", phone: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO users (username, email, phone, password_hash) VALUES (?, ?, ?, ?)",
        (username, email, phone, hash_password(password)),
    )
    return cur.lastrowid


def _seed_admin(conn: sqlite3.Connection, admin_role_id: int):
    """Create the single first-run account."""
    password = os.environ.get("APPROV_ADMIN_PASSWORD")
    if password and password_problem(password):
        raise ValueError(f"APPROV_ADMIN_PASSWORD: {password_problem(password)}")
    if not password:
        password = secrets.token_urlsafe(16)
        logger.warning("Created user 'admin' with password: %s  (shown only once)", password)
    user_id = _create_user(conn, "admin", password)
    conn.execute("INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)", (user_id, admin_role_id))


def _seed_demo_users(conn: sqlite3.Connection, data: dict, role_map: dict):
    """Sample users whose passwords are their lowercase usernames. Demo only."""
    logger.warning("APPROV_SEED_DEMO=1: sample users have guessable passwords")
    user_map = {
        username: _create_user(conn, username, username.lower(), info.get("email", ""), info.get("phone", ""))
        for username, info in data.get("User", {}).items()
    }
    for role_name, role_data in data.get("Role", {}).items():
        for username in role_data.get("Users", []):
            if username in user_map:
                conn.execute(
                    "INSERT OR IGNORE INTO user_roles (user_id, role_id) VALUES (?, ?)",
                    (user_map[username], role_map[role_name]),
                )


def _warn_default_passwords(conn: sqlite3.Connection):
    """Earlier versions seeded passwords equal to the lowercase username."""
    if os.environ.get("APPROV_SEED_DEMO") == "1":
        return
    weak = [
        row["username"]
        for row in conn.execute("SELECT username, password_hash FROM users WHERE is_active = 1")
        if verify_password(row["username"].lower(), row["password_hash"])
    ]
    if weak:
        logger.warning("Change the default password for: %s", ", ".join(weak))


def _seed_workflow_definition(conn: sqlite3.Connection, config_dir: str):
    """Seed initial workflow definition from config files."""
    config_path = Path(config_dir)
    workflow_path = config_path / "workflow.yaml"
    form_path = config_path / "form.yaml"
    data_path = config_path / "data.json"

    if not workflow_path.exists() or not form_path.exists():
        logger.warning("Workflow or form config not found, skipping seed")
        return

    with open(workflow_path, "r") as f:
        workflow_yaml = f.read()
    with open(form_path, "r") as f:
        form_yaml = f.read()

    seed_data_json = None
    if data_path.exists():
        with open(data_path, "r") as f:
            seed_data_json = f.read()

    # Parse description from workflow YAML
    wf_config = yaml.safe_load(workflow_yaml)
    description = wf_config.get("description", "Default workflow")

    conn.execute(
        "INSERT INTO workflow_definitions (name, description, workflow_yaml, form_yaml, seed_data_json) VALUES (?, ?, ?, ?, ?)",
        ("Default Workflow", description, workflow_yaml, form_yaml, seed_data_json),
    )


# Global singleton
db_manager = DatabaseManager()
