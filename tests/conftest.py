from __future__ import annotations

from pathlib import Path

import bcrypt
import pytest
from fastapi.testclient import TestClient

from approv import throttle
from approv.api.main import app
from approv.db import db_manager


@pytest.fixture(autouse=True)
def no_earlier_wrong_passwords():
    throttle._failures.clear()


@pytest.fixture(autouse=True)
def cheap_password_hashing(monkeypatch):
    real = bcrypt.gensalt
    monkeypatch.setattr(bcrypt, "gensalt", lambda *args, **kwargs: real(rounds=4))


class Api:
    def __init__(self, client: TestClient):
        self.client = client

    def login(self, username: str, password: str | None = None) -> dict:
        response = self.client.post(
            "/auth/login", json={"username": username, "password": password or username.lower()}
        )
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    def start(self, headers: dict) -> int:
        response = self.client.post("/workflows/", headers=headers, json={"wf_def_id": 1})
        assert response.status_code == 200, response.text
        return response.json()["instance_id"]

    def act(self, headers: dict, instance_id: int, action: str, **values):
        return self.client.post(
            f"/workflows/{instance_id}/action",
            headers=headers,
            json={"action": action, "field_values": values},
        )


SAMPLE_CONFIG = Path(__file__).resolve().parent / "sample_config"


def _start_app(tmp_path, monkeypatch, demo: bool, config: Path | None = SAMPLE_CONFIG):
    monkeypatch.setenv("APPROV_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("APPROV_WORKER_SECONDS", "0")
    for name in ("APPROV_SECRET_KEY", "APPROV_ADMIN_PASSWORD", "APPROV_REMOTE",
                 "APPROV_S3_ENDPOINT", "APPROV_BACKUP", "APPROV_SEED_DEMO", "APPROV_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    if config:
        monkeypatch.setenv("APPROV_CONFIG_DIR", str(config))
    if demo:
        monkeypatch.setenv("APPROV_SEED_DEMO", "1")
    return TestClient(app)


@pytest.fixture
def api(tmp_path, monkeypatch):
    with _start_app(tmp_path, monkeypatch, demo=True) as client:
        yield Api(client)


@pytest.fixture
def fresh_app(tmp_path, monkeypatch):
    """A first start: no users. ``config=None`` uses the files ApproV ships with."""
    def start(config: Path | None = SAMPLE_CONFIG):
        return _start_app(tmp_path, monkeypatch, demo=False, config=config)

    return start
