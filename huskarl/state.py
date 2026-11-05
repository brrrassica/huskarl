"""Small persisted state: quiet timestamps and started-by-us bookkeeping."""

from __future__ import annotations

import json
import os
import time

from . import log


class State:
    """Crash-safe JSON state at a root-owned path.

    Keys are scope names; values are dicts of timestamps (wall clock, so they
    survive restarts).
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.data: dict[str, dict] = {}

    def load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                self.data = {k: v for k, v in raw.items() if isinstance(v, dict)}
        except FileNotFoundError:
            self.data = {}
        except (OSError, json.JSONDecodeError) as exc:
            log.warn(f"state unreadable ({exc}); starting fresh")
            self.data = {}

    def save(self) -> None:
        tmp = f"{self.path}.tmp"
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warn(f"cannot persist state: {exc}")

    # -- per-scope helpers -------------------------------------------------
    def quiet_since(self, scope: str) -> float | None:
        return self.data.get(scope, {}).get("quiet_since_mono")

    def note_quiet(self, scope: str, mono_now: float) -> None:
        entry = self.data.setdefault(scope, {})
        entry.setdefault("quiet_since_mono", mono_now)
        entry["last_quiet_seen_epoch"] = time.time()

    def note_active(self, scope: str) -> None:
        entry = self.data.setdefault(scope, {})
        entry.pop("quiet_since_mono", None)
        entry["last_active_epoch"] = time.time()

    def mark_started(self, unit: str) -> None:
        self.data.setdefault("_units", {})[unit] = {"started_epoch": time.time()}

    def forget_started(self, unit: str) -> None:
        self.data.get("_units", {}).pop(unit, None)

    def recently_started(self, within_seconds: float) -> set[str]:
        """Units started less than `within_seconds` ago (wall-clock based)."""
        if within_seconds <= 0:
            return set()
        cutoff = time.time() - within_seconds
        return {
            unit
            for unit, info in self.data.get("_units", {}).items()
            if float(info.get("started_epoch", 0)) > cutoff
        }
