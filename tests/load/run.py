"""Load test: many people use one ApproV at once.

    python tests/load/run.py                  # 300 people over 10 minutes
    python tests/load/run.py --over 0         # all at the same moment

Starts its own server on an empty data folder. Each person signs in, looks at
their tasks, sends a purchase request and reads it back; approvers then decide
every request. Prints how long each kind of request took, and fails on any error.
"""

from __future__ import annotations

import argparse
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests

PASSWORD = "a long password 1"
times: dict[str, list[float]] = defaultdict(list)
errors: list[str] = []
lock = threading.Lock()


class Person:
    def __init__(self, base: str, username: str, password: str = PASSWORD):
        self.base, self.username, self.http = base, username, requests.Session()
        token = self.call("sign in", "post", "/auth/login", json={"username": username, "password": password})
        self.http.headers["Authorization"] = f"Bearer {token['access_token']}"

    def call(self, what: str, method: str, path: str, **kwargs):
        started = time.perf_counter()
        response = self.http.request(method, self.base + path, timeout=300, **kwargs)
        with lock:
            times[what].append(time.perf_counter() - started)
        if response.status_code != 200:
            raise RuntimeError(f"{what}: {response.status_code} {response.text[:200]}")
        return response.json()


def request_something(base: str, number: int, delay: float, wf_def_id: int) -> int | None:
    time.sleep(delay)
    try:
        person = Person(base, f"person{number}")
        person.call("list tasks", "get", "/tasks/pending")
        case = person.call("start a case", "post", "/workflows/", json={"wf_def_id": wf_def_id})["instance_id"]
        person.call("open a form", "get", f"/forms/{case}")
        values = {"item": f"Item {number}", "amount": 10 + number % 90}
        person.call("send it", "post", f"/workflows/{case}/action",
                    json={"action": "submit", "field_values": values})
        person.call("read a case", "get", f"/workflows/{case}")
        return case
    except Exception as e:
        with lock:
            errors.append(f"person{number}: {e}")
        return None


def decide(base: str, number: int, cases: list[int]) -> None:
    try:
        approver = Person(base, f"approver{number}")
        for case in cases:
            approver.call("list tasks", "get", "/tasks/pending")
            approver.call("open a form", "get", f"/forms/{case}")
            approver.call("decide", "post", f"/workflows/{case}/action",
                          json={"action": "approve", "field_values": {}})
    except Exception as e:
        with lock:
            errors.append(f"approver{number}: {e}")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--people", type=int, default=300)
    parser.add_argument("--approvers", type=int, default=10)
    parser.add_argument("--over", type=float, default=600, help="seconds over which people arrive")
    args = parser.parse_args()

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as data:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("APPROV_", "ANTHROPIC_"))}
        env.update(APPROV_DATA=data, APPROV_SEED_DEMO="1")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "approv.api.main:app", "--port", str(port), "--log-level", "warning"],
            env=env,
        )
        try:
            for _ in range(600):
                try:
                    requests.get(f"{base}/health", timeout=2).raise_for_status()
                    break
                except requests.RequestException:
                    time.sleep(0.5)
            return load(base, args)
        finally:
            server.terminate()
            server.wait(timeout=120)


def load(base: str, args) -> int:
    admin = Person(base, "admin", "admin")
    roles = {r["role_name"]: r["role_id"] for r in admin.call("admin", "get", "/admin/roles")}
    started = time.perf_counter()
    for number in range(args.people):
        admin.call("admin", "post", "/admin/users", json={"username": f"person{number}", "password": PASSWORD})
    for number in range(args.approvers):
        admin.call("admin", "post", "/admin/users", json={
            "username": f"approver{number}", "password": PASSWORD, "role_ids": [roles["APPROVER"]]})
    print(f"Created {args.people + args.approvers} accounts in {time.perf_counter() - started:.0f}s")
    wf_def_id = next(w["wf_def_id"] for w in admin.call("admin", "get", "/admin/workflow-definitions")
                     if w["name"] == "Purchase request")
    times.clear()

    started = time.perf_counter()
    with ThreadPoolExecutor(args.people) as pool:
        random.seed(1)
        cases = list(pool.map(
            lambda n: request_something(base, n, random.uniform(0, args.over), wf_def_id), range(args.people)
        ))
    cases = [c for c in cases if c]
    print(f"{len(cases)} requests sent in {time.perf_counter() - started:.0f}s")
    started = time.perf_counter()
    with ThreadPoolExecutor(args.approvers) as pool:
        list(pool.map(lambda n: decide(base, n, cases[n::args.approvers]), range(args.approvers)))
    print(f"{len(cases)} decided in {time.perf_counter() - started:.0f}s")

    print(f"\n{'request':<14}{'count':>7}{'median':>9}{'95%':>9}{'slowest':>9}  seconds")
    for what, taken in sorted(times.items()):
        taken.sort()
        print(f"{what:<14}{len(taken):>7}{taken[len(taken) // 2]:>9.2f}"
              f"{taken[int(len(taken) * 0.95)]:>9.2f}{taken[-1]:>9.2f}")
    for error in errors[:10]:
        print("ERROR", error)
    print(f"{len(errors)} errors")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
