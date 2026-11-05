"""Small persisted state: quiet timestamps and started-by-us bookkeeping."""

from __future__ import annotations

import json
import os
import time

from . import log


def _boot_id() -> str:
    """Kernel boot id, so persisted monotonic-derived state can be invalidated."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return "unknown"


class State:
    """Crash-safe JSON state at a root-owned path.

    Keys are scope names; values are dicts of timestamps (wall clock, so they
    survive restarts).
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.data: dict[str, dict] = {}
        self.boot_id = _boot_id()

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
    # Quiet timestamps are stored as WALL CLOCK and converted to monotonic on
    # read. Persisting a monotonic value looks fine until reboot, when the
    # clock restarts near zero: "now - stale_quiet" then stays hugely negative
    # and the drain grace period is never satisfied, so the fleet never drains.
    def quiet_since(self, scope: str) -> float | None:
        """Monotonic timestamp for this boot, or None if the scope was active."""
        entry = self.data.get(scope)
        if not entry or "quiet_since_epoch" not in entry:
            return None
        if entry.get("boot_id") != self.boot_id:
            # Recorded on an earlier boot; treat as idle long enough to drain
            # only once we have observed quiet on THIS boot, so we do not act
            # on a stale timestamp.
            return None
        age = time.time() - float(entry["quiet_since_epoch"])
        return time.monotonic() - max(0.0, age)

    def note_quiet(self, scope: str, mono_now: float) -> None:
        entry = self.data.setdefault(scope, {})
        entry.setdefault("quiet_since_epoch", time.time())
        entry["boot_id"] = self.boot_id
        entry["last_quiet_seen_epoch"] = time.time()

    def note_active(self, scope: str) -> None:
        entry = self.data.setdefault(scope, {})
        entry.pop("quiet_since_epoch", None)
        entry.pop("boot_id", None)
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
