from __future__ import annotations

from pathlib import Path

import bcrypt
import pytest
from fastapi.testclient import TestClient

from api.main import app
from approv.db import db_manager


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


def _start_app(tmp_path, monkeypatch, demo: bool):
    path = str(tmp_path / "approv.db")
    monkeypatch.setenv("APPROV_DB_PATH", path)
    monkeypatch.setenv("APPROV_CONFIG_DIR", str(Path(__file__).resolve().parents[1] / "config"))
    monkeypatch.setattr(db_manager, "db_path", path)
    monkeypatch.delenv("APPROV_SECRET_KEY", raising=False)
    monkeypatch.delenv("APPROV_ADMIN_PASSWORD", raising=False)
    if demo:
        monkeypatch.setenv("APPROV_SEED_DEMO", "1")
    else:
        monkeypatch.delenv("APPROV_SEED_DEMO", raising=False)
    return TestClient(app)


@pytest.fixture
def api(tmp_path, monkeypatch):
    with _start_app(tmp_path, monkeypatch, demo=True) as client:
        yield Api(client)


@pytest.fixture
def fresh_app(tmp_path, monkeypatch):
    def start():
        return _start_app(tmp_path, monkeypatch, demo=False)

    return start
