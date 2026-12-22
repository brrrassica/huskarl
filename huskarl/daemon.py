"""The reconciler loop."""

from __future__ import annotations

import concurrent.futures
import os
import queue
import signal
import threading
import time
from dataclasses import dataclass, field

from . import config as config_mod
from . import log, mem, planner, units
from .config import Config
from .github import GitHubError, Poller
from .state import State

# Two cadences on purpose. The web UI and the systemd side of a reconcile pass
# are cheap, so they refresh every few seconds. GitHub's REST budget is finite
# and the queue only changes when jobs arrive, so API polling follows the
# configured ``poll_interval`` (and runner disk scans ride the same cadence).
UI_TICK_SECONDS = 5.0


@dataclass
class Command:
    """A mutation requested by the web UI, executed by the reconcile loop."""

    kind: str
    params: dict = field(default_factory=dict)
    future: concurrent.futures.Future = field(
        default_factory=concurrent.futures.Future)


class Daemon:
    def __init__(self, config: Config, poller: Poller, dry_run: bool = False,
                 web: bool | None = None, config_path: str | None = None) -> None:
        self.cfg = config
        self.poller = poller
        self.dry_run = dry_run
        self.state = State(config.state_file)
        self._stop = False
        self._poll_warned: dict[str, str] = {}
        self._web_enabled = config.web.enabled if web is None else web
        self._web_server = None
        self._snapshot_lock = threading.Lock()
        self._last_tick: dict | None = None
        self._config_path = config_path
        self._commands: queue.Queue[Command] = queue.Queue()
        self._overrides: dict[str, dict] = {}
        self._reload_requested = False
        self._jobs = None
        self._runner_ops = None
        # GitHub polling cache: monotonic timestamp of the last poll and the
        # (queued, in_progress, error) it produced per scope. Zero forces a
        # poll on the first pass.
        self._github_polled_at = 0.0
        self._poll_cache: dict[str, tuple[int, int, str]] = {}
        # Runner disk usage is a du-walk, so it rides the GitHub poll cadence
        # (poll_interval) instead of the 5 s UI tick; RAM is cheap and sampled
        # per tick.
        self._runner_disk_mib = 0
        self._runner_disk_at = 0.0
        # Journal throttles: the UI tick is 5 s, so unchanged plans and a
        # persistently low budget must not log on every pass.
        self._last_plan_summary: tuple[int, int, int, int] | None = None
        self._last_plan_log_at = 0.0
        # Seed the CPU sampler so the first reconcile pass already has a delta.
        mem.cpu_usage_pct()

        # Validate the config against reality once at startup. A typo here
        # would otherwise leave a scope permanently under-provisioned.
        installed = set(units.list_runner_units())
        self._installed_units = installed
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

    def request_reload(self, *_args: object) -> None:
        log.info("config reload requested")
        self._reload_requested = True

    def run_forever(self) -> int:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGHUP, self.request_reload)
        self.state.load()
        self.start_web()
        log.info(
            f"huskarl starting — {len(self.cfg.scopes)} scopes, "
            f"{sum(s.total_runners for s in self.cfg.scopes)} runners, "
            f"github poll={self.cfg.poll_interval}s "
            f"tick={UI_TICK_SECONDS:.0f}s dry_run={self.dry_run}"
        )
        failures = 0
        try:
            while not self._stop:
                if self._reload_requested:
                    self._reload_requested = False
                    result = self.reload_config()
                    log.info(f"config reload: {result}")
                self._drain_commands()
                try:
                    self.tick()
                    failures = 0
                except Exception as exc:  # never die on a transient fault
                    failures += 1
                    backoff = min(300, 10 * failures)
                    log.error(f"tick failed ({exc}); retrying in {backoff}s")
                    self._sleep(backoff)
                    continue
                self._sleep(UI_TICK_SECONDS)
        finally:
            self.stop_web()
        if not self.dry_run:
            self.state.save()
        log.info("huskarl stopped")
        return 0

    # -- embedded web UI ----------------------------------------------------
    def start_web(self) -> None:
        if not self._web_enabled or self._web_server is not None:
            return
        from .web.jobs import JobRegistry
        from .web.provision import RunnerOps
        from .web.server import WebServer

        self._jobs = JobRegistry()
        self._runner_ops = RunnerOps(
            get_config=lambda: self.cfg,
            config_path=self._config_path,
            control=self.submit_command,
            jobs=self._jobs,
        )
        server = WebServer(self.cfg, snapshot=self.web_snapshot,
                           control=self.submit_command,
                           get_config=lambda: self.cfg,
                           jobs=self._jobs, runner_ops=self._runner_ops,
                           config_path=self._config_path,
                           budget_refresh=self.refresh_budget)
        addrs = server.start()
        self._web_server = server
        if addrs:
            log.info("web UI listening on " + ", ".join(
                f"{server.scheme}://{addr}:{port}" for addr, port in addrs))

    def stop_web(self) -> None:
        server, self._web_server = self._web_server, None
        if server is not None:
            server.stop()
            log.info("web UI stopped")
        jobs, self._jobs = self._jobs, None
        if jobs is not None:
            jobs.shutdown()
        self._runner_ops = None

    def web_snapshot(self) -> dict:
        """Read-only view of the governor for the web API.

        Everything under ``last_tick`` comes from the most recent reconcile
        pass, so serving it costs no GitHub requests and cannot race the loop.
        """
        with self._snapshot_lock:
            last_tick = self._last_tick
            overrides = {name: dict(entry)
                         for name, entry in self._overrides.items()}
        return {
            "dry_run": self.dry_run,
            "overrides": overrides,
            "poll_interval": self.cfg.poll_interval,
            "github_poll_interval": self.cfg.poll_interval,
            "ui_tick_interval": UI_TICK_SECONDS,
            "global_max_busy": self.cfg.global_max_busy,
            "idle_per_scope": self.cfg.idle_per_scope,
            "warm_per_active_scope": self.cfg.warm_per_active_scope,
            "drain_grace_seconds": self.cfg.drain_grace_seconds,
            "start_settle_seconds": self.cfg.start_settle_seconds,
            "installed_units": sorted(self._installed_units),
            "scopes": [
                {
                    "name": s.name,
                    "kind": s.kind,
                    "repo": s.repo,
                    "runner_units": list(s.runner_units),
                    "watch_repos": list(s.watch_repos),
                }
                for s in self.cfg.scopes
            ],
            "last_tick": last_tick,
        }

    def refresh_budget(self) -> dict:
        """Force a live GitHub rate-limit readout and publish it.

        Runs the request in the caller's thread and returns only after GitHub
        has answered, then writes the result into the current snapshot under
        the lock. The UI can therefore display the returned value without
        racing the reconcile loop.
        """
        remaining, limit = self.poller.refresh_budget()
        with self._snapshot_lock:
            if self._last_tick is not None:
                self._last_tick["budget"] = {"remaining": remaining,
                                             "limit": limit}
                at = self._last_tick.get("at")
            else:
                at = None
        return {"remaining": remaining, "limit": limit, "at": at}

    def _record_tick(self, now: float, views: list[planner.ScopeView],
                     plan: planner.Plan, mem_available: int) -> None:
        remaining, limit = self.poller.budget()
        disk = mem.disk_usage()
        runner = mem.runner_process_usage()
        thermals = mem.thermal_summary()
        if now - self._runner_disk_at >= self.cfg.poll_interval:
            # Imported here: the web stack stays optional for the daemon,
            # but the runner-name parsing must agree with provisioning.
            from .web.provision import runner_name_from_unit
            all_units = [u for s in self.cfg.scopes for u in s.runner_units]
            workdirs = units.unit_workdirs(all_units)
            roots = []
            for scope in self.cfg.scopes:
                for unit in scope.runner_units:
                    name = runner_name_from_unit(unit, scope)
                    roots.append(workdirs.get(unit) or os.path.join(
                        self.cfg.web.runner_root, scope.name, name))
            self._runner_disk_mib = mem.tree_usage_mib(roots)
            self._runner_disk_at = now
        snapshot = {
            "at": time.time(),
            "mono": now,
            "mem_available_mib": mem_available,
            "mem_total_mib": mem.total_mib(),
            "swap_free_pct": mem.swap_free_pct(),
            "cpu_usage_pct": mem.cpu_usage_pct(),
            "disk_mount": disk["mount"],
            "disk_total_mib": disk["total_mib"],
            "disk_available_mib": disk["available_mib"],
            "disk_free_pct": disk["free_pct"],
            "runner_rss_mib": runner["rss_mib"],
            "runner_processes": runner["processes"],
            "runner_disk_mib": self._runner_disk_mib,
            "thermals": thermals,
            "budget": {"remaining": remaining, "limit": limit},
            "plan": {
                "actions": [
                    {"verb": a.verb, "unit": a.unit, "scope": a.scope}
                    for a in plan.actions
                ],
                "want": dict(plan.want),
                "notes": dict(plan.notes),
            },
            "scopes": [self._scope_snapshot(view, now) for view in views],
        }
        with self._snapshot_lock:
            self._last_tick = snapshot

    @staticmethod
    def _scope_snapshot(view: planner.ScopeView, now: float) -> dict:
        running = set(view.running_units)
        quiet_for = (now - view.quiet_since) if view.quiet_since is not None else None
        return {
            "name": view.scope.name,
            "kind": view.scope.kind,
            "repo": view.scope.repo,
            "label": view.scope.label,
            "total_runners": view.scope.total_runners,
            "running": len(running),
            "busy": len(view.busy_units),
            "queued": view.queued,
            "in_progress": view.in_progress,
            "poll_error": view.poll_error,
            "quiet_for": quiet_for,
            "recent_starts": sorted(view.recent_starts),
            "paused": view.paused,
            "pinned_target": view.pinned_target,
            "units": [
                {
                    "unit": unit,
                    "state": list(view.states.get(unit, ("unknown", "unknown"))),
                    "running": unit in running,
                    "busy": unit in view.busy_units,
                }
                for unit in view.scope.runner_units
            ],
        }

    # -- operator control ---------------------------------------------------
    def submit_command(self, kind: str, **params) -> concurrent.futures.Future:
        """Queue a mutation for the reconcile loop; returns its future."""
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._commands.put(Command(kind=kind, params=params, future=future))
        return future

    def _drain_commands(self) -> None:
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            if cmd.future.cancelled():
                continue
            try:
                result = self._execute(cmd.kind, cmd.params)
            except Exception as exc:  # report to the caller, keep the loop alive
                cmd.future.set_exception(exc)
            else:
                cmd.future.set_result(result)

    def _execute(self, kind: str, params: dict):
        if kind in ("start_unit", "stop_unit", "enable_unit", "disable_unit"):
            return self._unit_command(kind, params)
        if kind == "daemon_reload":
            return {"ok": units.daemon_reload()}
        if kind == "reload_config":
            return self.reload_config()
        if kind in ("pause_scope", "resume_scope", "unpin_scope", "drain_scope",
                    "set_scope_target"):
            return self._scope_command(kind, params)
        raise ValueError(f"unknown command: {kind}")

    def _unit_command(self, kind: str, params: dict) -> dict:
        unit = params.get("unit")
        known = {u for scope in self.cfg.scopes for u in scope.runner_units}
        if unit not in known:
            raise ValueError(f"unknown runner unit: {unit!r}")
        if kind == "start_unit":
            return {"ok": units.start(unit), "unit": unit}
        if kind == "stop_unit":
            # The same fail-closed busy guard the planner relies on: a manual
            # stop must never kill a running job.
            if units.is_busy(unit):
                return {"ok": False, "unit": unit,
                        "error": "unit is busy; refusing to stop"}
            return {"ok": units.stop(unit), "unit": unit}
        if kind == "enable_unit":
            return {"ok": units.enable(unit), "unit": unit}
        return {"ok": units.disable(unit), "unit": unit}

    def _scope_command(self, kind: str, params: dict) -> dict:
        name = params.get("scope")
        try:
            scope = self.cfg.scope_by_name(name)
        except KeyError:
            raise ValueError(f"unknown scope: {name!r}") from None
        if kind == "pause_scope":
            entry = self._set_override(name, paused=True)
        elif kind == "resume_scope":
            entry = self._set_override(name, paused=None, pin=None)
        elif kind == "unpin_scope":
            entry = self._set_override(name, pin=None)
        elif kind == "drain_scope":
            entry = self._set_override(name, pin=planner.floor_for(self.cfg, scope))
        else:
            target = params.get("target")
            if isinstance(target, bool) or not isinstance(target, int):
                raise ValueError("target must be an integer")
            if not 0 <= target <= scope.total_runners:
                raise ValueError(
                    f"target must be between 0 and {scope.total_runners}")
            entry = self._set_override(name, pin=target)
        return {"ok": True, "scope": name, "override": entry}

    def _set_override(self, scope: str, **changes) -> dict:
        with self._snapshot_lock:
            entry = dict(self._overrides.get(scope, {}))
            for key, value in changes.items():
                if value is None:
                    entry.pop(key, None)
                else:
                    entry[key] = value
            if entry:
                self._overrides[scope] = entry
            else:
                self._overrides.pop(scope, None)
            return dict(entry)

    def reload_config(self) -> dict:
        """Re-read huskarl.toml and swap it in. Returns a result dict."""
        try:
            new_cfg = config_mod.load(self._config_path)
        except config_mod.ConfigError as exc:
            return {"ok": False, "error": str(exc)}
        if new_cfg.state_file != self.cfg.state_file:
            return {"ok": False,
                    "error": "state_file cannot change at runtime; restart required"}
        with self._snapshot_lock:
            self.cfg = new_cfg
            valid = {scope.name for scope in new_cfg.scopes}
            self._overrides = {name: entry
                               for name, entry in self._overrides.items()
                               if name in valid}
        # A reload may change poll_interval or the scope list, so forget the
        # poll and disk-scan throttles and cached counts: the next pass must
        # observe fresh data.
        self._github_polled_at = 0.0
        self._poll_cache.clear()
        self._runner_disk_at = 0.0
        self._installed_units = set(units.list_runner_units())
        return {"ok": True, "scopes": len(new_cfg.scopes),
                "note": "bind/port changes take effect after restart"}

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self._stop and time.monotonic() < deadline:
            self._drain_commands()
            if self._stop:
                return
            time.sleep(min(1.0, deadline - time.monotonic()))

    # -- one reconcile pass ------------------------------------------------
    def tick(self, apply: bool | None = None) -> planner.Plan:
        do_apply = (not self.dry_run) if apply is None else apply
        now = time.monotonic()
        with self._snapshot_lock:
            overrides = {name: dict(entry)
                         for name, entry in self._overrides.items()}

        all_units = [u for s in self.cfg.scopes for u in s.runner_units]
        states = units.unit_states(all_units)

        # Units started recently must not be reaped: stopping a runner seconds
        # after starting it guarantees it never serves a job and makes the
        # scope flap between target and floor.
        settled = self.state.recently_started(self.cfg.start_settle_seconds)

        # GitHub is polled at most once per configured poll_interval; the
        # passes in between reconcile against the cached counts so the UI
        # stays fresh without spending REST quota.
        poll_github = now - self._github_polled_at >= self.cfg.poll_interval

        views: list[planner.ScopeView] = []
        for scope in self.cfg.scopes:
            running = [u for u in scope.runner_units
                       if units.is_ready(states.get(u, ("unknown", "unknown")))]
            busy = frozenset(u for u in running if units.is_busy(u))

            queued, running_jobs, err = self._scope_counts(scope, poll_github)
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

            override = overrides.get(scope.name, {})
            views.append(planner.ScopeView(
                scope=scope,
                states={u: states.get(u, ("unknown", "unknown")) for u in scope.runner_units},
                busy_units=busy,
                queued=queued,
                in_progress=running_jobs,
                poll_error=err,
                quiet_since=self.state.quiet_since(scope.name),
                recent_starts=frozenset(u for u in scope.runner_units if u in settled),
                paused=bool(override.get("paused")),
                pinned_target=override.get("pin"),
            ))

        if poll_github:
            self._github_polled_at = time.monotonic()

        mem_available = mem.available_mib()
        plan = planner.plan(self.cfg, views, now, mem_available)
        self._log_plan(plan, views)
        if poll_github:
            # The cached headers only move when GitHub answers, so checking on
            # the 5 s UI tick would just repeat the same warning.
            self._check_budget()
        self._record_tick(now, views, plan, mem_available)

        try:
            if do_apply and not plan.empty:
                self._apply(plan)
        finally:
            # Persisting every 5 s would fsync the state file 12 times a minute
            # for no new data; poll ticks and applied actions are what change it.
            if do_apply and (poll_github or plan.actions):
                self.state.save()
        return plan

    def _scope_counts(self, scope, poll: bool) -> tuple[int, int, str]:
        """Cached GitHub (queued, in_progress, error) for one scope.

        A fresh poll replaces the cache entry; otherwise the previous result is
        reused so a 5-second reconcile pass does not become a GitHub request.
        """
        if not poll:
            cached = self._poll_cache.get(scope.name)
            if cached is not None:
                return cached
        counts = self.poller.snapshot(scope)
        self._poll_cache[scope.name] = counts
        return counts

    def _check_budget(self) -> None:
        """Warn when the REST budget is being consumed faster than it resets.

        A poller that quietly runs out of quota stops seeing queued jobs and
        would scale scopes down mid-work, so this must be visible.
        """
        remaining, limit = self.poller.budget()
        if limit and remaining < limit * 0.15:
            log.warn(f"GitHub API budget low: {remaining}/{limit} remaining — "
                     f"API polling is capped at {self.cfg.poll_interval}s")

    def _log_plan(self, plan: planner.Plan, views: list[planner.ScopeView]) -> None:
        busy_total = sum(len(v.busy_units) for v in views)
        running_total = sum(v.running for v in views)
        summary = (running_total, busy_total, sum(plan.want.values()),
                   len(plan.actions))
        now = time.monotonic()
        # Log on change or action, otherwise once per GitHub poll: an unchanged
        # plan repeats every 5 s and would flood the journal.
        if (plan.actions or summary != self._last_plan_summary
                or now - self._last_plan_log_at >= self.cfg.poll_interval):
            log.info(
                f"runners up={running_total} busy={busy_total} "
                f"want={summary[2]} actions={summary[3]}"
            )
            self._last_plan_summary = summary
            self._last_plan_log_at = now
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
