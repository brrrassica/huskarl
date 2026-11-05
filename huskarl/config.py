"""Configuration loading for huskarl.

TOML via stdlib tomllib (Python >= 3.11) so the daemon needs zero pip packages.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from typing import Any

DEFAULT_CONFIG_PATHS = (
    "/etc/huskarl/huskarl.toml",
    os.path.expanduser("~/.config/huskarl/huskarl.toml"),
)

VALID_KINDS = ("org", "repo")
VALID_LOG_LEVELS = ("debug", "info", "warn", "error")


class ConfigError(Exception):
    """Raised when the configuration is missing or invalid."""


@dataclass(frozen=True)
class Scope:
    """One runner scope and the exact systemd units serving it.

    `watch_repos` is what huskarl polls on GitHub. For a repo scope it is
    exactly (repo,). For an org scope it is the explicit repo list, because
    the org-level runs endpoint needs org read scope and silently under-reports
    otherwise — an explicit list fails loudly instead.
    """

    name: str
    repo: str
    kind: str
    runner_units: tuple[str, ...]
    watch_repos: tuple[str, ...]

    @property
    def total_runners(self) -> int:
        return len(self.runner_units)


@dataclass(frozen=True)
class Config:
    poll_interval: int = 20
    idle_per_scope: int = 1
    warm_per_active_scope: int = 3
    global_max_busy: int = 8
    mem_guard_mib: int = 4096
    drain_grace_seconds: int = 120
    idle_stop_grace_seconds: int = 45
    start_settle_seconds: int = 20
    start_timeout_seconds: int = 90
    log_level: str = "info"
    state_file: str = "/var/lib/huskarl/state.json"
    api_base: str = "https://api.github.com"
    scopes: tuple[Scope, ...] = field(default_factory=tuple)

    def scope_by_name(self, name: str) -> Scope:
        for s in self.scopes:
            if s.name == name:
                return s
        raise KeyError(name)


def _int(raw: dict[str, Any], key: str, default: int, minimum: int) -> int:
    val = raw.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{key} must be an integer, got {val!r}")
    if val < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {val}")
    return val


def _repo_ok(value: Any, label: str) -> str:
    if not isinstance(value, str) or value.count("/") != 1 or value.startswith("/"):
        raise ConfigError(f"{label}: expected 'owner/name', got {value!r}")
    return value


def load(path: str | None = None) -> Config:
    """Load and validate configuration. Raises ConfigError on any problem."""
    if path is None:
        for candidate in DEFAULT_CONFIG_PATHS:
            if os.path.exists(candidate):
                path = candidate
                break
        else:
            raise ConfigError(
                "no config found; looked in: " + ", ".join(DEFAULT_CONFIG_PATHS)
            )

    try:
        with open(path, "rb") as fh:
            doc = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"config not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc

    raw = doc.get("huskarl")
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: missing [huskarl] table")

    scopes_raw = doc.get("scope")
    if not isinstance(scopes_raw, list) or not scopes_raw:
        raise ConfigError(f"{path}: no [[scope]] entries defined")

    scopes: list[Scope] = []
    seen_names: set[str] = set()
    seen_units: set[str] = set()

    for idx, entry in enumerate(scopes_raw, start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"scope #{idx} is not a table")
        for required in ("name", "repo", "kind", "runner_units"):
            if required not in entry:
                raise ConfigError(f"scope #{idx} missing '{required}'")

        name = entry["name"]
        if not isinstance(name, str) or not name:
            raise ConfigError(f"scope #{idx}: name must be a non-empty string")
        kind = entry["kind"]
        if kind not in VALID_KINDS:
            raise ConfigError(f"scope {name}: kind must be one of {VALID_KINDS}")
        repo = _repo_ok(entry["repo"], f"scope {name} repo")

        units_raw = entry["runner_units"]
        if not isinstance(units_raw, list) or not units_raw:
            raise ConfigError(f"scope {name}: runner_units must be a non-empty list")

        if name in seen_names:
            raise ConfigError(f"duplicate scope name: {name}")
        seen_names.add(name)

        units: list[str] = []
        for unit in units_raw:
            if not isinstance(unit, str) or not unit.endswith(".service"):
                raise ConfigError(f"scope {name}: bad unit {unit!r} (must end .service)")
            if unit in seen_units:
                raise ConfigError(f"unit {unit} assigned to more than one scope")
            seen_units.add(unit)
            units.append(unit)

        watch_raw = entry.get("watch_repos")
        if watch_raw is None:
            watch = (repo,)
        else:
            if not isinstance(watch_raw, list) or not watch_raw:
                raise ConfigError(f"scope {name}: watch_repos must be a non-empty list")
            watch = tuple(_repo_ok(r, f"scope {name} watch_repos") for r in watch_raw)

        scopes.append(
            Scope(
                name=name,
                repo=repo,
                kind=kind,
                runner_units=tuple(units),
                watch_repos=watch,
            )
        )

    cfg = Config(
        poll_interval=_int(raw, "poll_interval", 20, 1),
        idle_per_scope=_int(raw, "idle_per_scope", 1, 0),
        warm_per_active_scope=_int(raw, "warm_per_active_scope", 3, 1),
        global_max_busy=_int(raw, "global_max_busy", 8, 1),
        mem_guard_mib=_int(raw, "mem_guard_mib", 4096, 0),
        drain_grace_seconds=_int(raw, "drain_grace_seconds", 120, 0),
        idle_stop_grace_seconds=_int(raw, "idle_stop_grace_seconds", 45, 0),
        start_settle_seconds=_int(raw, "start_settle_seconds", 20, 0),
        start_timeout_seconds=_int(raw, "start_timeout_seconds", 90, 5),
        log_level=str(raw.get("log_level", "info")).lower(),
        state_file=str(raw.get("state_file", "/var/lib/huskarl/state.json")),
        api_base=str(raw.get("api_base", "https://api.github.com")).rstrip("/"),
        scopes=tuple(scopes),
    )

    if cfg.log_level not in VALID_LOG_LEVELS:
        raise ConfigError(f"log_level must be one of {VALID_LOG_LEVELS}")
    if cfg.idle_per_scope > cfg.warm_per_active_scope:
        raise ConfigError("idle_per_scope cannot exceed warm_per_active_scope")
    if cfg.global_max_busy < cfg.warm_per_active_scope:
        raise ConfigError(
            "global_max_busy must be >= warm_per_active_scope, else one active "
            "scope can never reach its per-scope warm target"
        )

    return cfg
