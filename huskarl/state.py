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
                self.data = {}
                for k, v in raw.items():
                    if not isinstance(v, dict):
                        continue
                    if k == "_units":
                        units = {}
                        for unit, info in v.items():
                            if isinstance(info, dict):
                                units[unit] = self._sanitize_epochs(info)
                        self.data[k] = units
                    else:
                        self.data[k] = self._sanitize_epochs(v)
        except FileNotFoundError:
            self.data = {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            # UnicodeDecodeError is a ValueError, not an OSError, so a
            # non-UTF-8 (hand-edited or corrupted) state file must be caught
            # explicitly or it escapes load() and kills the daemon at startup.
            log.warn(f"state unreadable ({exc}); starting fresh")
            self.data = {}

    @staticmethod
    def _sanitize_epochs(entry: dict) -> dict:
        """Drop epoch fields that cannot be parsed as floats.

        A hand-edited or partially-repaired state file must not brick every
        future tick: bad timestamps are treated as absent so the governor can
        recover on its own.
        """
        out = dict(entry)
        for key in list(out):
            if not (key == "started_epoch" or key.endswith("_epoch")):
                continue
            try:
                float(out[key])
            except (TypeError, ValueError):
                log.warn(f"state: dropping malformed {key}={out[key]!r}")
                out.pop(key, None)
        return out

    def save(self) -> None:
        if not self.path:
            # No state file configured: persist nothing rather than writing a
            # stray ".tmp" next to the process working directory.
            return
        tmp = f"{self.path}.tmp"
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            if parent:
                dirfd = os.open(parent, os.O_DIRECTORY)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
        except OSError as exc:
            log.warn(f"cannot persist state: {exc}")

    # -- per-scope helpers -------------------------------------------------
    # Quiet timestamps store both a wall-clock epoch (for inspection/fallback)
    # and a monotonic anchor (for grace decisions on this boot). Persisting only
    # monotonic breaks across reboot; computing monotonic from wall-clock age on
    # read breaks on NTP/VM clock steps. Use the monotonic anchor when valid.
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
        mono = entry.get("quiet_since_mono")
        if mono is not None:
            try:
                return float(mono)
            except (TypeError, ValueError):
                pass
        # Legacy fallback: convert wall-clock age to monotonic.
        try:
            age = time.time() - float(entry["quiet_since_epoch"])
        except (TypeError, ValueError):
            return None
        return time.monotonic() - max(0.0, age)

    def note_quiet(self, scope: str, mono_now: float) -> None:
        entry = self.data.setdefault(scope, {})
        if entry.get("boot_id") != self.boot_id or "quiet_since_epoch" not in entry:
            entry["quiet_since_epoch"] = time.time()
            entry["quiet_since_mono"] = mono_now
        entry["boot_id"] = self.boot_id
        entry["last_quiet_seen_epoch"] = time.time()

    def pause_quiet(self, scope: str, mono_now: float) -> None:
        """Re-anchor an in-progress quiet period so grace restarts after recovery."""
        entry = self.data.get(scope)
        if not entry or "quiet_since_epoch" not in entry:
            return
        if entry.get("boot_id") != self.boot_id:
            return
        entry["quiet_since_epoch"] = time.time()
        entry["quiet_since_mono"] = mono_now
        entry["boot_id"] = self.boot_id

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
        recent: set[str] = set()
        for unit, info in self.data.get("_units", {}).items():
            try:
                started = float(info.get("started_epoch", 0))
            except (TypeError, ValueError):
                continue
            if started > cutoff:
                recent.add(unit)
        return recent
