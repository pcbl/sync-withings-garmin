"""Admin sessions for the web UI: signed cookies, CSRF tokens, login throttling."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

SESSION_COOKIE = "wgsync_session"
SESSION_TTL_SECONDS = 12 * 3600


class Sessions:
    """Stateless signed session cookies. The value is ``expiry.nonce.signature``."""

    def __init__(self, key: bytes, ttl: int = SESSION_TTL_SECONDS) -> None:
        self._key = key
        self.ttl = ttl
        self._revoked: dict[str, float] = {}

    def _sign(self, purpose: str, payload: str) -> str:
        return hmac.new(self._key, f"{purpose}:{payload}".encode(), hashlib.sha256).hexdigest()

    def issue(self) -> str:
        payload = f"{int(time.time()) + self.ttl}.{secrets.token_urlsafe(18)}"
        return f"{payload}.{self._sign('session', payload)}"

    def valid(self, cookie: str | None) -> bool:
        if not cookie or cookie.count(".") != 2 or cookie in self._revoked:
            return False
        payload, _, signature = cookie.rpartition(".")
        if not hmac.compare_digest(signature, self._sign("session", payload)):
            return False
        try:
            return int(payload.split(".")[0]) > time.time()
        except ValueError:
            return False

    def revoke(self, cookie: str | None) -> None:
        now = time.time()
        self._revoked = {c: exp for c, exp in self._revoked.items() if exp > now}
        if cookie and self.valid(cookie):
            self._revoked[cookie] = now + self.ttl

    def csrf_token(self, cookie: str) -> str:
        return self._sign("csrf", cookie)

    def csrf_ok(self, cookie: str | None, token: str | None) -> bool:
        return bool(cookie and token) and hmac.compare_digest(token, self.csrf_token(cookie))


class LoginThrottle:
    """Global lockout after repeated wrong passwords (clients sit behind a tunnel,
    so their IP addresses are not trustworthy enough to throttle per client)."""

    FREE_ATTEMPTS = 5
    BASE_LOCK_SECONDS = 60
    MAX_LOCK_SECONDS = 3600

    def __init__(self) -> None:
        self._failures = 0
        self._locked_until = 0.0

    def retry_after(self) -> int:
        return max(0, int(self._locked_until - time.time() + 0.999))

    def failure(self) -> None:
        self._failures += 1
        over = self._failures - self.FREE_ATTEMPTS
        if over >= 0:
            self._locked_until = time.time() + min(self.BASE_LOCK_SECONDS * 2**over, self.MAX_LOCK_SECONDS)

    def success(self) -> None:
        self._failures = 0
        self._locked_until = 0.0


def password_matches(candidate: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )
