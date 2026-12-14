"""Token and session auth for the embedded web UI.

One operator token (a root-readable file) unlocks the UI. Logins create an
in-memory session cookie plus a CSRF token; nothing is persisted except the
token file itself. Tokens are compared in constant time and never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass

SESSION_COOKIE = "huskarl_session"
SESSION_TTL = 12 * 60 * 60
API_SCOPES = ("read", "control", "admin")
API_KEY_PREFIX = "hk"
API_RATE_WINDOW = 60.0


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


def _client_id(sid: str) -> str:
    """Stable public handle for a session without exposing the cookie."""
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()[:16]


class SessionStore:
    """In-memory session id -> metadata (csrf token, expiry, client details)."""

    def __init__(self, ttl: float = SESSION_TTL, clock=time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}

    def _purge(self, now: float) -> None:
        for sid in [s for s, info in self._sessions.items()
                    if info["expires"] <= now]:
            del self._sessions[sid]

    def create(self, client_ip: str = "",
               user_agent: str = "") -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._purge(now)
            self._sessions[sid] = {
                "csrf": csrf,
                "expires": now + self._ttl,
                "created_at": time.time(),
                "last_seen_at": time.time(),
                "client_ip": client_ip,
                "user_agent": user_agent[:300],
            }
        return sid, csrf

    def csrf_for(self, sid: str | None) -> str | None:
        if not sid:
            return None
        with self._lock:
            now = self._clock()
            self._purge(now)
            hit = self._sessions.get(sid)
            if hit is None:
                return None
            hit["last_seen_at"] = time.time()
            return hit["csrf"]

    def csrf_ok(self, sid: str | None, csrf: object) -> bool:
        expected = self.csrf_for(sid)
        return (bool(expected) and isinstance(csrf, str)
                and hmac.compare_digest(expected, csrf))

    def client_id(self, sid: str | None) -> str | None:
        return _client_id(sid) if sid else None

    def list(self) -> list[dict]:
        """Active sessions as public metadata, most recently used first."""
        with self._lock:
            now = self._clock()
            self._purge(now)
            entries = [{
                "id": _client_id(sid),
                "created_at": info.get("created_at"),
                "last_seen_at": info.get("last_seen_at"),
                "expires_in": max(0, int(info["expires"] - now)),
                "client_ip": info.get("client_ip", ""),
                "user_agent": info.get("user_agent", ""),
            } for sid, info in self._sessions.items()]
        return sorted(entries, key=lambda e: e.get("last_seen_at") or 0,
                      reverse=True)

    def revoke(self, client_id: str) -> bool:
        with self._lock:
            for sid in list(self._sessions):
                if _client_id(sid) == client_id:
                    del self._sessions[sid]
                    return True
        return False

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


def _hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApiKey:
    """A verified API key identity (never carries the secret or its hash)."""

    id: str
    name: str
    scopes: tuple[str, ...]
    rate_limit: int = 120
    expires_at: float | None = None
    revoked_at: float | None = None

    def active(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > now

    def allows(self, scope: str) -> bool:
        if "admin" in self.scopes:
            return True
        if scope == "read":
            return bool(self.scopes)
        if scope == "control":
            return "control" in self.scopes
        return scope in self.scopes


class ApiKeyStore:
    """File-backed API keys, stored as hashes only.

    Keys look like ``hk_<id>_<secret>``. The id is a public lookup handle; the
    secret is only ever held by the caller. The JSON file is 0600 and is
    re-read when it changes on disk, so ``huskarl api-key`` takes effect
    without restarting the daemon.
    """

    def __init__(self, path: str, clock=time.time) -> None:
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, dict] = {}
        self._stamp: tuple[int, int] | None = None
        self._last_persist = 0.0
        with self._lock:
            self._load_locked()

    def _stat(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _load_locked(self) -> None:
        stamp = self._stat()
        if stamp == self._stamp:
            return
        self._stamp = stamp
        if stamp is None:
            self._keys = {}
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            # A broken key file must not authenticate anything.
            self._keys = {}
            return
        entries = raw.get("keys", []) if isinstance(raw, dict) else []
        keys: dict[str, dict] = {}
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                key_id = entry.get("id")
                digest = entry.get("hash")
                if not isinstance(key_id, str) or not isinstance(digest, str):
                    continue
                scopes = entry.get("scopes")
                if (not isinstance(scopes, list)
                        or not all(isinstance(s, str) and s in API_SCOPES
                                   for s in scopes)):
                    continue
                expires = entry.get("expires_at")
                if expires is not None and (
                        isinstance(expires, bool)
                        or not isinstance(expires, (int, float))):
                    continue  # fail closed on a malformed timestamp
                rate = entry.get("rate_limit")
                if rate is not None and (
                        isinstance(rate, bool) or not isinstance(rate, int)
                        or rate < 1):
                    continue
                keys[key_id] = entry
        self._keys = keys

    def _save_locked(self) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.path}.tmp"
        payload = {"version": 1, "keys": list(self._keys.values())}
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._stamp = self._stat()
        self._last_persist = self._clock()

    def _public(self, entry: dict) -> dict:
        return {k: entry.get(k) for k in (
            "id", "name", "scopes", "created_at", "expires_at", "revoked_at",
            "last_used_at", "rate_limit") if k in entry}

    def list(self) -> list[dict]:
        with self._lock:
            self._load_locked()
            return [self._public(e) for e in
                    sorted(self._keys.values(), key=lambda e: e.get("name", ""))]

    def create(self, name: str, scopes, expires_at: float | None = None,
               rate_limit: int = 120) -> tuple[dict, str]:
        clean = tuple(dict.fromkeys(str(s).strip() for s in scopes))
        if not name.strip():
            raise ValueError("key name is required")
        if not clean or any(s not in API_SCOPES for s in clean):
            raise ValueError("scopes must be a non-empty subset of " +
                             ", ".join(API_SCOPES))
        if rate_limit < 1:
            raise ValueError("rate_limit must be >= 1")
        key_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        full = f"{API_KEY_PREFIX}_{key_id}_{secret}"
        entry = {
            "id": key_id,
            "name": name.strip(),
            "hash": _hash_key(full),
            "scopes": list(clean),
            "created_at": self._clock(),
            "expires_at": expires_at,
            "revoked_at": None,
            "last_used_at": None,
            "rate_limit": int(rate_limit),
        }
        with self._lock:
            self._load_locked()
            self._keys[key_id] = entry
            self._save_locked()
            return self._public(entry), full

    def verify(self, provided: str) -> ApiKey | None:
        if not provided.startswith(API_KEY_PREFIX + "_"):
            return None
        parts = provided.split("_", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            return None
        key_id, digest = parts[1], _hash_key(provided)
        with self._lock:
            self._load_locked()
            entry = self._keys.get(key_id)
            if not entry or not hmac.compare_digest(entry.get("hash", ""), digest):
                return None
            key = ApiKey(
                id=key_id,
                name=str(entry.get("name", "")),
                scopes=tuple(entry.get("scopes") or ()),
                rate_limit=int(entry.get("rate_limit") or 120),
                expires_at=entry.get("expires_at"),
                revoked_at=entry.get("revoked_at"),
            )
            if not key.active(self._clock()):
                return None
            entry["last_used_at"] = self._clock()
            if self._clock() - self._last_persist >= 60:
                self._save_locked()
            return key

    def revoke(self, key_id: str) -> bool:
        with self._lock:
            self._load_locked()
            entry = self._keys.get(key_id)
            if entry is None:
                return False
            entry["revoked_at"] = self._clock()
            self._save_locked()
            return True

    def rotate(self, key_id: str) -> tuple[dict, str] | None:
        with self._lock:
            self._load_locked()
            entry = self._keys.get(key_id)
            if entry is None or entry.get("revoked_at") is not None:
                return None
            expires = entry.get("expires_at")
            if expires is not None and expires <= self._clock():
                return None
            secret = secrets.token_urlsafe(32)
            full = f"{API_KEY_PREFIX}_{key_id}_{secret}"
            entry["hash"] = _hash_key(full)
            entry["last_used_at"] = None
            self._save_locked()
            return self._public(entry), full


class ConfirmationStore:
    """Short-lived, one-time tokens authorizing a destructive action.

    A token is bound to the action, its target and the key that previewed it,
    so it cannot be reused for a different unit or by another caller.
    """

    def __init__(self, ttl: float = 120.0, keep: int = 500,
                 clock=time.monotonic) -> None:
        self._ttl = ttl
        self._keep = keep
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[str, str, str, float]] = {}

    def _prune(self, now: float) -> None:
        for token in [t for t, (_, _, _, exp) in self._entries.items()
                      if exp <= now]:
            del self._entries[token]
        while len(self._entries) > self._keep:
            del self._entries[next(iter(self._entries))]

    def issue(self, action: str, target: str, actor: str) -> tuple[str, float]:
        """Return (token, seconds-until-expiry)."""
        token = secrets.token_urlsafe(24)
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._entries[token] = (action, target, actor, now + self._ttl)
        return token, self._ttl

    def consume(self, token: str, action: str, target: str,
                actor: str) -> bool:
        if not token:
            return False
        now = self._clock()
        with self._lock:
            self._prune(now)
            entry = self._entries.get(token)
            if entry is None:
                return False
            got_action, got_target, got_actor, _ = entry
            if (got_action, got_target, got_actor) != (action, target, actor):
                return False
            del self._entries[token]
            return True


class ConcurrencyLimiter:
    """Non-blocking cap on in-flight mutating requests."""

    def __init__(self, limit: int = 4) -> None:
        self._limit = max(1, int(limit))
        self._lock = threading.Lock()
        self._active = 0

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def acquire(self) -> bool:
        with self._lock:
            if self._active >= self._limit:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


class RequestLimiter:
    """Sliding-window request limiter keyed by API key id."""

    def __init__(self, window: float = API_RATE_WINDOW,
                 clock=time.monotonic) -> None:
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str, limit: int) -> tuple[bool, float]:
        now = self._clock()
        with self._lock:
            hits = [t for t in self._hits.get(key, ()) if now - t < self._window]
            if len(hits) >= limit:
                retry = max(0.0, self._window - (now - hits[0]))
                self._hits[key] = hits
                return False, retry
            hits.append(now)
            self._hits[key] = hits
            return True, 0.0
