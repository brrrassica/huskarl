"""Append-only audit log for web UI actions.

One JSON object per line, 0600, fsynced so a crash cannot drop the record of
a destructive action. Secret-bearing fields are redacted before writing; the
callers never pass raw tokens, but redaction is defence in depth.
"""

from __future__ import annotations

import json
import os
import time
from collections import deque

from .. import log

_SECRET_HINTS = ("token", "password", "secret", "authorization", "cookie", "csrf")


def _redact(value, depth: int = 0):
    if depth > 6:
        return "<deep>"
    if isinstance(value, dict):
        out = {}
        for key, val in value.items():
            if any(hint in str(key).lower() for hint in _SECRET_HINTS):
                out[key] = "<redacted>"
            else:
                out[key] = _redact(val, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(item, depth + 1) for item in value]
    return value


def record(path: str, action: str, *, target: str = "", result: str = "ok",
           client_ip: str = "", gh_account: str = "", params=None,
           key_id: str = "", key_name: str = "", request_id: str = "",
           method: str = "", route: str = "", status: int | None = None,
           latency_ms: float | None = None) -> bool:
    """Append one audit entry. Returns False when the file cannot be written."""
    entry = {
        "ts": time.time(),
        "action": action,
        "target": target,
        "result": result,
        "client_ip": client_ip,
        "gh_account": gh_account,
    }
    for name, value in (("key_id", key_id), ("key_name", key_name),
                        ("request_id", request_id), ("method", method),
                        ("route", route), ("status", status),
                        ("latency_ms", latency_ms)):
        if value not in ("", None):
            entry[name] = value
    if params is not None:
        entry["params"] = _redact(params)
    line = json.dumps(entry, sort_keys=True) + "\n"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        log.warn(f"cannot write audit log {path}: {exc}")
        return False
    return True


def tail(path: str, limit: int = 100) -> list[dict]:
    """Last `limit` well-formed entries, oldest first."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = deque(fh, maxlen=max(1, limit))
    except (OSError, UnicodeDecodeError):
        return []
    entries: list[dict] = []
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries
