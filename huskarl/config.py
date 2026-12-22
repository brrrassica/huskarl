"""Configuration loading for huskarl.

TOML via stdlib tomllib (Python >= 3.11) so the daemon needs zero pip packages.
"""

from __future__ import annotations

import os
import tomllib
from urllib.parse import urlparse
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
    repo: str          # "" for org scopes, which serve many repos
    kind: str
    runner_units: tuple[str, ...]
    watch_repos: tuple[str, ...]

    @property
    def total_runners(self) -> int:
        return len(self.runner_units)

    @property
    def unit_scope(self) -> str:
        """Systemd unit-name scope, or "" when it cannot be inferred.

        A repo scope uses its slug with ``/`` replaced by ``-``; an org scope
        uses the owner shared by every watched repo.
        """
        if self.repo:
            return self.repo.replace("/", "-")
        owners = {repo.split("/", 1)[0]
                  for repo in self.watch_repos if "/" in repo}
        return next(iter(owners)) if len(owners) == 1 else ""

    @property
    def label(self) -> str:
        """Human-facing identity that survives an empty repo."""
        return self.repo or f"org:{self.name}"


@dataclass(frozen=True)
class Web:
    """Embedded web UI settings (see plans/web-ui-plan.md).

    The web server runs inside the daemon and is disabled by default. GitHub
    admin operations are delegated to the `gh` CLI; no token is stored here.
    """

    enabled: bool = False
    bind: tuple[str, ...] = ("127.0.0.1",)
    port: int = 6767
    token_file: str = "/etc/huskarl/web-token"
    api_key_file: str = "/etc/huskarl/api-keys.json"
    api_rate_limit: int = 120
    api_max_concurrent: int = 4
    tls_cert_file: str = ""
    tls_key_file: str = ""
    gh_host: str = "github.com"
    gh_account: str = ""
    gh_config_dir: str = ""
    runner_root: str = "/opt/actions-runner"
    runner_user: str = "github-runner"
    runner_version: str = ""
    audit_file: str = "/var/lib/huskarl/web-audit.jsonl"


@dataclass(frozen=True)
class Config:
    poll_interval: int = 20
    idle_per_scope: int = 1
    warm_per_active_scope: int = 3
    global_max_busy: int = 12
    mem_guard_mib: int = 4096
    drain_grace_seconds: int = 120
    start_settle_seconds: int = 20
    start_timeout_seconds: int = 90
    log_level: str = "info"
    state_file: str = "/var/lib/huskarl/state.json"
    api_base: str = "https://api.github.com"
    scopes: tuple[Scope, ...] = field(default_factory=tuple)
    web: Web = field(default_factory=Web)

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
    parts = value.split("/") if isinstance(value, str) else []
    owner, name = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", "")
    if not owner or not name:
        raise ConfigError(f"{label}: expected 'owner/name', got {value!r}")
    # Return the normalized value: a raw one would carry the surrounding
    # whitespace past validation into request URLs (repos/{repo}/actions/runs).
    return f"{owner}/{name}"


def _web(top: Any, nested: Any) -> Web:
    """Parse the optional [web] table (top-level or under [huskarl])."""
    if top is not None and nested is not None:
        raise ConfigError("define [web] or [huskarl.web], not both")
    raw = top if top is not None else nested
    if raw is None:
        return Web()
    if not isinstance(raw, dict):
        raise ConfigError("[web] must be a table")

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("web.enabled must be a boolean")

    bind_raw = raw.get("bind", ["127.0.0.1"])
    if (not isinstance(bind_raw, list) or not bind_raw
            or not all(isinstance(b, str) and b.strip() for b in bind_raw)):
        raise ConfigError("web.bind must be a non-empty list of addresses")

    port = _int(raw, "port", 6767, 1)
    if port > 65535:
        raise ConfigError(f"web.port must be <= 65535, got {port}")

    def text(key: str, default: str, *, allow_empty: bool = False) -> str:
        val = raw.get(key, default)
        if not isinstance(val, str) or (not allow_empty and not val.strip()):
            raise ConfigError(f"web.{key} must be a non-empty string")
        return val.strip()

    def path(key: str, default: str) -> str:
        return os.path.expanduser(text(key, default))

    gh_config_dir = text("gh_config_dir", "", allow_empty=True)
    if gh_config_dir:
        gh_config_dir = os.path.expanduser(gh_config_dir)

    tls_cert = text("tls_cert_file", "", allow_empty=True)
    tls_key = text("tls_key_file", "", allow_empty=True)
    if bool(tls_cert) != bool(tls_key):
        raise ConfigError(
            "web.tls_cert_file and web.tls_key_file must be set together")
    return Web(
        enabled=enabled,
        bind=tuple(b.strip() for b in bind_raw),
        port=port,
        token_file=path("token_file", "/etc/huskarl/web-token"),
        api_key_file=path("api_key_file", "/etc/huskarl/api-keys.json"),
        api_rate_limit=_int(raw, "api_rate_limit", 120, 1),
        api_max_concurrent=_int(raw, "api_max_concurrent", 4, 1),
        tls_cert_file=os.path.expanduser(tls_cert) if tls_cert else "",
        tls_key_file=os.path.expanduser(tls_key) if tls_key else "",
        gh_host=text("gh_host", "github.com"),
        gh_account=text("gh_account", "", allow_empty=True),
        gh_config_dir=gh_config_dir,
        runner_root=path("runner_root", "/opt/actions-runner"),
        runner_user=text("runner_user", "github-runner"),
        runner_version=text("runner_version", "", allow_empty=True),
        audit_file=path("audit_file", "/var/lib/huskarl/web-audit.jsonl"),
    )


def resolve_path(path: str | None = None) -> str:
    """The config file to use, expanding ~ and falling back to defaults."""
    if path is not None:
        return os.path.expanduser(path)
    for candidate in DEFAULT_CONFIG_PATHS:
        if os.path.exists(candidate):
            return candidate
    raise ConfigError(
        "no config found; looked in: " + ", ".join(DEFAULT_CONFIG_PATHS)
    )


