"""Attached files: kept beside the data, named by their checksum, copied to the remote."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from flashduck import Store

FOLDER = "attachments"


def save(data_path: Path, content: bytes, remote=None) -> str:
    """Keep ``content`` and return its checksum. Copied to ``remote`` before returning."""
    digest = hashlib.sha256(content).hexdigest()
    if remote is not None:
        remote.put(f"{FOLDER}/{digest}", content)
    _write(data_path / FOLDER / digest, content)
    return digest


def load(data_path: Path, digest: str, remote=None) -> bytes:
    """Read a file, fetching it from ``remote`` if this server does not have it."""
    path = data_path / FOLDER / digest
    content = path.read_bytes() if path.exists() else None
    if content is None and remote is not None:
        content = remote.get(f"{FOLDER}/{digest}")
        if content is not None and hashlib.sha256(content).hexdigest() == digest:
            _write(path, content)
    if content is None or hashlib.sha256(content).hexdigest() != digest:
        raise OSError("The file is missing or has been changed")
    return content


def delete(data_path: Path, digest: str, remote=None) -> None:
    """Remove a file here and in ``remote``."""
    if remote is not None:
        remote.delete(f"{FOLDER}/{digest}")
    (data_path / FOLDER / digest).unlink(missing_ok=True)


def copy_out(data_path: Path, remote) -> None:
    """Copy every file kept here that ``remote`` does not hold yet."""
    folder = data_path / FOLDER
    if not folder.is_dir():
        return
    held = remote.list(f"{FOLDER}/")
    for path in folder.iterdir():
        if len(path.name) == 64 and f"{FOLDER}/{path.name}" not in held:
            remote.put(f"{FOLDER}/{path.name}", path.read_bytes())


def copy_in(data_path: Path, origin) -> None:
    """Fetch every file ``origin`` holds, after a restore."""
    for key in origin.list(f"{FOLDER}/"):
        name = key.rsplit("/", 1)[-1]
        content = origin.get(f"{FOLDER}/{name}")
        if content is not None and hashlib.sha256(content).hexdigest() == name:
            _write(data_path / FOLDER / name, content)


def missing(data_path: Path) -> list[str]:
    """Names of attached files that the restored store lists but does not hold intact."""
    with Store.open(data_path, read_only=True) as store:
        if not store.query("SELECT 1 FROM information_schema.tables WHERE table_name = 'attachments'"):
            return []  # a backup from before there were attachments
        rows = store.query("SELECT name, sha256 FROM attachments WHERE removed_at IS NULL")
    bad = []
    for row in rows:
        try:
            load(data_path, row["sha256"])
        except OSError:
            bad.append(row["name"])
    return sorted(bad)


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A name of its own, so two writers of one file do not take each other's.
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(content)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
