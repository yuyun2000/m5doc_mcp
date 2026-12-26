from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from .config import Settings

COOKIE_NAME = "mcp_analytics_session"


class AuthService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def password_matches(self, candidate: str) -> bool:
        return self.settings.auth_disabled or hmac.compare_digest(
            candidate.encode("utf-8"), self.settings.dashboard_password.encode("utf-8")
        )

    def create_session(self) -> str:
        payload = {
            "exp": int(time.time()) + self.settings.session_ttl_hours * 3600,
            "scope": "dashboard",
        }
        encoded = self._encode(json.dumps(payload, separators=(",", ":")).encode())
        signature = hmac.new(
            self.settings.session_secret.encode(), encoded.encode(), hashlib.sha256
        ).digest()
        return f"{encoded}.{self._encode(signature)}"

    def validate_session(self, token: str) -> bool:
        if self.settings.auth_disabled:
            return True
        try:
            encoded, supplied_signature = token.split(".", 1)
            expected = hmac.new(
                self.settings.session_secret.encode(), encoded.encode(), hashlib.sha256
            ).digest()
            if not hmac.compare_digest(self._encode(expected), supplied_signature):
                return False
            payload = json.loads(self._decode(encoded))
            return payload.get("scope") == "dashboard" and int(payload.get("exp", 0)) > time.time()
        except (ValueError, TypeError, json.JSONDecodeError):
            return False

    def validate_bearer(self, authorization: str, *, mcp: bool = False) -> bool:
        if self.settings.auth_disabled or (mcp and self.settings.mcp_auth_disabled):
            return True
        prefix = "Bearer "
        if not authorization.startswith(prefix):
            return False
        supplied = authorization[len(prefix) :]
        expected = self.settings.mcp_api_token
        return bool(expected) and hmac.compare_digest(supplied.encode(), expected.encode())

    @staticmethod
    def _encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    @staticmethod
    def _decode(value: str) -> bytes:
        padding = "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(value + padding)
