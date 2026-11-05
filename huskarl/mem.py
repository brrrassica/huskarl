"""Host memory probe."""

from __future__ import annotations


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
