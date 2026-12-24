"""Verify identity tokens from an OpenID Connect provider such as Microsoft Entra ID."""

from __future__ import annotations

import os
import threading
import time
from urllib.parse import urlsplit

import httpx
from jose import JWTError, jwt

ENTRA = "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
CACHE_SECONDS = 3600
RETRY_SECONDS = 60

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict]] = {}


class TokenError(ValueError):
    """The token cannot be accepted."""


def client_id() -> str | None:
    return os.environ.get("APPROV_OIDC_CLIENT_ID") or None


def metadata_url() -> str | None:
    url = os.environ.get("APPROV_OIDC_METADATA_URL")
    if url:
        return url
    tenant = os.environ.get("APPROV_ENTRA_TENANT_ID")
    # "common" would let any Microsoft tenant in.
    if tenant and tenant.lower() not in ("common", "organizations", "consumers"):
        return ENTRA.format(tenant=tenant)
    return None


def enabled() -> bool:
    return bool(client_id() and metadata_url())


def roles_claim() -> str:
    return os.environ.get("APPROV_OIDC_ROLES_CLAIM") or "roles"


def _fetch(url: str, max_age: float = CACHE_SECONDS) -> dict:
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1"):
        raise TokenError("The identity provider must use https")
    with _lock:
        cached = _cache.get(url)
        if cached and time.monotonic() - cached[0] < max_age:
            return cached[1]
    try:
        response = httpx.get(url, timeout=10)
        response.raise_for_status()
        value = response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise TokenError(f"Cannot reach the identity provider: {e}") from e
    with _lock:
        _cache[url] = (time.monotonic(), value)
    return value


def _signing_key(jwks_uri: str, kid: str | None) -> dict:
    # A second, fresher look covers keys rotated since the last fetch.
    for max_age in (CACHE_SECONDS, RETRY_SECONDS):
        for key in _fetch(jwks_uri, max_age).get("keys", []):
            if key.get("kid") == kid:
                return key
    raise TokenError("The token was signed with an unknown key")


def verify_id_token(token: str) -> dict:
    """Return the claims of a valid token issued to this application."""
    if not enabled():
        raise TokenError("Single sign-on is not configured")
    provider = _fetch(metadata_url())
    try:
        key = _signing_key(provider["jwks_uri"], jwt.get_unverified_header(token).get("kid"))
        return jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=client_id(),
            issuer=provider["issuer"],
            options={
                "require_aud": True, "require_iss": True, "require_exp": True, "require_sub": True,
                "verify_at_hash": False,
            },
        )
    except (JWTError, KeyError) as e:
        raise TokenError(f"Invalid identity token: {e}") from e
