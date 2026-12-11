"""Daemon behavior tests."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl import daemon, mem, units
from huskarl.config import Config, Scope


class FakePoller:
    def __init__(self, queued=0, in_progress=0, err=""):
        self._q = queued
        self._r = in_progress
        self._err = err

    def snapshot(self, scope):
        return self._q, self._r, self._err

    def budget(self):
        return 5000, 5000


def mk_scope(name="s", n=3):
    us = tuple(f"actions.runner.{name}.host-{i}.service" for i in range(1, n + 1))
    return Scope(name=name, repo=f"o/{name}", kind="repo", runner_units=us, watch_repos=(f"o/{name}",))


def mk_cfg(scope, **kw):
    base = dict(state_file="", idle_per_scope=1, warm_per_active_scope=3,
                global_max_busy=8, mem_guard_mib=0, drain_grace_seconds=120,
                poll_interval=20)
    base.update(kw)
    return Config(scopes=(scope,), **base)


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


def _patch_common(mp, scope):
    mp.setattr(units, "list_runner_units", lambda: list(scope.runner_units))
    mp.setattr(units, "is_busy", lambda u: False)
    mp.setattr(units, "is_ready", lambda st: st[0] == "active" and st[1] == "running")
    mp.setattr(mem, "available_mib", lambda: 20000)


def test_dry_run_tick_does_not_mutate_or_persist_state(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        d = tempfile.mkdtemp()
        state_path = os.path.join(d, "state.json")
        scope = mk_scope()
        cfg = mk_cfg(scope, state_file=state_path)
        dm = daemon.Daemon(cfg, FakePoller(queued=2), dry_run=True)
        dm.state.load()
        _patch_common(mp, scope)
        mp.setattr(units, "unit_states", lambda us: {
            u: (("active", "running") if i == 0 else ("inactive", "dead"))
            for i, u in enumerate(us)
        })

        plan = dm.tick()
        assert len(plan.starts) == 2
        assert not os.path.exists(state_path)
        assert dm.state.data == {}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_dry_run_quiet_does_not_create_state_dir(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        d = tempfile.mkdtemp()
        state_path = os.path.join(d, "subdir", "state.json")
        scope = mk_scope()
        cfg = mk_cfg(scope, state_file=state_path)
        dm = daemon.Daemon(cfg, FakePoller(queued=0, in_progress=0), dry_run=True)
        dm.state.load()
        _patch_common(mp, scope)
        mp.setattr(units, "unit_states", lambda us: {
            u: (("active", "running") if i == 0 else ("inactive", "dead"))
            for i, u in enumerate(us)
        })

        dm.tick()
        assert not os.path.exists(os.path.dirname(state_path))
        assert dm.state.data == {}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_apply_skips_stop_if_unit_becomes_busy(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        from huskarl import planner
        scope = mk_scope()
        cfg = mk_cfg(scope)
        dm = daemon.Daemon(cfg, FakePoller(), dry_run=False)
        _patch_common(mp, scope)
        stopped = []
        mp.setattr(units, "is_busy", lambda u: True)
        mp.setattr(units, "stop", lambda u: stopped.append(u) or True)
        plan = planner.Plan(actions=[planner.Action("stop", scope.runner_units[2], scope.name)])
        dm._apply(plan)
        assert stopped == []
    finally:
        if hasattr(mp, "undo"):
            mp.undo()

def test_poll_error_reanchors_quiet_clock(monkeypatch=None):
    mp = _mp(monkeypatch)
    try:
        scope = mk_scope()
        cfg = mk_cfg(scope, drain_grace_seconds=120)
        poller = FakePoller(queued=0, in_progress=0, err="timeout")
        dm = daemon.Daemon(cfg, poller, dry_run=False)
        _patch_common(mp, scope)
        # All 3 units running, none busy (above idle floor of 1).
        mp.setattr(units, "unit_states", lambda us: {u: ("active", "running") for u in us})
        # Quiet period started long ago.
        dm.state.data[scope.name] = {
            "quiet_since_epoch": 1.0,
            "quiet_since_mono": 10.0,
            "boot_id": dm.state.boot_id,
        }
        clock = {"t": 200.0}
        mp.setattr(daemon.time, "monotonic", lambda: clock["t"])
        mp.setattr(daemon.time, "time", lambda: 1000000.0)

        # Error tick: should re-anchor, not let grace age.
        plan1 = dm.tick(apply=True)
        assert plan1.stops == []
        assert dm.state.data[scope.name]["quiet_since_mono"] == 200.0

        # Recovery tick shortly after: grace must restart from re-anchor.
        poller._err = ""
        clock["t"] = 210.0
        plan2 = dm.tick(apply=True)
        assert plan2.stops == []  # only 10s quiet since recovery anchor, not 200s
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_web_snapshot_lists_scopes():
    scope = mk_scope()
    dm = daemon.Daemon(mk_cfg(scope), FakePoller())
    snap = dm.web_snapshot()
    assert snap["scopes"][0]["name"] == scope.name
    assert snap["scopes"][0]["runner_units"] == list(scope.runner_units)
    assert snap["dry_run"] is False


def test_web_snapshot_includes_last_tick(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    mp.setattr(units, "unit_states",
               lambda us: {u: ("active", "running") for u in us})
    try:
        dm = daemon.Daemon(cfg, FakePoller(queued=1))
        assert dm.web_snapshot()["last_tick"] is None
        dm.tick(apply=False)
        last = dm.web_snapshot()["last_tick"]
        assert last["scopes"][0]["name"] == scope.name
        assert last["scopes"][0]["queued"] == 1
        assert last["plan"]["want"][scope.name] == 3
        assert last["budget"] == {"remaining": 5000, "limit": 5000}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_start_and_stop_web(monkeypatch=None):
    from huskarl.config import Web

    mp = _mp(monkeypatch)
    scope = mk_scope()
    tmp = tempfile.mkdtemp()
    cfg = mk_cfg(scope, web=Web(
        enabled=True,
        bind=("127.0.0.1",),
        port=0,
        token_file=os.path.join(tmp, "token"),
        audit_file=os.path.join(tmp, "audit.jsonl"),
    ))
    _patch_common(mp, scope)
    try:
        dm = daemon.Daemon(cfg, FakePoller())
        dm.start_web()
        assert dm._web_server is not None
        assert dm._web_server.addresses
        dm.stop_web()
        assert dm._web_server is None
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
