"""Small signed-cookie session middleware using only Python's standard library.

Cookies are HttpOnly, SameSite=Lax and expire after one hour. The Secure flag
is enabled automatically on HTTPS requests; local HTTP development remains usable.
Only non-sensitive identifiers and CSRF tokens belong in the session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from http.cookies import SimpleCookie


class SignedSessionMiddleware:
    def __init__(self, app, secret_key: str, cookie_name: str, max_age: int = 3600):
        self.app = app
        self.secret_key = secret_key.encode("utf-8")
        self.cookie_name = cookie_name
        self.max_age = max_age

    def _decode(self, token: str | None) -> dict:
        if not token or "." not in token:
            return {}
        payload_part, signature_part = token.rsplit(".", 1)
        expected = hmac.new(self.secret_key, payload_part.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature_part, expected):
            return {}
        try:
            padded = payload_part + "=" * (-len(payload_part) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
            if not isinstance(payload, dict) or int(payload.get("_expires", 0)) <= int(time.time()):
                return {}
            payload.pop("_expires", None)
            return payload
        except (ValueError, TypeError, json.JSONDecodeError):
            return {}

    def _encode(self, session: dict) -> str:
        payload = {**session, "_expires": int(time.time()) + self.max_age}
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).rstrip(b"=").decode("ascii")
        signature = hmac.new(self.secret_key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{encoded}.{signature}"

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        jar = SimpleCookie()
        try:
            jar.load(headers.get(b"cookie", b"").decode("latin-1"))
        except Exception:
            jar = SimpleCookie()
        morsel = jar.get(self.cookie_name)
        session = self._decode(morsel.value if morsel else None)
        scope.setdefault("state", {})["session"] = session

        async def send_with_session(message):
            if message["type"] == "http.response.start":
                response_headers = list(message.get("headers", []))
                if session:
                    value = self._encode(session)
                    cookie = (
                        f"{self.cookie_name}={value}; Path=/; Max-Age={self.max_age}; "
                        "HttpOnly; SameSite=Lax"
                    )
                    if scope.get("scheme") == "https":
                        cookie += "; Secure"
                else:
                    cookie = f"{self.cookie_name}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                    if scope.get("scheme") == "https":
                        cookie += "; Secure"
                response_headers.append((b"set-cookie", cookie.encode("latin-1")))
                message["headers"] = response_headers
            await send(message)

        await self.app(scope, receive, send_with_session)
