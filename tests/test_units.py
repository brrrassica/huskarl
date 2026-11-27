"""Unit inspection tests."""

from __future__ import annotations

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl import units


class _Shim:
    def __init__(self):
        self._old = []
    def setattr(self, obj, name, val):
        self._old.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)
    def undo(self):
        for obj, name, old in reversed(self._old):
            setattr(obj, name, old)


def _mp(monkeypatch):
    return monkeypatch if monkeypatch is not None else _Shim()


class CP:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def test_main_pid_returns_zero_when_systemd_reports_no_main_pid(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "_run", lambda *a, **k: CP(stdout="0\n"))
        assert units.main_pid("x.service") == 0
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_main_pid_raises_on_probe_failure(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "_run", lambda *a, **k: CP(stdout="", stderr="boom", returncode=1))
        try:
            units.main_pid("x.service")
            raise AssertionError("should have raised")
        except units.MainPIDUnknown:
            pass
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_main_pid_raises_on_timeout(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=20)
        mp.setattr(units, "_run", boom)
        try:
            units.main_pid("x.service")
            raise AssertionError("should have raised")
        except units.MainPIDUnknown:
            pass
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_is_busy_fails_closed_when_main_pid_unknown(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(unit):
            raise units.MainPIDUnknown("nope")
        mp.setattr(units, "main_pid", boom)
        assert units.is_busy("x.service") is True
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_is_busy_false_when_no_main_pid(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "main_pid", lambda unit: 0)
        assert units.is_busy("x.service") is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {name}: {exc}")
    print(f"\n{'FAILED' if failed else 'ALL PASS'} ({failed} failures)")
    raise SystemExit(1 if failed else 0)
