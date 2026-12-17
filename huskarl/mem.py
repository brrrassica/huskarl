"""Host memory, disk, CPU and thermal probes."""

from __future__ import annotations

import os
import stat

_cpu_last: tuple[int, int] | None = None

# Sensor driver names (the kernel hwmon interface that lm-sensors reports).
# Only whole-package CPU sensors are used; per-core values are deliberately
# ignored so the tooltip shows one average temperature per physical CPU.
_CPU_DRIVERS = frozenset({
    "coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal",
    "fam15h_power",
})
# nvme exposes one hwmon per drive; drivetemp does the same for SATA disks.
_DISK_DRIVERS = frozenset({"nvme", "drivetemp"})
# DDR5 SPD hubs (spd5118) and older DIMM thermal sensors (jc42).
_RAM_DRIVERS = frozenset({"spd5118", "jc42"})


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _read_temp_c(path: str) -> float | None:
    """A single hwmon temp file in degrees Celsius, or None when unusable."""
    raw = _read_text(path)
    if not raw:
        return None
    try:
        # hwmon reports millidegrees Celsius.
        value = float(raw) / 1000.0
    except ValueError:
        return None
    # Zero and out-of-range readings are "no sensor" markers from some
    # drivers; treating them as real would put 0 C in the tooltip.
    if value <= 0.0 or value >= 150.0:
        return None
    return value


def _hwmon_temps(path: str) -> list[tuple[str, float]]:
    """(label, Celsius) for every readable temp input in one hwmon dir."""
    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return []
    temps: list[tuple[str, float]] = []
    for entry in entries:
        if not entry.startswith("temp") or not entry.endswith("_input"):
            continue
        index = entry[len("temp"):-len("_input")]
        if not index.isdigit():
            continue
        value = _read_temp_c(os.path.join(path, entry))
        if value is None:
            continue
        label = _read_text(os.path.join(path, f"temp{index}_label"))
        temps.append((label or f"temp{index}", value))
    return temps


def _cpu_package_temp(temps: list[tuple[str, float]]) -> float:
    """Whole-package temperature for one physical CPU.

    Intel coretemp exposes ``Package id N``; AMD k10temp/zenpower expose
    ``Tctl``/``Tdie``. Prefer the die reading, then the control reading, then
    average any package-level sensors. Only when a driver names nothing
    package-like does this fall back to every temp it exposes.
    """
    by_label = {label.lower(): value for label, value in temps}
    for preferred in ("tdie", "tctl"):
        if preferred in by_label:
            return by_label[preferred]
    packages = [value for label, value in temps if "package" in label.lower()]
    if packages:
        return sum(packages) / len(packages)
    return sum(value for _label, value in temps) / len(temps)


def _block_devices(block_root: str) -> list[tuple[str, str]]:
    """(name, real path) for whole block devices, excluding partitions."""
    try:
        entries = sorted(os.listdir(block_root))
    except OSError:
        return []
    devices: list[tuple[str, str]] = []
    for entry in entries:
        if os.path.exists(os.path.join(block_root, entry, "partition")):
            continue
        devices.append((entry, os.path.realpath(
            os.path.join(block_root, entry))))
    return devices


def _disk_name(hwmon_path: str, devices: list[tuple[str, str]]) -> str:
    """Block device name behind a disk hwmon, or "" when it cannot be mapped."""
    device = os.path.realpath(os.path.join(hwmon_path, "device"))
    prefix = device.rstrip("/") + "/"
    for name, real in devices:
        if real == device or real.startswith(prefix):
            return name
    return ""


def _looks_like_ram(temps: list[tuple[str, float]]) -> bool:
    for label, _value in temps:
        lowered = label.lower()
        if "dimm" in lowered or "dram" in lowered or lowered == "ram":
            return True
    return False


def thermal_summary(hwmon_root: str = "/sys/class/hwmon",
                    block_root: str = "/sys/class/block") -> dict:
    """CPU, disk and RAM temperatures from the sensors lm-sensors reports.

    Reads the kernel hwmon files directly, which is the same interface
    ``sensors`` prints. Returns one average package temperature per physical
    CPU, the hottest zone per disk, and one temperature per RAM module when
    the hardware exposes them. Every list is empty when no matching sensors
    exist, which lets callers keep their normal tooltips unchanged.
    """
    result: dict = {"cpu": [], "disks": [], "ram": []}
    try:
        entries = sorted(os.listdir(hwmon_root))
    except OSError:
        return result
    devices = _block_devices(block_root)
    for entry in entries:
        path = os.path.join(hwmon_root, entry)
        if not os.path.isdir(path):
            continue
        name = _read_text(os.path.join(path, "name")).lower()
        if not name:
            continue
        temps = _hwmon_temps(path)
        if not temps:
            continue
        if name in _CPU_DRIVERS:
            result["cpu"].append({
                "name": f"CPU {len(result['cpu'])}",
                "temp_c": round(_cpu_package_temp(temps), 1),
            })
        elif name in _DISK_DRIVERS:
            label = _disk_name(path, devices) or f"Disk {len(result['disks']) + 1}"
            result["disks"].append({
                "name": label,
                "temp_c": round(max(value for _label, value in temps), 1),
            })
        elif name in _RAM_DRIVERS or _looks_like_ram(temps):
            result["ram"].append({
                "name": f"DIMM {len(result['ram']) + 1}",
                "temp_c": round(max(value for _label, value in temps), 1),
            })
    return result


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
