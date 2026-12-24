"""Upgrade test: make data with each earlier version, then open it with this one.

    python tests/upgrade/run.py            # every version below
    python tests/upgrade/run.py 2ee2427    # one of them

Needs the git history. Versions before phase 2 kept a SQLite file, which is
upgraded with ``approv import-sqlite``; later ones are opened in place.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

VERSIONS = {  # the last commit of each released step, oldest first
    "b40e119": "original",
    "84f750e": "phase 0",
    "5f3d422": "phase 2",
    "3e44d18": "phase 3",
    "2ee2427": "phase 4",
    "7ca7f89": "phase 5",
    "b43f7f8": "phase 6",
    "45a0dd1": "phase 7",
}
SQLITE = {"b40e119", "84f750e"}
# Its sample has a step with no role whose box only another role may tick.
NEEDS_PASSING_ON = {"b40e119"}


def run(command: list[str], cwd: Path, env: dict) -> str:
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise RuntimeError(f"{' '.join(command[:4])} failed:\n{done.stdout[-2000:]}\n{done.stderr[-4000:]}")
    return done.stdout


def upgrade(ref: str, work: Path) -> None:
    old = work / "old"
    old.mkdir()
    archive = subprocess.run(["git", "archive", ref], cwd=ROOT, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(old, filter="data")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APPROV_", "ANTHROPIC_"))}
    env.update(APPROV_WORKER_SECONDS="0")
    if ref in SQLITE:
        database = work / "approv.db"
        # These shipped sample accounts, with the username in lower case as password.
        old_env = {**env, "APPROV_DB_PATH": str(database), "PYTHONPATH": str(old), "APPROV_SEED_DEMO": "1"}
        module = "api.main"
        starter = ("GENERAL_KHAN", "general_khan")
        reader = ("ADMIN_JONES", "admin_jones")
    else:
        password = "a long password 1"
        old_env = {**env, "APPROV_DATA": str(work / "data"), "PYTHONPATH": str(old), "APPROV_ADMIN_PASSWORD": password}
        module = "approv.api.main"
        starter = reader = ("admin", password)
    output = run([sys.executable, str(HERE / "seed_old.py"), module, *starter], old, old_env)
    made = next(line[5:] for line in output.splitlines() if line.startswith("MADE "))

    new_env = {**env, "APPROV_DATA": str(work / "data"), "PYTHONPATH": str(ROOT)}
    if ref in SQLITE:
        run([sys.executable, "-m", "approv.cli", "import-sqlite", str(work / "approv.db")], ROOT, new_env)
    if ref in NEEDS_PASSING_ON:
        new_env["UPGRADE_MAY_PASS_ON"] = "1"
    run([sys.executable, str(HERE / "check_new.py"), made, *reader, *starter], ROOT, new_env)


def main() -> int:
    failed = 0
    for ref in sys.argv[1:] or VERSIONS:
        with tempfile.TemporaryDirectory() as folder:
            try:
                upgrade(ref, Path(folder))
                print(f"ok     {ref} ({VERSIONS.get(ref, '?')})", flush=True)
            except (RuntimeError, subprocess.CalledProcessError) as e:
                failed += 1
                print(f"FAILED {ref} ({VERSIONS.get(ref, '?')}): {e}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
