"""The sign-in and mail protections added in the security review."""

from __future__ import annotations

import smtplib
import ssl

from approv import services, throttle


def _sign_in(api, username, password):
    return api.client.post("/auth/login", json={"username": username, "password": password})


def test_wrong_passwords_lead_to_a_wait_even_for_the_right_one(api, monkeypatch):
    for _ in range(throttle.TRIES):
        assert _sign_in(api, "admin_jones", "wrong").status_code == 401
    assert _sign_in(api, "admin_jones", "admin_jones").status_code == 429
    # A name in other letter case is counted by itself, and leaves this wait alone.
    assert _sign_in(api, "Admin_Jones", "wrong").status_code == 401
    assert _sign_in(api, "admin_jones", "wrong").status_code == 429
    for _ in range(throttle.TRIES):
        assert _sign_in(api, "ADMIN_JONES", "wrong").status_code == 401
    refused = _sign_in(api, "ADMIN_JONES", "admin_jones")
    assert refused.status_code == 429 and int(refused.headers["Retry-After"]) > 0
    assert _sign_in(api, "GENERAL_KHAN", "general_khan").status_code == 200

    later = throttle.time.monotonic() + throttle.WINDOW + 1
    monkeypatch.setattr(throttle.time, "monotonic", lambda: later)
    assert _sign_in(api, "ADMIN_JONES", "admin_jones").status_code == 200


def test_an_account_is_not_described_to_someone_without_its_password(api):
    admin = api.login("ADMIN_JONES")
    made = api.client.post("/admin/users", headers=admin, json={"username": "kim", "password": "first password"})
    api.client.put(f"/admin/users/{made.json()['user_id']}", headers=admin, json={"is_active": False})
    unknown = _sign_in(api, "nobody", "wrong").json()
    assert _sign_in(api, "kim", "wrong").json() == unknown
    assert _sign_in(api, "kim", "first password").json()["detail"] == "Account is disabled"


def test_a_new_password_ends_the_sessions_signed_in_before(api):
    admin = api.login("ADMIN_JONES")
    made = api.client.post("/admin/users", headers=admin, json={"username": "kim", "password": "first password"})
    before = api.login("kim", "first password")
    assert api.client.get("/auth/me", headers=before).status_code == 200
    api.client.put(f"/admin/users/{made.json()['user_id']}", headers=admin, json={"password": "second password"})
    assert api.client.get("/auth/me", headers=before).status_code == 401
    assert api.client.get("/auth/me", headers=api.login("kim", "second password")).status_code == 200


def test_mail_checks_the_certificate_and_keeps_the_system_sign_in_to_its_server(monkeypatch):
    seen = []

    class Server:
        def __init__(self, host, port, timeout):
            seen.append(host)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def starttls(self, context):
            seen.append(context.verify_mode)

        def login(self, user, password):
            seen.append((user, password))

        def sendmail(self, sender, recipients, message):
            return {}

    monkeypatch.setattr(smtplib, "SMTP", Server)
    monkeypatch.setenv("SMTP_HOST", "mail.invalid")
    monkeypatch.setenv("SMTP_USER", "system")
    monkeypatch.setenv("SMTP_PASS", "secret")
    services.send_mail(["a@example.com"], "s", "b")
    services.send_mail(["a@example.com"], "s", "b", {"smtp_host": "other.invalid"})
    services.send_mail(["a@example.com"], "s", "b", {"smtp_host": "other.invalid", "smtp_user": "theirs"})
    assert seen == [
        "mail.invalid", ssl.CERT_REQUIRED, ("system", "secret"),
        "other.invalid", ssl.CERT_REQUIRED,
        "other.invalid", ssl.CERT_REQUIRED, ("theirs", ""),
    ]
