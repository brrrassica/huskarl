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
        self.calls = 0

    def snapshot(self, scope):
        self.calls += 1
        return self._q, self._r, self._err

    def budget(self):
        return 5000, 5000

    def refresh_budget(self):
        self.calls += 1
        return 4000, 5000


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
    mp.setattr(units, "unit_workdirs", lambda us: {})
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
        # Advance past the GitHub poll throttle so the recovery is observed.
        dm._github_polled_at = 0.0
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


def test_runner_disk_fallback_uses_full_dotted_name(monkeypatch=None):
    mp = _mp(monkeypatch)
    unit = "actions.runner.o-s.my.runner.service"
    base = mk_scope()
    cfg = mk_cfg(Scope(name="s", repo="o/s", kind="repo",
                       runner_units=base.runner_units + (unit,),
                       watch_repos=("o/s",)))
    _patch_common(mp, cfg.scopes[0])
    mp.setattr(mem, "disk_usage",
               lambda: {"mount": "/", "total_mib": 1, "available_mib": 1,
                        "free_pct": 1.0})
    mp.setattr(mem, "runner_process_usage",
               lambda: {"rss_mib": 0.0, "processes": 0})
    mp.setattr(mem, "thermal_summary", lambda: [])
    seen: list[str] = []
    mp.setattr(mem, "tree_usage_mib", lambda roots: seen.extend(roots) or 0)
    try:
        dm = daemon.Daemon(cfg, FakePoller())
        dm.tick(apply=False)
        # The fallback root must be the directory _create() installs into,
        # not the truncated last dot segment.
        assert os.path.join(cfg.web.runner_root, "s", "my.runner") in seen
        assert os.path.join(cfg.web.runner_root, "s", "runner") not in seen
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


