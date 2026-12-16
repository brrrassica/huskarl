"""Scaling policy — a pure function so it is testable without systemd or network.

Rules, in priority order:

  1. Never exceed a scope's installed runner inventory.
  2. Every scope keeps `idle_per_scope` runners warm (0 = fully cold).
  3. A scope with queued or in-progress work may grow to
     `warm_per_active_scope`, so back-to-back jobs don't queue behind a single
     listener.
  4. `global_max_busy` caps simultaneously running listeners; over-subscribed
     scale-ups are trimmed from the least-busy scopes first.
  5. No scale-up while MemAvailable < `mem_guard_mib`. Never scale DOWN for
     memory either — stopping a listener mid-job would fail the job.
  6. Drain only after `drain_grace_seconds` of no work, and only to the floor.
  7. A busy runner (Runner.Worker child) is never stopped. If the only
     candidates are busy, the drain is deferred to the next pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config, Scope
from .units import is_ready


@dataclass
class ScopeView:
    """Everything the planner needs to know about one scope right now."""

    scope: Scope
    states: dict[str, tuple[str, str]]      # unit -> (ActiveState, SubState)
    busy_units: frozenset[str] = frozenset()
    queued: int = 0
    in_progress: int = 0
    poll_error: str = ""
    quiet_since: float | None = None        # monotonic time scope went quiet
    recent_starts: frozenset[str] = frozenset()  # units started < settle ago
    paused: bool = False                   # operator pause: hold exactly what runs
    pinned_target: int | None = None        # operator pin: force this runner count

    @property
    def running_units(self) -> tuple[str, ...]:
        return tuple(u for u in self.scope.runner_units if is_ready(self.states.get(u, ("unknown", "unknown"))))

    @property
    def running(self) -> int:
        return len(self.running_units)

    @property
    def has_work(self) -> bool:
        """True only on a *successful* poll that reports work."""
        return not self.poll_error and (self.queued + self.in_progress) > 0

    @property
    def pending(self) -> int:
        return self.queued + self.in_progress


@dataclass
class Action:
    verb: str   # "start" | "stop"
    unit: str
    scope: str

    def __str__(self) -> str:
        return f"{self.verb} {self.unit}"


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    want: dict[str, int] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)

    @property
    def starts(self) -> list[Action]:
        return [a for a in self.actions if a.verb == "start"]

    @property
    def stops(self) -> list[Action]:
        return [a for a in self.actions if a.verb == "stop"]

    @property
    def empty(self) -> bool:
        return not self.actions


def instance_no(unit: str) -> int:
    """Replica number from the runner name suffix; 0 when there is none.

    The suffix-less primary ranks below every ``-N`` replica so drain order
    (descending) stops replicas first and scale-up order (ascending) warms
    the primary first — see README "Drains stop highest replica numbers first".
    """
    stem = unit[: -len(".service")] if unit.endswith(".service") else unit
    tail = stem.rsplit(".", 1)[-1]
    parts = tail.rsplit("-", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return int(parts[1])
    return 0


def floor_for(config: Config, scope: Scope) -> int:
    return min(config.idle_per_scope, scope.total_runners)


def plan(config: Config, views: list[ScopeView], now: float,
         mem_available_mib: int) -> Plan:
    result = Plan()

    # --- desired count per scope -------------------------------------------
    for view in views:
        name = view.scope.name
        floor = floor_for(config, view.scope)

        if view.paused:
            # Operator pause: freeze capacity exactly where it is. The busy
            # guard still applies because no actions are emitted at all.
            result.want[name] = view.running
            result.notes[name] = "paused by operator; holding"
            continue
        if view.pinned_target is not None:
            target = min(max(0, view.pinned_target), view.scope.total_runners)
            result.want[name] = target
            result.notes[name] = f"pinned to {target} by operator"
            continue

        if view.has_work:
            target = min(config.warm_per_active_scope, view.scope.total_runners)
            result.want[name] = max(view.running, target)
            result.notes[name] = (
                f"work q={view.queued} r={view.in_progress} -> {result.want[name]}"
            )
        elif view.poll_error:
            # Unknown state: hold exactly what we have, never shrink blindly.
            result.want[name] = view.running
            result.notes[name] = f"poll failed ({view.poll_error}); holding {view.running}"
        else:
            quiet_for = (now - view.quiet_since) if view.quiet_since is not None else 0.0
            if view.running < floor:
                # Floor is a target, not just a drain floor: raising
                # idle_per_scope in config must warm the added runners up.
                result.want[name] = floor
                result.notes[name] = f"idle below floor {floor} -> warm to floor"
            elif view.running > floor and quiet_for >= config.drain_grace_seconds:
                result.want[name] = floor
                result.notes[name] = f"quiet {quiet_for:.0f}s -> drain to {floor}"
            else:
                result.want[name] = view.running
                if view.running > floor:
                    result.notes[name] = f"quiet {quiet_for:.0f}s < grace, hold {view.running}"
                else:
                    result.notes[name] = f"idle at floor ({view.running})"

    # --- global ceiling ----------------------------------------------------
    # Idle floors are protected: they are what makes a runner appear instantly
    # when work arrives. Trimming them to satisfy the cap would starve every
    # scope simultaneously, which is how a fleet ends up all-floor and unable
    # to scale at all. Only capacity ABOVE the floor competes for the cap.
    #
    # Scopes whose last poll failed are also untrimmable: "poll failed, hold"
    # means unknown state preserves current capacity. Cutting them under cap
    # pressure would stop runners we cannot prove are unnecessary.
    #
    # Operator-paused and operator-pinned scopes are untrimmable too: pause
    # means "freeze capacity exactly where it is" and pin means "force this
    # runner count", so the global cap must come out of other scopes.
    over = sum(result.want.values()) - config.global_max_busy
    if over > 0:
        # Trim scopes above their floor, least pending work first, so a scope
        # with a real queue keeps its extra runners ahead of an idling one.
        order = sorted(
            (v for v in views
             if not v.poll_error and not v.paused
             and v.pinned_target is None
             and result.want[v.scope.name] > floor_for(config, v.scope)),
            key=lambda v: (v.pending, -result.want[v.scope.name]),
        )
        for view in order:
            if over <= 0:
                break
            name = view.scope.name
            reducible = result.want[name] - floor_for(config, view.scope)
            cut = min(reducible, over)
            if cut > 0:
                result.want[name] -= cut
                over -= cut
                result.notes[name] += f"; global cap to {result.want[name]}"
        if over > 0:
            held = [v.scope.name for v in views
                    if (v.poll_error or v.paused or v.pinned_target is not None)
                    and result.want[v.scope.name] > floor_for(config, v.scope)]
            log_msg = f"cannot satisfy global_max_busy, still {over} over"
            if held:
                log_msg += f"; holding paused/pinned/poll-error scopes: {', '.join(sorted(held))}"
            result.notes.setdefault("_global", log_msg)

    # --- memory guard: block scale-ups only --------------------------------
    if mem_available_mib < config.mem_guard_mib:
        for view in views:
            name = view.scope.name
            if result.want[name] > view.running:
                result.want[name] = view.running
                result.notes[name] += (
                    f"; scale-up blocked (MemAvailable {mem_available_mib}MiB "
                    f"< {config.mem_guard_mib}MiB)"
                )

    # --- translate to unit actions using OBSERVED state ---------------------
    for view in views:
        scope = view.scope
        name = scope.name
        want = result.want[name]
        running = list(view.running_units)

        if want > len(running):
            # A unit started but not yet ready is invisible to `running` and
            # would be re-started every tick during the settle window, each
            # time blocking apply in wait_ready. Mirror the guard applied to
            # stop candidates: skip units we recently started and units still
            # activating — they are already on their way up.
            # Lowest replica first (primary sorts below every -N replica via
            # instance_no), unit name as tie-break for full determinism.
            spare = [u for u in sorted(scope.runner_units, key=lambda u: (instance_no(u), u))
                     if u not in running
                     and u not in view.recent_starts
                     and view.states.get(u, ("unknown", "unknown"))[0] != "activating"]
            for unit in spare[: want - len(running)]:
                result.actions.append(Action("start", unit, name))
        elif want < len(running):
            need = len(running) - want
            # Highest replica first; never stop a busy runner, and never stop
            # one we just started (that would flap without ever serving a job).
            candidates = sorted(
                (u for u in running
                 if u not in view.busy_units and u not in view.recent_starts),
                key=lambda u: (instance_no(u), u),
                reverse=True,
            )
            for unit in candidates[:need]:
                result.actions.append(Action("stop", unit, name))

    return result
