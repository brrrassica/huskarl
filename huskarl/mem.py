"""Host memory, disk and CPU probes."""

from __future__ import annotations

import os
import stat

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


def total_mib() -> int:
    """MemTotal in MiB, or 0 when /proc/meminfo is unreadable."""
    val = meminfo().get("MemTotal")
    return val // 1024 if val is not None else 0


def swap_free_pct() -> float | None:
    vals = meminfo()
    total, free = vals.get("SwapTotal"), vals.get("SwapFree")
    if not total or free is None:
        return None
    return free / total * 100.0


def disk_usage() -> dict:
    """Free space on the partition holding /home, or / if /home is not separate.

    Only the root or home filesystem is reported: runners and state live under
    the home directory, so that is the space that actually matters here.
    Returns MiB figures plus the mount path, with zeros when unreadable.
    """
    target = "/"
    try:
        if os.stat("/home").st_dev != os.stat("/").st_dev:
            target = "/home"
    except OSError:
        pass
    try:
        st = os.statvfs(target)
    except OSError:
        return {"mount": target, "total_mib": 0, "available_mib": 0,
                "free_pct": None}
    total = st.f_blocks * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    mib = 1024 * 1024
    return {
        "mount": target,
        "total_mib": total // mib,
        "available_mib": avail // mib,
        "free_pct": round(avail / total * 100.0, 1) if total else None,
    }


def runner_process_usage(marker: str = "actions.runner.") -> dict:
    """RAM used by every process in a GitHub runner cgroup.

    Walks /proc once per call: any process whose cgroup path contains the
    runner unit marker counts, including the job's child processes, so the
    total is the whole runner footprint rather than just the listener.
    Returns MiB of resident memory and the number of processes seen.
    """
    rss_kib = 0
    processes = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return {"rss_mib": 0, "processes": 0}
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cgroup", encoding="utf-8") as fh:
                if marker not in fh.read():
                    continue
        except OSError:
            continue
        try:
            with open(f"/proc/{entry}/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        rss_kib += int(line.split()[1])
                        processes += 1
                        break
        except (OSError, ValueError, IndexError):
            continue
    return {"rss_mib": rss_kib // 1024, "processes": processes}


def tree_usage_mib(paths) -> int:
    """Disk space actually used by the files under ``paths``, in MiB.

    Uses allocated blocks (st_blocks) rather than apparent size, skips
    symlinks, and de-duplicates by inode so hard links are counted once.
    Unreadable entries are ignored: this is a display metric, never a
    scaling input.
    """
    total = 0
    seen_files: set[tuple[int, int]] = set()
    seen_roots: set[str] = set()
    for root in paths:
        try:
            root = os.path.realpath(root)
        except OSError:
            continue
        if root in seen_roots or not os.path.isdir(root):
            continue
        seen_roots.add(root)
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen_files:
                    continue
                seen_files.add(key)
                total += st.st_blocks * 512
    return total // (1024 * 1024)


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
