"""The reconciler loop."""

from __future__ import annotations

import signal
import time

from . import log, mem, planner, units
from .config import Config
from .github import GitHubError, Poller, RateLimited
from .state import State


class Daemon:
    def __init__(self, config: Config, poller: Poller, dry_run: bool = False) -> None:
        self.cfg = config
        self.poller = poller
        self.dry_run = dry_run
        self.state = State(config.state_file)
        self._stop = False
        self._poll_warned: dict[str, str] = {}

        # Validate the config against reality once at startup. A typo here
        # would otherwise leave a scope permanently under-provisioned.
        installed = set(units.list_runner_units())
        missing: list[str] = []
        for scope in config.scopes:
            for unit in scope.runner_units:
                if unit not in installed:
                    missing.append(unit)
        if missing:
            log.warn(f"{len(missing)} configured unit(s) not installed on this host:")
            for unit in missing:
                log.warn(f"  {unit}")

    # -- lifecycle ---------------------------------------------------------
    def request_stop(self, *_args: object) -> None:
        log.info("stop requested")
        self._stop = True

    def run_forever(self) -> int:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        self.state.load()
        log.info(
            f"huskarl starting — {len(self.cfg.scopes)} scopes, "
            f"{sum(s.total_runners for s in self.cfg.scopes)} runners, "
            f"poll={self.cfg.poll_interval}s dry_run={self.dry_run}"
        )
        failures = 0
        while not self._stop:
            try:
                self.tick()
                failures = 0
            except Exception as exc:  # never die on a transient fault
                failures += 1
                backoff = min(300, 10 * failures)
                log.error(f"tick failed ({exc}); retrying in {backoff}s")
                self._sleep(backoff)
                continue
            self._sleep(self.cfg.poll_interval)
        if not self.dry_run:
            self.state.save()
        log.info("huskarl stopped")
        return 0

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self._stop and time.monotonic() < deadline:
            time.sleep(min(1.0, deadline - time.monotonic()))

    # -- one reconcile pass ------------------------------------------------
    def tick(self, apply: bool | None = None) -> planner.Plan:
        do_apply = (not self.dry_run) if apply is None else apply
        now = time.monotonic()

        all_units = [u for s in self.cfg.scopes for u in s.runner_units]
        states = units.unit_states(all_units)

        # Units started recently must not be reaped: stopping a runner seconds
        # after starting it guarantees it never serves a job and makes the
        # scope flap between target and floor.
        settled = self.state.recently_started(self.cfg.start_settle_seconds)

        views: list[planner.ScopeView] = []
        for scope in self.cfg.scopes:
            running = [u for u in scope.runner_units
                       if units.is_ready(states.get(u, ("unknown", "unknown")))]
            busy = frozenset(u for u in running if units.is_busy(u))

            queued, running_jobs, err = self.poller.snapshot(scope)
            if err:
                log.warn(f"{scope.name}: poll error: {err}")

            has_work = not err and (queued + running_jobs) > 0
            if do_apply:
                if has_work:
                    self.state.note_active(scope.name)
                elif err:
                    # Keep unknown-state hold, but don't let grace elapse while
                    # the scope is unobservable (e.g. rate-limit backoff).
                    self.state.pause_quiet(scope.name, now)
                else:
                    self.state.note_quiet(scope.name, now)

            views.append(planner.ScopeView(
                scope=scope,
                states={u: states.get(u, ("unknown", "unknown")) for u in scope.runner_units},
                busy_units=busy,
                queued=queued,
                in_progress=running_jobs,
                poll_error=err,
                quiet_since=self.state.quiet_since(scope.name),
                recent_starts=frozenset(u for u in scope.runner_units if u in settled),
            ))

        plan = planner.plan(self.cfg, views, now, mem.available_mib())
        self._log_plan(plan, views)
        self._check_budget()

        try:
            if do_apply and not plan.empty:
                self._apply(plan)
        finally:
            if do_apply:
                self.state.save()
        return plan

    def _check_budget(self) -> None:
        """Warn when the REST budget is being consumed faster than it resets.

        A poller that quietly runs out of quota stops seeing queued jobs and
        would scale scopes down mid-work, so this must be visible.
        """
        remaining, limit = self.poller.budget()
        if limit and remaining < limit * 0.15:
            log.warn(f"GitHub API budget low: {remaining}/{limit} remaining — "
                     f"consider raising poll_interval")

    def _log_plan(self, plan: planner.Plan, views: list[planner.ScopeView]) -> None:
        busy_total = sum(len(v.busy_units) for v in views)
        running_total = sum(v.running for v in views)
        log.info(
            f"runners up={running_total} busy={busy_total} "
            f"want={sum(plan.want.values())} actions={len(plan.actions)}"
        )
        for scope_name, note in sorted(plan.notes.items()):
            if scope_name.startswith("_"):
                log.warn(note)
            else:
                log.debug(f"  {scope_name}: {note}")

        # A polling scope is stuck at hold-forever and will never scale up, so
        # this cannot stay at debug. Deduplicate because it repeats every poll.
        for view in views:
            if not view.poll_error:
                self._poll_warned.pop(view.scope.name, None)
                continue
            if self._poll_warned.get(view.scope.name) == view.poll_error:
                continue
            self._poll_warned[view.scope.name] = view.poll_error
            log.warn(f"scope {view.scope.name} cannot see its queue and will not "
                     f"scale: {view.poll_error}")
        for action in plan.actions:
            log.info(f"  {action}")

    def _apply(self, plan: planner.Plan) -> None:
        # Stops first: frees memory and slots before starts need them.
        for action in plan.stops:
            if self._stop:
                log.info("stop requested; aborting remaining apply actions")
                return
            if units.is_busy(action.unit):
                log.info(f"skip stop {action.unit}: became busy before apply")
                continue
            if units.stop(action.unit):
                self.state.forget_started(action.unit)
            else:
                log.error(f"failed to stop {action.unit}")

        for action in plan.starts:
            if self._stop:
                log.info("stop requested; aborting remaining start actions")
                return
            if not units.start(action.unit):
                continue
            self.state.mark_started(action.unit)
            if not units.wait_ready(action.unit, self.cfg.start_timeout_seconds,
                                    cancelled=lambda: self._stop):
                if self._stop:
                    log.info(f"{action.unit} readiness wait interrupted by stop request")
                    return
                log.warn(f"{action.unit} did not report ready in "
                         f"{self.cfg.start_timeout_seconds}s")


def build_poller(config: Config, token: str | None = None) -> Poller:
    from . import token as token_mod

    try:
        tok = token or token_mod.resolve()
    except token_mod.TokenError as exc:
        raise GitHubError(str(exc)) from None
    return Poller(tok, api_base=config.api_base,
                  cache_ttl=max(5.0, config.poll_interval / 2))
