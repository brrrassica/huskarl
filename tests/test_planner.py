"""Planner policy tests. Run: python3 -m pytest tests/ -q  (or python3 tests/test_planner.py)."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.config import Config, Scope
from huskarl.planner import ScopeView, plan

READY = ("active", "running")
DOWN = ("inactive", "dead")


def mk_scope(name: str, n: int) -> Scope:
    units = tuple(
        f"actions.runner.{name}.opencode-sam-{name}{'' if i == 1 else f'-{i}'}.service"
        for i in range(1, n + 1)
    )
    return Scope(name=name, repo=f"acabtech/{name}", kind="repo",
                 runner_units=units, watch_repos=(f"acabtech/{name}",))


def mk_view(scope: Scope, up: int, queued: int = 0, running_jobs: int = 0,
            busy: frozenset[str] = frozenset(), quiet_since: float | None = None,
            poll_error: str = "") -> ScopeView:
    states = {u: (READY if i < up else DOWN) for i, u in enumerate(scope.runner_units)}
    return ScopeView(scope=scope, states=states, busy_units=busy,
                     queued=queued, in_progress=running_jobs,
                     poll_error=poll_error, quiet_since=quiet_since)


def cfg(**kw) -> Config:
    base = dict(idle_per_scope=1, warm_per_active_scope=3, global_max_busy=8,
                mem_guard_mib=4096, drain_grace_seconds=120)
    base.update(kw)
    return Config(**base)


def test_idle_scope_at_floor_makes_no_changes():
    s = mk_scope("openrator", 3)
    p = plan(cfg(), [mk_view(s, up=1)], now=1000.0, mem_available_mib=20000)
    assert p.actions == [], p.actions


def test_active_scope_scales_to_warm_target():
    s = mk_scope("openrator", 3)
    p = plan(cfg(), [mk_view(s, up=1, queued=2)], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 3
    assert len(p.starts) == 2
    assert all(a.verb == "start" for a in p.actions)
    # Highest replicas start first, primary already up.
    assert [a.unit for a in p.starts] == list(s.runner_units[1:])


def test_scale_up_starts_primary_before_replica1():
    """Regression: scale-up must have a deterministic primary-first order.

    instance_no() returned 1 for both the primary and the -1 replica, so the
    stable spare-selection sort left start order to config list position: with
    the replica listed first, the -1 warmed up while the primary stayed cold.
    """
    # Replica listed before the primary, mirroring the reported config order.
    s = Scope(name="cold", repo="acabtech/cold", kind="repo",
              runner_units=("actions.runner.cold.opencode-sam-cold-1.service",
                            "actions.runner.cold.opencode-sam-cold.service"),
              watch_repos=("acabtech/cold",))
    v = mk_view(s, up=0, queued=1)
    p = plan(cfg(), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 2  # warm target capped at total inventory
    assert [a.unit for a in p.starts] == [
        s.runner_units[1],  # primary (no suffix) first
        s.runner_units[0],  # then the -1 replica
    ]


def test_active_scope_respects_inventory():
    s = mk_scope("small", 1)
    p = plan(cfg(), [mk_view(s, up=1, queued=5)], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 1
    assert p.actions == []


def test_grace_period_holds_before_draining():
    s = mk_scope("openrator", 3)
    v = mk_view(s, up=3, queued=0, quiet_since=950.0)
    p = plan(cfg(drain_grace_seconds=120), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 3, "50s quiet < 120s grace must hold"
    assert p.actions == []


def test_drains_after_grace_to_floor():
    s = mk_scope("openrator", 3)
    v = mk_view(s, up=3, quiet_since=800.0)
    p = plan(cfg(drain_grace_seconds=120), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 1
    assert len(p.stops) == 2
    # Replicas stop first, primary survives.
    assert s.runner_units[0] not in [a.unit for a in p.stops]


def test_drain_stops_replica1_before_primary():
    """Regression: primary must not tie with the -1 replica in drain order.

    instance_no() returned 1 for both the suffix-less primary and the -1
    replica, so the descending drain sort fell back to the unit name and
    ``.service`` > ``-1.service`` made the primary the first stop candidate.
    """
    s = Scope(name="tied", repo="acabtech/tied", kind="repo",
              runner_units=("actions.runner.tied.opencode-sam-tied.service",
                            "actions.runner.tied.opencode-sam-tied-1.service"),
              watch_repos=("acabtech/tied",))
    v = mk_view(s, up=2, quiet_since=800.0)
    p = plan(cfg(drain_grace_seconds=120), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 1
    assert [a.unit for a in p.stops] == [s.runner_units[1]], \
        "the -1 replica must be drained, the primary must survive"


def test_busy_runner_is_never_stopped():
    s = mk_scope("openrator", 3)
    busy = frozenset({s.runner_units[2]})
    v = mk_view(s, up=3, quiet_since=800.0, busy=busy)
    p = plan(cfg(drain_grace_seconds=120), [v], now=1000.0, mem_available_mib=20000)
    assert s.runner_units[2] not in [a.unit for a in p.stops], "must not stop a busy runner"


def test_all_busy_defers_drain():
    s = mk_scope("openrator", 3)
    busy = frozenset(s.runner_units)
    v = mk_view(s, up=3, quiet_since=800.0, busy=busy)
    p = plan(cfg(drain_grace_seconds=120), [v], now=1000.0, mem_available_mib=20000)
    assert p.stops == [], "no idle unit to stop; drain must defer"


def test_poll_error_holds_state_never_shrinks():
    s = mk_scope("openrator", 3)
    v = mk_view(s, up=3, quiet_since=0.0, poll_error="HTTP 502")
    p = plan(cfg(), [v], now=100000.0, mem_available_mib=20000)
    assert p.want[s.name] == 3, "unknown state must not trigger a drain"
    assert p.actions == []


def test_poll_error_scope_not_trimmed_under_global_cap():
    """A poll-error scope must hold; cap pressure trims active scopes instead."""
    err = mk_scope("broken", 3)
    busy = mk_scope("busy", 3)
    views = [
        mk_view(err, up=3, quiet_since=0.0, poll_error="HTTP 502"),
        mk_view(busy, up=1, queued=9),
    ]
    p = plan(cfg(global_max_busy=4, warm_per_active_scope=3), views,
             now=1000.0, mem_available_mib=20000)
    assert p.want["broken"] == 3, "poll-error scope must not be shrunk under cap pressure"
    assert p.want["busy"] == 1, "active scope absorbs cap pressure, not the unknown one"
    assert all(a.scope != "broken" for a in p.stops)


def test_memory_guard_blocks_scale_up_but_allows_drain():
    s = mk_scope("openrator", 3)
    p = plan(cfg(mem_guard_mib=4096), [mk_view(s, up=1, queued=3)],
             now=1000.0, mem_available_mib=1000)
    assert p.want[s.name] == 1, "low memory must block scale-up"
    assert p.starts == []

    v = mk_view(s, up=3, quiet_since=0.0)
    p2 = plan(cfg(mem_guard_mib=4096), [v], now=1000.0, mem_available_mib=1000)
    assert len(p2.stops) == 2, "low memory must still permit draining idle runners"


def test_global_cap_trims_least_busy_scope_first():
    a, b = mk_scope("busy", 3), mk_scope("quietish", 3)
    views = [
        mk_view(a, up=1, queued=9),          # lots of work
        mk_view(b, up=1, queued=1),          # a little work
    ]
    p = plan(cfg(global_max_busy=4, warm_per_active_scope=3), views,
             now=1000.0, mem_available_mib=20000)
    assert sum(p.want.values()) == 4
    assert p.want["busy"] == 3, "busiest scope keeps its runners"
    assert p.want["quietish"] == 1, "quietish scope is trimmed first"


def test_floors_never_consume_all_headroom():
    """Regression: floors summing to the cap must not block all scale-up.

    Live failure: 8 scopes x floor 1 == global_max_busy 8, so the global trim
    cut every scope back to its floor and a scope with a queued job never
    grew. The fleet sat at 8 forever and every log line looked healthy.
    """
    scopes = [mk_scope(f"s{i}", 3) for i in range(8)]
    views = [mk_view(s, up=1) for s in scopes]
    # One scope has real work.
    views[0].queued = 1
    p = plan(cfg(idle_per_scope=1, global_max_busy=12, warm_per_active_scope=3),
             views, now=1000.0, mem_available_mib=20000)
    assert p.want[scopes[0].name] > 1, "scope with a queue must exceed its floor"


def test_floors_are_protected_from_trimming():
    """Trim must come out of burst capacity, never out of idle floors."""
    scopes = [mk_scope(f"s{i}", 3) for i in range(2)]
    views = [mk_view(s, up=3) for s in scopes]  # both bursted to 3 = 6 wanted
    p = plan(cfg(idle_per_scope=1, global_max_busy=4, warm_per_active_scope=3),
             views, now=1000.0, mem_available_mib=20000)
    assert sum(p.want.values()) == 4
    assert all(p.want[s.name] >= 1 for s in scopes), "floors were trimmed away"


def test_recently_started_runner_is_not_reaped():
    """A runner started within start_settle_seconds must not be stopped."""
    s = mk_scope("openrator", 3)
    fresh = frozenset({s.runner_units[2]})
    v = ScopeView(scope=s, states={u: READY for u in s.runner_units},
                  quiet_since=800.0, recent_starts=fresh)
    p = plan(cfg(drain_grace_seconds=120), [v], now=1000.0, mem_available_mib=20000)
    assert s.runner_units[2] not in [a.unit for a in p.stops]
    # It drains the older replica instead.
    assert s.runner_units[1] in [a.unit for a in p.stops]


def test_raising_idle_floor_warms_up_scopes():
    """Regression: idle scopes must scale UP when idle_per_scope grows."""
    s = mk_scope("openrator", 3)
    v = mk_view(s, up=1)  # idle, one running, no work
    p = plan(cfg(idle_per_scope=2), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 2, "floor 2 must add a runner, not just cap drains"
    assert len(p.starts) == 1


def test_zero_idle_allows_full_cold_drain():
    s = mk_scope("openrator", 3)
    v = mk_view(s, up=3, quiet_since=0.0)
    p = plan(cfg(idle_per_scope=0, drain_grace_seconds=0), [v],
             now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 0
    assert len(p.stops) == 3


def test_observed_running_not_assumed_contiguous():
    """Scope with only its -2 replica up must start the primary, not -2."""
    s = mk_scope("openrator", 3)
    states = {s.runner_units[0]: DOWN, s.runner_units[1]: READY, s.runner_units[2]: DOWN}
    v = ScopeView(scope=s, states=states, queued=2)
    p = plan(cfg(), [v], now=1000.0, mem_available_mib=20000)
    started = [a.unit for a in p.starts]
    assert s.runner_units[0] in started, "primary must be started"
    assert s.runner_units[1] not in started, "already-running unit must not restart"


def test_recently_started_runner_is_not_restarted():
    """A unit started but not yet ready must not be re-started next tick."""
    s = mk_scope("openrator", 3)
    fresh = frozenset({s.runner_units[1]})
    v = ScopeView(scope=s, states={u: READY if i == 0 else DOWN
                                   for i, u in enumerate(s.runner_units)},
                  queued=2, recent_starts=fresh)
    p = plan(cfg(warm_per_active_scope=3), [v], now=1000.0, mem_available_mib=20000)
    started = [a.unit for a in p.starts]
    assert s.runner_units[1] not in started, "recently started unit must not be re-started"
    assert s.runner_units[2] in started, "the settled spare must still be started"


def test_activating_runner_is_not_restarted():
    """A unit stuck in activating is already on its way up; do not re-start."""
    s = mk_scope("openrator", 3)
    states = {s.runner_units[0]: READY, s.runner_units[1]: ("activating", "start"),
              s.runner_units[2]: DOWN}
    v = ScopeView(scope=s, states=states, queued=2)
    p = plan(cfg(warm_per_active_scope=3), [v], now=1000.0, mem_available_mib=20000)
    started = [a.unit for a in p.starts]
    assert s.runner_units[1] not in started, "activating unit must not be re-started"
    assert s.runner_units[2] in started


def test_paused_scope_holds_capacity():
    s = mk_scope("paused", 3)
    v = mk_view(s, up=2, queued=5)
    v.paused = True
    p = plan(cfg(), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 2
    assert p.actions == []
    assert "paused" in p.notes[s.name]


def test_paused_scope_not_trimmed_under_global_cap():
    """Pause freezes capacity; cap pressure must trim other scopes instead."""
    paused = mk_scope("paused", 3)
    busy = mk_scope("busy", 3)
    pv = mk_view(paused, up=3, quiet_since=0.0)
    pv.paused = True
    p = plan(cfg(global_max_busy=4, warm_per_active_scope=3),
             [pv, mk_view(busy, up=1, queued=9)],
             now=1000.0, mem_available_mib=20000)
    assert p.want["paused"] == 3, "paused scope must not be trimmed"
    assert all(a.scope != "paused" for a in p.stops)
    assert sum(p.want.values()) == 4


def test_pinned_scope_not_trimmed_under_global_cap():
    """Pin forces a runner count; cap pressure must trim other scopes instead."""
    pinned = mk_scope("pinned", 3)
    busy = mk_scope("busy", 3)
    pv = mk_view(pinned, up=1, quiet_since=0.0)
    pv.pinned_target = 3
    p = plan(cfg(global_max_busy=4, warm_per_active_scope=3),
             [pv, mk_view(busy, up=1, queued=9)],
             now=1000.0, mem_available_mib=20000)
    assert p.want["pinned"] == 3, "pinned scope must not be trimmed"
    assert all(a.scope != "pinned" for a in p.stops)
    assert sum(p.want.values()) == 4


def test_pinned_scope_scales_to_target_without_work():
    s = mk_scope("pinned", 3)
    v = mk_view(s, up=1)
    v.pinned_target = 3
    p = plan(cfg(), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 3
    assert len(p.starts) == 2


def test_pinned_scope_drains_to_target():
    s = mk_scope("pinned", 3)
    v = mk_view(s, up=3)
    v.pinned_target = 1
    p = plan(cfg(), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 1
    assert len(p.stops) == 2


def test_pinned_scope_never_stops_busy_runner():
    s = mk_scope("pinned", 3)
    busy = s.runner_units[2]
    v = mk_view(s, up=3, busy=frozenset({busy}))
    v.pinned_target = 1
    p = plan(cfg(), [v], now=1000.0, mem_available_mib=20000)
    assert p.want[s.name] == 1
    assert busy not in [a.unit for a in p.stops]
    assert len(p.stops) == 2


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