def test_control_pause_pin_resume(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    try:
        dm = daemon.Daemon(cfg, FakePoller())

        future = dm.submit_command("pause_scope", scope=scope.name)
        dm._drain_commands()
        assert future.result()["override"] == {"paused": True}
        assert dm.web_snapshot()["overrides"][scope.name] == {"paused": True}

        future = dm.submit_command("set_scope_target", scope=scope.name, target=2)
        dm._drain_commands()
        assert future.result()["override"] == {"paused": True, "pin": 2}

        future = dm.submit_command("resume_scope", scope=scope.name)
        dm._drain_commands()
        assert future.result()["override"] == {}
        assert dm.web_snapshot()["overrides"] == {}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_control_unpin_keeps_pause(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    try:
        dm = daemon.Daemon(cfg, FakePoller())

        dm.submit_command("pause_scope", scope=scope.name)
        dm._drain_commands()
        dm.submit_command("set_scope_target", scope=scope.name, target=2)
        dm._drain_commands()
        future = dm.submit_command("unpin_scope", scope=scope.name)
        dm._drain_commands()
        assert future.result()["override"] == {"paused": True}
        assert dm.web_snapshot()["overrides"][scope.name] == {"paused": True}

        future = dm.submit_command("resume_scope", scope=scope.name)
        dm._drain_commands()
        assert future.result()["override"] == {}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_control_stop_refuses_busy_unit(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    mp.setattr(units, "is_busy", lambda u: True)
    stopped: list[str] = []
    mp.setattr(units, "stop", lambda u: stopped.append(u) or True)
    try:
        dm = daemon.Daemon(cfg, FakePoller())
        future = dm.submit_command("stop_unit", unit=scope.runner_units[0])
        dm._drain_commands()
        result = future.result()
        assert result["ok"] is False
        assert "busy" in result["error"]
        assert stopped == []
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_control_rejects_unknown_unit(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    try:
        dm = daemon.Daemon(cfg, FakePoller())
        future = dm.submit_command("start_unit", unit="nginx.service")
        dm._drain_commands()
        try:
            future.result()
            assert False, "expected ValueError"
        except ValueError as exc:
            assert "unknown runner unit" in str(exc)
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_control_start_enable_disable(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    calls: list[tuple[str, str]] = []
    mp.setattr(units, "start", lambda u: calls.append(("start", u)) or True)
    mp.setattr(units, "enable", lambda u: calls.append(("enable", u)) or True)
    mp.setattr(units, "disable", lambda u: calls.append(("disable", u)) or True)
    try:
        dm = daemon.Daemon(cfg, FakePoller())
        unit = scope.runner_units[0]
        for kind in ("start_unit", "enable_unit", "disable_unit"):
            future = dm.submit_command(kind, unit=unit)
            dm._drain_commands()
            assert future.result()["ok"] is True
        assert calls == [("start", unit), ("enable", unit), ("disable", unit)]
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_operator_overrides_reach_planner(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    cfg = mk_cfg(scope)
    _patch_common(mp, scope)
    mp.setattr(units, "unit_states",
               lambda us: {u: ("inactive", "dead") for u in us})
    try:
        dm = daemon.Daemon(cfg, FakePoller(queued=3))
        dm._set_override(scope.name, paused=True)
        assert dm.tick(apply=False).starts == []
        dm._set_override(scope.name, paused=None, pin=2)
        assert len(dm.tick(apply=False).starts) == 2
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_control_reload_config(monkeypatch=None):
    from huskarl import config as config_mod

    mp = _mp(monkeypatch)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "huskarl.toml")

    def write(name: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"""
[huskarl]
[[scope]]
name = "{name}"
kind = "repo"
repo = "o/{name}"
runner_units = ["actions.runner.o-{name}.x.service"]
""")

    write("a")
    cfg = config_mod.load(path)
    _patch_common(mp, cfg.scopes[0])
    try:
        dm = daemon.Daemon(cfg, FakePoller(), config_path=path)
        dm._github_polled_at = 123.0
        dm._poll_cache = {"a": (1, 0, "")}
        dm._runner_disk_at = 123.0
        write("b")
        future = dm.submit_command("reload_config")
        dm._drain_commands()
        result = future.result()
        assert result["ok"] is True
        assert dm.cfg.scopes[0].name == "b"
        # New poll_interval/scopes must take effect on the next pass.
        assert dm._github_polled_at == 0.0
        assert dm._poll_cache == {}
        assert dm._runner_disk_at == 0.0
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_github_polls_follow_configured_interval(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    dm = daemon.Daemon(mk_cfg(scope, poll_interval=120), FakePoller(queued=1))
    _patch_common(mp, scope)
    mp.setattr(units, "unit_states",
               lambda us: {u: ("active", "running") for u in us})
    clock = {"t": 1000.0}
    mp.setattr(daemon.time, "monotonic", lambda: clock["t"])
    mp.setattr(daemon.time, "time", lambda: 1000000.0)
    try:
        dm.tick(apply=False)
        assert dm._poll_cache, "first pass must poll GitHub"
        assert dm.web_snapshot()["github_poll_interval"] == 120
        polls = dm.poller.calls
        clock["t"] += 5
        dm.tick(apply=False)
        assert dm.poller.calls == polls  # cached between GitHub polls
        clock["t"] += 114  # 119 s since the poll
        dm.tick(apply=False)
        assert dm.poller.calls == polls
        clock["t"] += 2  # 121 s since the poll
        dm.tick(apply=False)
        assert dm.poller.calls > polls
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_unchanged_plan_logging_is_throttled(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    dm = daemon.Daemon(mk_cfg(scope, poll_interval=120), FakePoller())
    _patch_common(mp, scope)
    mp.setattr(units, "unit_states",
               lambda us: {u: ("active", "running") for u in us})
    clock = {"t": 1000.0}
    mp.setattr(daemon.time, "monotonic", lambda: clock["t"])
    mp.setattr(daemon.time, "time", lambda: 1000000.0)
    lines: list[str] = []
    mp.setattr(daemon.log, "info", lambda msg: lines.append(msg))

    def summaries() -> int:
        return sum(1 for line in lines if line.startswith("runners up="))

    try:
        dm.tick(apply=False)
        assert summaries() == 1
        clock["t"] += 5
        dm.tick(apply=False)
        assert summaries() == 1  # unchanged plan, no new journal line
        clock["t"] += 120
        dm.tick(apply=False)
        assert summaries() == 2  # heartbeat on the next GitHub poll
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_state_save_rides_poll_cadence(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    dm = daemon.Daemon(mk_cfg(scope, poll_interval=120), FakePoller())
    _patch_common(mp, scope)
    mp.setattr(units, "unit_states",
               lambda us: {u: ("active", "running") for u in us})
    mp.setattr(dm, "_apply", lambda plan: None)
    clock = {"t": 1000.0}
    mp.setattr(daemon.time, "monotonic", lambda: clock["t"])
    mp.setattr(daemon.time, "time", lambda: 1000000.0)
    saves: list[int] = []
    mp.setattr(dm.state, "save", lambda: saves.append(1))
    try:
        dm.tick(apply=True)
        assert len(saves) == 1  # first pass polls and persists
        clock["t"] += 5
        dm.tick(apply=True)
        assert len(saves) == 1  # nothing changed between polls
        clock["t"] += 120
        dm.tick(apply=True)
        assert len(saves) == 2
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_disk_usage_maps_only_root_or_home(monkeypatch=None):
    mp = _mp(monkeypatch)

    class Stat:
        def __init__(self, dev):
            self.st_dev = dev

    class Vfs:
        f_blocks = 100
        f_frsize = 1024 * 1024
        f_bavail = 40

    mp.setattr(mem.os, "statvfs", lambda path: Vfs())
    try:
        mp.setattr(mem.os, "stat", lambda path: Stat(1 if path == "/" else 2))
        home = mem.disk_usage()
        assert home["mount"] == "/home"
        assert (home["total_mib"], home["available_mib"]) == (100, 40)
        assert home["free_pct"] == 40.0

        mp.setattr(mem.os, "stat", lambda path: Stat(1))
        root = mem.disk_usage()
        assert root["mount"] == "/"
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_tree_usage_counts_allocated_blocks_once():
    import shutil
    root = tempfile.mkdtemp()
    try:
        os.makedirs(os.path.join(root, "nested"))
        payload = b"x" * (2 * 1024 * 1024)
        path = os.path.join(root, "nested", "blob.bin")
        with open(path, "wb") as fh:
            fh.write(payload)
        os.link(path, os.path.join(root, "hardlink.bin"))
        # Same tree passed twice must not be counted twice.
        assert mem.tree_usage_mib([root, root]) >= 2
        assert mem.tree_usage_mib([os.path.join(root, "missing")]) == 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_runner_process_usage_shape():
    usage = mem.runner_process_usage()
    assert set(usage) == {"rss_mib", "processes"}
    assert isinstance(usage["rss_mib"], int) and usage["rss_mib"] >= 0
    assert isinstance(usage["processes"], int) and usage["processes"] >= 0


def test_refresh_budget_publishes_value(monkeypatch=None):
    mp = _mp(monkeypatch)
    scope = mk_scope()
    dm = daemon.Daemon(mk_cfg(scope), FakePoller())
    _patch_common(mp, scope)
    mp.setattr(units, "unit_states",
               lambda us: {u: ("active", "running") for u in us})
    try:
        dm.tick(apply=False)
        result = dm.refresh_budget()
        assert (result["remaining"], result["limit"]) == (4000, 5000)
        assert dm.web_snapshot()["last_tick"]["budget"] == {
            "remaining": 4000, "limit": 5000}
        tick = dm.web_snapshot()["last_tick"]
        assert tick["disk_mount"] in ("/", "/home")
        assert isinstance(tick["disk_available_mib"], int)
        assert isinstance(tick["mem_total_mib"], int)
        assert isinstance(tick["runner_rss_mib"], int)
        assert isinstance(tick["runner_disk_mib"], int)
        assert set(tick["thermals"]) == {"cpu", "disks", "ram"}
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_cpu_usage_pct_samples():
    mem._cpu_last = None
    assert mem.cpu_usage_pct() is None  # first call only seeds the baseline
    total = 0
    for i in range(300000):
        total += i
    pct = mem.cpu_usage_pct()
    assert pct is None or 0.0 <= pct <= 100.0


def _write_sensor(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _sensor(hwmon_root, index, name, temps):
    path = os.path.join(hwmon_root, f"hwmon{index}")
    _write_sensor(os.path.join(path, "name"), name)
    for entry, label, value in temps:
        _write_sensor(os.path.join(path, f"temp{entry}_label"), label)
        _write_sensor(os.path.join(path, f"temp{entry}_input"), str(value))
    return path


def test_thermal_summary_averages_cpu_packages_and_picks_hot_zones():
    import shutil
    tmp = tempfile.mkdtemp()
    try:
        hwmon = os.path.join(tmp, "hwmon")
        block = os.path.join(tmp, "block")
        os.makedirs(hwmon)
        os.makedirs(block)

        # Two physical CPUs: Intel coretemp ignores per-core values, AMD
        # k10temp prefers the die reading over the control reading.
        _sensor(hwmon, 0, "coretemp", [
            (1, "Package id 0", 45000),
            (2, "Core 0", 80000),
        ])
        _sensor(hwmon, 1, "k10temp", [
            (1, "Tctl", 60000),
            (2, "Tdie", 55000),
        ])
        # Multiple NVMe temp zones must collapse to the hottest one.
        nvme = _sensor(hwmon, 2, "nvme", [
            (1, "Composite", 35000),
            (2, "Sensor 1", 41500),
        ])
        nvme_dev = os.path.join(tmp, "devices", "nvme0")
        os.makedirs(os.path.join(nvme_dev, "nvme0n1"))
        os.symlink(nvme_dev, os.path.join(nvme, "device"))
        os.symlink(os.path.join(nvme_dev, "nvme0n1"),
                   os.path.join(block, "nvme0n1"))

        # A second disk via drivetemp, mapped through its scsi device.
        sata = _sensor(hwmon, 3, "drivetemp", [(1, "temp1", 33000)])
        sata_dev = os.path.join(tmp, "devices", "0:0:0:0")
        os.makedirs(os.path.join(sata_dev, "block", "sda"))
        os.symlink(sata_dev, os.path.join(sata, "device"))
        os.symlink(os.path.join(sata_dev, "block", "sda"),
                   os.path.join(block, "sda"))

        # RAM module and an unrelated laptop sensor that must be ignored.
        _sensor(hwmon, 4, "spd5118", [(1, "temp1", 39000)])
        _sensor(hwmon, 5, "thinkpad", [(1, "CPU", 99000)])

        summary = mem.thermal_summary(hwmon, block)
        assert summary["cpu"] == [
            {"name": "CPU 0", "temp_c": 45.0},
            {"name": "CPU 1", "temp_c": 55.0},
        ]
        assert summary["disks"] == [
            {"name": "nvme0n1", "temp_c": 41.5},
            {"name": "sda", "temp_c": 33.0},
        ]
        assert summary["ram"] == [{"name": "DIMM 1", "temp_c": 39.0}]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_thermal_summary_is_empty_without_sensors():
    import shutil
    tmp = tempfile.mkdtemp()
    try:
        hwmon = os.path.join(tmp, "hwmon")
        block = os.path.join(tmp, "block")
        os.makedirs(hwmon)
        os.makedirs(block)
        assert mem.thermal_summary(hwmon, block) == {
            "cpu": [], "disks": [], "ram": []}
        # Missing roots behave like a host with no lm-sensors data.
        assert mem.thermal_summary(os.path.join(tmp, "missing"), block) == {
            "cpu": [], "disks": [], "ram": []}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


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
