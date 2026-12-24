"""A small OpenID Connect provider for tests: discovery, keys, and the sign-in redirect."""

from __future__ import annotations

import base64
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

CLIENT_ID = "approv-test"


def _b64(number: int) -> str:
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    numbers = key.public_key().public_numbers()
    kid = uuid.uuid4().hex
    jwk = {"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig", "n": _b64(numbers.n), "e": _b64(numbers.e)}
    return pem, jwk


class FakeProvider:
    def __init__(self, port: int = 0):
        self.pem, self.jwk = make_key()
        self.user = {"oid": "u-1", "preferred_username": "dana@example.com", "roles": ["APPROVER"]}
        self._codes: dict[str, str] = {}
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, value):
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                if url.path == "/.well-known/openid-configuration":
                    self._json({
                        "issuer": provider.url,
                        "authorization_endpoint": f"{provider.url}/authorize",
                        "token_endpoint": f"{provider.url}/token",
                        "jwks_uri": f"{provider.url}/keys",
                        "response_types_supported": ["code"],
                        "subject_types_supported": ["public"],
                        "id_token_signing_alg_values_supported": ["RS256"],
                    })
                elif url.path == "/keys":
                    self._json({"keys": [provider.jwk]})
                elif url.path == "/authorize":
                    code = uuid.uuid4().hex
                    provider._codes[code] = query.get("nonce", "")
                    target = f"{query['redirect_uri']}?{urlencode({'code': code, 'state': query['state']})}"
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                else:
                    self.send_error(404)

            def do_POST(self):
                form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                nonce = provider._codes.pop(form["code"][0], "")
                self._json({
                    "access_token": uuid.uuid4().hex, "token_type": "Bearer", "expires_in": 3600,
                    "id_token": provider.token(nonce=nonce),
                })

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self.metadata_url = f"{self.url}/.well-known/openid-configuration"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def token(self, pem: str | None = None, kid: str | None = None, **claims) -> str:
        now = int(time.time())
        body = {
            "iss": self.url, "aud": CLIENT_ID, "iat": now, "exp": now + 600,
            "sub": f"sub-{self.user.get('oid')}", **self.user, **claims,
        }
        return jwt.encode(
            {k: v for k, v in body.items() if v is not None}, pem or self.pem,
            algorithm="RS256", headers={"kid": kid or self.jwk["kid"]},
        )

    def close(self):
        self._server.shutdown()
        self._server.server_close()


if __name__ == "__main__":
    import sys

    server = FakeProvider(int(sys.argv[1]))
    print(server.metadata_url, flush=True)
    threading.Event().wait()