def load(path: str | None = None) -> Config:
    """Load and validate configuration. Raises ConfigError on any problem."""
    # Expand ~ so `--config ~/huskarl.toml` works regardless of shell expansion.
    path = resolve_path(path)
    try:
        with open(path, "rb") as fh:
            doc = tomllib.load(fh)
    except OSError as exc:
        # Subsumes FileNotFoundError plus every other open failure
        # (permissions, a directory, a broken symlink) so the documented
        # clean ConfigError path is always taken.
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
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
    seen_watch_global: dict[str, str] = {}

    for idx, entry in enumerate(scopes_raw, start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"scope #{idx} is not a table")
        # `repo` is required only for repo scopes; an org scope has no single
        # repo and must not be forced to invent one (a placeholder 404s on
        # every poll and pins the scope at hold-forever).
        for required in ("name", "kind", "runner_units"):
            if required not in entry:
                raise ConfigError(f"scope #{idx} missing '{required}'")

        name = entry["name"]
        if not isinstance(name, str) or not name:
            raise ConfigError(f"scope #{idx}: name must be a non-empty string")
        if name.startswith("_"):
            # State reserves top-level keys starting with `_` for its own
            # bookkeeping (e.g. `_units`), so a scope must never take one.
            raise ConfigError(f"scope #{idx}: name must not start with '_' (reserved)")
        kind = entry["kind"]
        if kind not in VALID_KINDS:
            raise ConfigError(f"scope {name}: kind must be one of {VALID_KINDS}")
        if kind == "repo" and "repo" not in entry:
            raise ConfigError(f"scope {name}: repo scopes require 'repo'")
        if kind == "org" and "repo" in entry:
            # An org scope with 'repo' would silently narrow the watched set
            # to that single repo via the default below, defeating the
            # org-scope intent — reject it so the watch list stays explicit.
            raise ConfigError(
                f"scope {name}: org scopes must not set 'repo'; use watch_repos"
            )
        repo = _repo_ok(entry["repo"], f"scope {name} repo") if "repo" in entry else ""

        units_raw = entry["runner_units"]
        if not isinstance(units_raw, list) or not units_raw:
            raise ConfigError(f"scope {name}: runner_units must be a non-empty list")

        if name in seen_names:
            raise ConfigError(f"duplicate scope name: {name}")
        seen_names.add(name)

        units: list[str] = []
        for unit in units_raw:
            if (not isinstance(unit, str)
                    or not unit.startswith("actions.runner.")
                    or not unit.endswith(".service")):
                raise ConfigError(
                    f"scope {name}: bad unit {unit!r} "
                    "(must match actions.runner.*.service)"
                )
            if unit in seen_units:
                raise ConfigError(f"unit {unit} assigned to more than one scope")
            seen_units.add(unit)
            units.append(unit)

        watch_raw = entry.get("watch_repos")
        if watch_raw is None:
            if not repo:
                raise ConfigError(
                    f"scope {name}: org scopes have no 'repo', so 'watch_repos' "
                    "is required (an empty default would poll repos//actions/runs)"
                )
            watch_list = [repo]
        else:
            if not isinstance(watch_raw, list) or not watch_raw:
                raise ConfigError(f"scope {name}: watch_repos must be a non-empty list")
            watch_list = watch_raw

        # Duplicates would silently double the per-poll request count and
        # double-count demand. Check both within a scope and across scopes.
        seen_watch: set[str] = set()
        watch: list[str] = []
        for watched in watch_list:
            watched = _repo_ok(watched, f"scope {name} watch_repos")
            if watched in seen_watch:
                raise ConfigError(
                    f"scope {name}: duplicate watch_repos entry: {watched}"
                )
            owner = seen_watch_global.get(watched)
            if owner is not None:
                raise ConfigError(
                    f"scope {name}: watch_repos entry {watched!r} is already watched "
                    f"by scope {owner!r} (overlapping watch doubles poll cost and demand)"
                )
            seen_watch.add(watched)
            seen_watch_global[watched] = name
            watch.append(watched)
        watch = tuple(watch)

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
        global_max_busy=_int(raw, "global_max_busy", 12, 1),
        mem_guard_mib=_int(raw, "mem_guard_mib", 4096, 0),
        drain_grace_seconds=_int(raw, "drain_grace_seconds", 120, 0),
        start_settle_seconds=_int(raw, "start_settle_seconds", 20, 0),
        start_timeout_seconds=_int(raw, "start_timeout_seconds", 90, 5),
        log_level=str(raw.get("log_level", "info")).lower(),
        state_file=str(raw.get("state_file", "/var/lib/huskarl/state.json")),
        api_base=str(raw.get("api_base", "https://api.github.com")).rstrip("/"),
        scopes=tuple(scopes),
        web=_web(doc.get("web"), raw.get("web")),
    )

    parsed_api = urlparse(cfg.api_base)
    if not cfg.api_base or parsed_api.scheme not in ("http", "https") or not parsed_api.netloc:
        raise ConfigError("api_base must be an absolute http(s) URL")

    if cfg.log_level not in VALID_LOG_LEVELS:
        raise ConfigError(f"log_level must be one of {VALID_LOG_LEVELS}")
    if cfg.idle_per_scope > cfg.warm_per_active_scope:
        raise ConfigError("idle_per_scope cannot exceed warm_per_active_scope")
    if cfg.global_max_busy < cfg.warm_per_active_scope:
        raise ConfigError(
            "global_max_busy must be >= warm_per_active_scope, else one active "
            "scope can never reach its per-scope warm target"
        )

    # Idle floors are not trimmable, so if they alone reach the cap there is no
    # capacity left for any scope to scale into. This exact misconfiguration
    # (8 scopes x floor 1 vs cap 8) silently pinned the fleet at 8 runners and
    # made scale-up impossible while every log line looked healthy.
    floor_total = sum(min(cfg.idle_per_scope, len(s.runner_units)) for s in cfg.scopes)
    if floor_total >= cfg.global_max_busy and cfg.idle_per_scope > 0:
        raise ConfigError(
            f"idle floors alone total {floor_total}, which meets or exceeds "
            f"global_max_busy={cfg.global_max_busy}: no scope could ever scale "
            f"up. Raise global_max_busy above {floor_total}, or lower "
            f"idle_per_scope from {cfg.idle_per_scope}."
        )

    return cfg
