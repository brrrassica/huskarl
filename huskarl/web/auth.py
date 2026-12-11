"""Token and session auth for the embedded web UI.

One operator token (a root-readable file) unlocks the UI. Logins create an
in-memory session cookie plus a CSRF token; nothing is persisted except the
token file itself. Tokens are compared in constant time and never logged.
"""

from __future__ import annotations

import hmac
import os
import secrets
import threading
import time

SESSION_COOKIE = "huskarl_session"
SESSION_TTL = 12 * 60 * 60


class WebAuthError(Exception):
    """Token file could not be read or created."""


def load_or_create_token(path: str) -> str:
    """Return the web token, generating a 0600 file on first use."""
    try:
        with open(path, encoding="utf-8") as fh:
            tok = fh.read().strip()
    except FileNotFoundError:
        tok = ""
    except OSError as exc:
        raise WebAuthError(f"cannot read web token {path}: {exc}") from exc
    if tok:
        return tok

    tok = secrets.token_urlsafe(32)
    parent = os.path.dirname(path)
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tok + "\n")
        os.chmod(path, 0o600)
    except OSError as exc:
        raise WebAuthError(f"cannot write web token {path}: {exc}") from exc
    return tok


def token_ok(expected: str, provided: object) -> bool:
    """Constant-time token comparison that tolerates missing/non-str input."""
    if not isinstance(provided, str) or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


class SessionStore:
    """In-memory session id -> (csrf token, expiry)."""

    def __init__(self, ttl: float = SESSION_TTL, clock=time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}

    def _purge(self, now: float) -> None:
        for sid in [s for s, (_, exp) in self._sessions.items() if exp <= now]:
            del self._sessions[sid]

    def create(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._purge(now)
            self._sessions[sid] = (csrf, now + self._ttl)
        return sid, csrf

    def csrf_for(self, sid: str | None) -> str | None:
        if not sid:
            return None
        with self._lock:
            self._purge(self._clock())
            hit = self._sessions.get(sid)
            return hit[0] if hit else None

    def csrf_ok(self, sid: str | None, csrf: object) -> bool:
        expected = self.csrf_for(sid)
        return (bool(expected) and isinstance(csrf, str)
                and hmac.compare_digest(expected, csrf))

    def drop(self, sid: str | None) -> None:
        if not sid:
            return
        with self._lock:
            self._sessions.pop(sid, None)


class LoginLimiter:
    """Sliding-window failure limiter keyed by client address."""

    def __init__(self, max_failures: int = 5, window: float = 60.0,
                 clock=time.monotonic) -> None:
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, ()) if now - t < self._window]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, self._clock())) >= self._max

    def fail(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            recent = self._recent(key, now)
            recent.append(now)
            self._failures[key] = recent

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
