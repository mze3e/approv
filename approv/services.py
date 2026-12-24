"""The calls a workflow makes to the outside: web requests, e-mail and text messages.

Each function raises on failure, so the worker can try again. Error notes leave
out addresses and response text, which can hold secrets and end up in the audit
trail.
"""

from __future__ import annotations

import asyncio
import logging
import os
import smtplib
import ssl
from email.mime.text import MIMEText
from string import Formatter
from urllib.parse import quote

logger = logging.getLogger(__name__)


HTTP_DEADLINE = 60  # seconds for a whole request, however slowly the reply arrives


class ServiceError(RuntimeError):
    pass


class _UrlFormatter(Formatter):
    """Format a value as written, then encode it, so it cannot change the address."""

    def format_field(self, value, format_spec):
        return quote(super().format_field(value, format_spec), safe="")


def fill(template: str, data: dict, formatter: Formatter = Formatter()) -> str:
    """Put case fields into ``{name}`` placeholders; leave the text if one is missing."""
    try:
        return formatter.vformat(str(template), (), data)
    except (KeyError, IndexError, ValueError, AttributeError):
        return str(template)


def run(step: dict, data: dict, key: str) -> tuple[str, dict | None]:
    """Make a service step's call. Returns (note for the audit trail, result)."""
    return {"http": http, "email": email, "sms": sms}[step["type"]](step, data, key)


async def _request(method: str, url: str, **kwargs):
    import httpx

    async with httpx.AsyncClient(timeout=30) as client:
        return await asyncio.wait_for(client.request(method, url, **kwargs), HTTP_DEADLINE)


def _run_bounded(coroutine):
    """Like ``asyncio.run``, but without waiting for a name lookup that is still stuck."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()  # leaves the resolver thread to finish on its own


def http(step: dict, data: dict, key: str) -> tuple[str, dict | None]:
    import httpx

    body = {k: fill(v, data) if isinstance(v, str) else v for k, v in (step.get("body") or {}).items()}
    # The same key is sent on every retry, for services that can spot repeats.
    headers = {**(step.get("headers") or {}), "Idempotency-Key": key}
    try:
        response = _run_bounded(_request(
            str(step.get("method", "GET")).upper(), fill(step["url"], data, _UrlFormatter()),
            json=body or None, headers=headers,
        ))
        response.raise_for_status()
        result = {"response": response.json()} if step.get("save_as") else None
    except httpx.HTTPStatusError as e:
        raise ServiceError(f"Web request failed with status {e.response.status_code}") from e
    except (httpx.HTTPError, ValueError, TimeoutError) as e:
        raise ServiceError(f"Web request failed ({type(e).__name__})") from e
    return f"Web request returned {response.status_code}", result


def send_mail(recipients: list[str], subject: str, body: str, smtp: dict | None = None) -> bool:
    """Send, or only log if no mail server is configured. Returns whether it was sent."""
    smtp = smtp or {}
    own_server = bool(smtp.get("smtp_host"))
    host = smtp.get("smtp_host") or os.environ.get("SMTP_HOST", "")
    if not host:
        logger.info("Email (no SMTP_HOST, not sent): to=%s subject=%s", ", ".join(recipients), subject)
        return False
    port = int(smtp.get("smtp_port") or os.environ.get("SMTP_PORT", "587"))
    # A workflow that names its own server brings its own sign-in: the system's is not sent there.
    user = smtp.get("smtp_user") or ("" if own_server else os.environ.get("SMTP_USER", ""))
    password = smtp.get("smtp_pass") or ("" if own_server else os.environ.get("SMTP_PASS", ""))
    message = MIMEText(body)
    message["Subject"] = " ".join(subject.split())
    message["From"] = os.environ.get("SMTP_FROM") or user or "approv@localhost"
    message["To"] = ", ".join(recipients)
    with smtplib.SMTP(host, port, timeout=30) as server:
        # Without a context, smtplib accepts any certificate.
        context = ssl.create_default_context()
        if os.environ.get("SMTP_TLS_VERIFY") == "0":
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        server.starttls(context=context)
        if user:
            server.login(user, password)
        refused = server.sendmail(message["From"], recipients, message.as_string())
        if refused:
            raise smtplib.SMTPException(f"{len(refused)} recipient(s) refused")  # no addresses
    return True


def _recipient(step: dict, data: dict, default_field: str) -> str:
    if step.get("to"):
        return fill(step["to"], data)
    return str(data.get(step.get("to_field", default_field)) or "")


def email(step: dict, data: dict, key: str) -> tuple[str, None]:
    recipient = _recipient(step, data, "email")
    if not recipient:
        return "Email skipped: no recipient", None
    try:
        sent = send_mail(
            [recipient], fill(step.get("subject", "Workflow Notification"), data),
            fill(step.get("body", "You have a workflow update."), data), step.get("smtp"),
        )
    except (OSError, smtplib.SMTPException) as e:
        raise ServiceError(f"Email failed ({type(e).__name__})") from e
    return (f"Email sent to {recipient}" if sent else "Email not sent: no mail server configured"), None


def sms(step: dict, data: dict, key: str) -> tuple[str, None]:
    recipient = _recipient(step, data, "phone")
    sid, token = os.environ.get("TWILIO_ACCOUNT_SID"), os.environ.get("TWILIO_AUTH_TOKEN")
    sender = os.environ.get("TWILIO_FROM_NUMBER")
    if not (recipient and sid and token and sender):
        return "SMS not sent: no recipient or Twilio settings", None
    try:
        from twilio.rest import Client

        Client(sid, token).messages.create(
            body=fill(step.get("message", "Workflow notification"), data), from_=sender, to=recipient
        )
    except Exception as e:  # the Twilio library raises its own types
        raise ServiceError(f"SMS failed ({type(e).__name__})") from e
    return f"SMS sent to {recipient}", None
