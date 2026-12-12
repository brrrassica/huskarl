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


def test_start_returns_false_on_timeout(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=90)
        mp.setattr(units, "_run", boom)
        assert units.start("x.service") is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_stop_returns_false_on_oserror(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise OSError("no systemd")
        mp.setattr(units, "_run", boom)
        assert units.stop("x.service") is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_unit_states_returns_empty_on_timeout(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=40)
        mp.setattr(units, "_run", boom)
        assert units.unit_states(["x.service"]) == {}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_unit_states_returns_empty_on_oserror(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise OSError("no systemd")
        mp.setattr(units, "_run", boom)
        assert units.unit_states(["x.service"]) == {}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_list_runner_units_returns_empty_on_timeout(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)
        mp.setattr(units, "_run", boom)
        assert units.list_runner_units() == []
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_list_runner_units_returns_empty_on_oserror(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise OSError("no systemd")
        mp.setattr(units, "_run", boom)
        assert units.list_runner_units() == []
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_disable_returns_false_on_timeout(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)
        mp.setattr(units, "_run", boom)
        assert units.disable("x.service") is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_disable_calls_systemctl_disable(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        calls = []
        def fake_run(argv, timeout=30):
            calls.append(argv)
            return CP()
        mp.setattr(units, "_run", fake_run)
        assert units.disable("x.service") is True
        assert calls == [["systemctl", "disable", "x.service"]]
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_enable_calls_systemctl_enable(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        calls = []
        def fake_run(argv, timeout=30):
            calls.append(argv)
            return CP()
        mp.setattr(units, "_run", fake_run)
        assert units.enable("x.service") is True
        assert calls == [["systemctl", "enable", "x.service"]]
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_enable_returns_false_on_failure(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "_run", lambda *a, **k: CP(stderr="no", returncode=1))
        assert units.enable("x.service") is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_daemon_reload_calls_systemctl(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        calls = []
        def fake_run(argv, timeout=30):
            calls.append(argv)
            return CP()
        mp.setattr(units, "_run", fake_run)
        assert units.daemon_reload() is True
        assert calls == [["systemctl", "daemon-reload"]]
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_daemon_reload_returns_false_on_oserror(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise OSError("no systemctl")
        mp.setattr(units, "_run", boom)
        assert units.daemon_reload() is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_children_returns_none_on_listdir_error(monkeypatch=None):
    """A failed /proc traversal must be indeterminate, not empty."""
    mp = _mp(monkeypatch)
    try:
        def boom(path):
            raise OSError("proc gone")
        mp.setattr(os, "listdir", boom)
        assert units._children(4242) is None
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_children_returns_none_when_task_children_read_fails(monkeypatch=None):
    """A tid read failure may hide reparented children: indeterminate.

    `pid` does not exist on the test host, so after faking listdir the
    children-file open fails with FileNotFoundError (an OSError).
    """
    mp = _mp(monkeypatch)
    try:
        mp.setattr(os, "listdir", lambda path: ["5"])
        assert units._children(1 << 28) is None
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_worker_pids_raises_when_tree_unknown(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "_children", lambda pid: None)
        try:
            units.worker_pids(4242)
            raise AssertionError("should have raised")
        except units.TreeUnknown:
            pass
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_worker_pids_raises_when_comm_read_fails(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "_children", lambda pid: [7] if pid == 4242 else [])
        mp.setattr(units, "_comm", lambda pid: None)
        try:
            units.worker_pids(4242)
            raise AssertionError("should have raised")
        except units.TreeUnknown:
            pass
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_is_busy_fails_closed_when_proc_tree_unknown(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "main_pid", lambda unit: 4242)
        mp.setattr(units, "_children", lambda pid: None)
        assert units.is_busy("x.service") is True
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_is_busy_false_when_tree_walks_clean_with_no_workers(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        mp.setattr(units, "main_pid", lambda unit: 4242)
        mp.setattr(units, "_children",
                   lambda pid: [7] if pid == 4242 else [])
        mp.setattr(units, "_comm", lambda pid: "Runner.Listener")
        assert units.is_busy("x.service") is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_descendants_returns_none_when_depth_cap_truncates(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        # Build a chain deeper than max_depth=2: 1 -> [2], 2 -> [3], 3 -> [4]
        tree = {1: [2], 2: [3], 3: [4], 4: []}
        mp.setattr(units, "_children", lambda pid: list(tree.get(pid, [])))
        assert units._descendants(1, max_depth=2) is None
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_wait_ready_returns_false_when_cancelled(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        calls = []
        def fake_unit_states(us):
            calls.append(1)
            return {us[0]: ("activating", "start")}
        mp.setattr(units, "unit_states", fake_unit_states)
        mp.setattr(units.time, "sleep", lambda s: None)
        # cancel immediately on second check
        flags = {"n": 0}
        def cancelled():
            flags["n"] += 1
            return flags["n"] > 1
        assert units.wait_ready("x.service", timeout=10, cancelled=cancelled) is False
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_comm_returns_none_on_invalid_utf8(monkeypatch=None):
    # comm is an arbitrary kernel string; a non-UTF-8 comm must be treated
    # as indeterminate (None) rather than raising UnicodeDecodeError.
    mp = _mp(monkeypatch)
    try:
        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path).endswith("/comm"):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return real_open(path, *args, **kwargs)

        import builtins
        mp.setattr(builtins, "open", fake_open)
        assert units._comm(4242) is None
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_unit_workdirs_parses_systemctl_blocks(monkeypatch=None):
    mp = _mp(monkeypatch)
    out = ("Id=a.service\nWorkingDirectory=/srv/a\n\n"
           "Id=b.service\nWorkingDirectory=/srv/b\n\n")
    try:
        mp.setattr(units, "_run", lambda *a, **k: CP(stdout=out))
        assert units.unit_workdirs(["a.service", "b.service"]) == {
            "a.service": "/srv/a", "b.service": "/srv/b"}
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
