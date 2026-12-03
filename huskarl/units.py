"""systemd + /proc inspection and control of runner units.

Busy detection needs no hooks: the GitHub runner's process tree is
    runsvc.sh -> Runner.Listener -> Runner.Worker
and a Runner.Worker child exists exactly while a job executes. Reading
/proc/<pid>/task/<tid>/children as root works regardless of unit uid.
"""

from __future__ import annotations

import subprocess
import time

from . import log

UNIT_PREFIX = "actions.runner."
UNIT_SUFFIX = ".service"

# ActiveState/SubState pairs that mean the listener can accept a job.
_READY_SUBSTATES = frozenset({"running"})


def _run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          check=False)


def list_runner_units() -> list[str]:
    """Every runner unit systemd knows about, active or not."""
    names: set[str] = set()
    calls = [
        (["systemctl", "list-unit-files", "--no-pager", "--plain",
          "--no-legend", f"{UNIT_PREFIX}*{UNIT_SUFFIX}"], 30),
        (["systemctl", "list-units", "--all", "--no-pager", "--plain",
          "--no-legend", "--type=service",
          f"{UNIT_PREFIX}*{UNIT_SUFFIX}"], 30),
    ]
    for argv, timeout in calls:
        try:
            cp = _run(argv, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            # Fail closed with whatever the previous calls gathered: a hung
            # or missing systemctl must not crash the daemon tick.
            log.warn(f"systemctl {argv[1]} failed: {exc}")
            break
        for line in cp.stdout.splitlines():
            parts = line.split()
            if parts and parts[0].startswith(UNIT_PREFIX) and parts[0].endswith(UNIT_SUFFIX):
                names.add(parts[0])
    return sorted(names)


def unit_states(units: list[str]) -> dict[str, tuple[str, str]]:
    """unit -> (ActiveState, SubState) in one systemctl call."""
    if not units:
        return {}
    try:
        cp = _run(["systemctl", "show", *units,
                   "--property=Id,ActiveState,SubState", "--no-pager"], timeout=40)
    except (subprocess.TimeoutExpired, OSError) as exc:
        # Fail closed: missing entries fall back to ("unknown", "unknown")
        # via the setdefault below, so callers see unknown instead of crash.
        log.warn(f"systemctl show failed: {exc}")
        return {}
    states: dict[str, tuple[str, str]] = {}
    cur: dict[str, str] = {}
    for line in cp.stdout.splitlines():
        line = line.strip()
        if not line:
            if cur.get("Id"):
                states[cur["Id"]] = (cur.get("ActiveState", "unknown"),
                                     cur.get("SubState", "unknown"))
            cur = {}
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            cur[k] = v
    if cur.get("Id"):
        states[cur["Id"]] = (cur.get("ActiveState", "unknown"),
                             cur.get("SubState", "unknown"))
    for unit in units:
        states.setdefault(unit, ("unknown", "unknown"))
    return states


def is_ready(state: tuple[str, str]) -> bool:
    return state[0] == "active" and state[1] in _READY_SUBSTATES


class MainPIDUnknown(RuntimeError):
    """A MainPID probe failed; the caller must not assume the unit is idle."""


def main_pid(unit: str) -> int:
    """Return the unit MainPID, or 0 when systemd reports no main process.

    Raises MainPIDUnknown when the probe itself fails so callers can fail
    closed instead of mistaking an indeterminate result for "idle".
    """
    try:
        cp = _run(["systemctl", "show", unit, "-p", "MainPID", "--value"], timeout=20)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MainPIDUnknown(f"{unit}: MainPID probe failed: {exc}") from exc
    if cp.returncode != 0:
        msg = cp.stderr.strip() or cp.stdout.strip() or f"rc={cp.returncode}"
        raise MainPIDUnknown(f"{unit}: MainPID probe failed: {msg}")
    raw = cp.stdout.strip()
    if not raw:
        raise MainPIDUnknown(f"{unit}: MainPID probe returned empty output")
    try:
        return int(raw)
    except ValueError as exc:
        raise MainPIDUnknown(f"{unit}: MainPID probe returned {raw!r}") from exc


def _children(pid: int) -> list[int]:
    kids: list[int] = []
    try:
        tids = __import__("os").listdir(f"/proc/{pid}/task")
    except OSError:
        return kids
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/children", encoding="utf-8") as fh:
                for tok in fh.read().split():
                    kids.append(int(tok))
        except (OSError, ValueError):
            continue
    return kids


def _comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _descendants(root: int, max_depth: int = 8) -> list[int]:
    """All descendants of `root`, breadth-first, depth-capped.

    The depth cap only guards against a pathological /proc cycle; it is not a
    statement about the real tree shape.
    """
    seen: list[int] = []
    frontier = _children(root)
    depth = 0
    while frontier and depth < max_depth:
        seen.extend(frontier)
        nxt: list[int] = []
        for pid in frontier:
            nxt.extend(_children(pid))
        frontier = nxt
        depth += 1
    return seen


def worker_pids(main_pid_value: int) -> tuple[int, ...]:
    """Runner.Worker PIDs anywhere under a unit's MainPID (empty when idle).

    Do NOT assume a fixed depth. Observed shapes on this fleet:
        runsvc.sh -> RunnerService.js -> Runner.Listener -> Runner.Worker
    (three levels) while some units run the listener directly off runsvc.sh
    (two levels). Walking the whole subtree is the only correct rule, and this
    function is load-bearing: the planner never stops a unit it believes is
    busy, so a missed Worker means killing a job mid-run.
    """
    if main_pid_value <= 0:
        return ()
    return tuple(pid for pid in _descendants(main_pid_value)
                 if "Runner.Worker" in _comm(pid))


def is_busy(unit: str) -> bool:
    try:
        return bool(worker_pids(main_pid(unit)))
    except MainPIDUnknown as exc:
        log.warn(f"{exc}; treating as busy to avoid stopping a live job")
        return True


def start(unit: str, timeout: float = 90.0) -> bool:
    log.info(f"start {unit}")
    try:
        cp = _run(["systemctl", "start", unit], timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.error(f"start {unit} failed: {exc}")
        return False
    if cp.returncode != 0:
        log.error(f"start {unit} failed: {cp.stderr.strip() or cp.stdout.strip()}")
        return False
    return True


def stop(unit: str, timeout: float = 120.0) -> bool:
    log.info(f"stop {unit}")
    try:
        cp = _run(["systemctl", "stop", unit], timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.error(f"stop {unit} failed: {exc}")
        return False
    if cp.returncode != 0:
        log.error(f"stop {unit} failed: {cp.stderr.strip() or cp.stdout.strip()}")
        return False
    return True


def wait_ready(unit: str, timeout: float) -> bool:
    """Wait until the unit is active and its listener process is up."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = unit_states([unit]).get(unit, ("unknown", "unknown"))
        if is_ready(state):
            return True
        time.sleep(0.5)
    return is_ready(unit_states([unit]).get(unit, ("unknown", "unknown")))


def disable(unit: str) -> bool:
    """Prevent autostart at boot so only huskarl brings runners up.

    `disable` does not prevent a unit from starting if something pulls it in
    as a dependency; it only removes enablement symlinks.
    """
    try:
        cp = _run(["systemctl", "disable", unit], timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warn(f"disable {unit} failed: {exc}")
        return False
    if cp.returncode != 0:
        log.warn(f"disable {unit} failed: {cp.stderr.strip()}")
        return False
    return True
