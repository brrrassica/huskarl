"""Host memory and CPU probes."""

from __future__ import annotations

_cpu_last: tuple[int, int] | None = None


def meminfo() -> dict[str, int]:
    vals: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts:
                    try:
                        vals[key] = int(parts[0])
                    except ValueError:
                        pass
    except OSError:
        pass
    return vals


def available_mib() -> int:
    """MemAvailable in MiB; a large sentinel when unknown (fail-open)."""
    val = meminfo().get("MemAvailable")
    return val // 1024 if val is not None else 1 << 20


def swap_free_pct() -> float | None:
    vals = meminfo()
    total, free = vals.get("SwapTotal"), vals.get("SwapFree")
    if not total or free is None:
        return None
    return free / total * 100.0


def _cpu_times() -> tuple[int, int] | None:
    """(total jiffies, idle jiffies) from /proc/stat, or None if unreadable."""
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            line = fh.readline()
    except OSError:
        return None
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        vals = [int(p) for p in parts[1:]]
    except ValueError:
        return None
    if len(vals) < 4:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
    return sum(vals), idle


def cpu_usage_pct() -> float | None:
    """Host-wide CPU utilisation since the previous call (None on first call).

    Callers sample it once per reconcile pass, so the returned value covers
    the interval since the last sample.
    """
    global _cpu_last
    current = _cpu_times()
    if current is None:
        return None
    previous, _cpu_last = _cpu_last, current
    if previous is None:
        return None
    total = current[0] - previous[0]
    idle = current[1] - previous[1]
    if total <= 0:
        return None
    return round(max(0.0, min(100.0, (total - idle) / total * 100.0)), 1)
