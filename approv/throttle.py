"""Slow down password guessing: a few wrong tries, then a wait.

Counted by account name, exactly as sign-in matches it, and in memory: the web page calls the API from one address,
so an address says nothing about who is guessing.
"""

from __future__ import annotations

import threading
import time

TRIES = 10
WINDOW = 600  # seconds
MOST_NAMES = 10_000

_lock = threading.Lock()
_failures: dict[str, list[float]] = {}


def wait(name: str) -> int:
    """Seconds until ``name`` may try again; 0 if it may now."""
    with _lock:
        recent = [t for t in _failures.get(name, ()) if t > time.monotonic() - WINDOW]
        return int(recent[0] + WINDOW - time.monotonic()) + 1 if len(recent) >= TRIES else 0


def failed(name: str) -> None:
    now = time.monotonic()
    with _lock:
        recent = [t for t in _failures.pop(name, ()) if t > now - WINDOW]
        _failures[name] = [*recent, now][-TRIES:]
        while len(_failures) > MOST_NAMES:  # made-up names must not fill memory
            del _failures[next(iter(_failures))]


def passed(name: str) -> None:
    with _lock:
        _failures.pop(name, None)
