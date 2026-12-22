"""Serialize and atomically rewrite huskarl.toml.

The stdlib only reads TOML (tomllib), so the web UI needs a small writer for
the known schema. A full rewrite loses comments: write_config keeps a .bak and
validates the generated file with config.load before replacing the live one.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading

from .config import Config, load

# Provisioning jobs and HTTP handlers both rewrite the same file. They run in
# different threads, so every read-modify-write must hold this lock; otherwise
# a job's stale whole-file snapshot can silently revert a concurrent edit.
_LOCK = threading.RLock()


def _s(value: str) -> str:
    # JSON string escapes are valid TOML basic-string escapes.
    return json.dumps(value)


def _list(values) -> str:
    return "[" + ", ".join(_s(v) for v in values) + "]"


def dumps(cfg: Config) -> str:
    lines = ["[huskarl]"]
    for key, value in (
        ("poll_interval", cfg.poll_interval),
        ("idle_per_scope", cfg.idle_per_scope),
        ("warm_per_active_scope", cfg.warm_per_active_scope),
        ("global_max_busy", cfg.global_max_busy),
        ("mem_guard_mib", cfg.mem_guard_mib),
        ("drain_grace_seconds", cfg.drain_grace_seconds),
        ("start_settle_seconds", cfg.start_settle_seconds),
        ("start_timeout_seconds", cfg.start_timeout_seconds),
    ):
        lines.append(f"{key} = {value}")
    for key, value in (
        ("log_level", cfg.log_level),
        ("state_file", cfg.state_file),
        ("api_base", cfg.api_base),
    ):
        lines.append(f"{key} = {_s(value)}")

    web = cfg.web
    lines += [
        "",
        "[web]",
        f"enabled = {str(web.enabled).lower()}",
        f"bind = {_list(web.bind)}",
        f"port = {web.port}",
        f"token_file = {_s(web.token_file)}",
        f"api_key_file = {_s(web.api_key_file)}",
        f"api_rate_limit = {web.api_rate_limit}",
        f"api_max_concurrent = {web.api_max_concurrent}",
        f"gh_host = {_s(web.gh_host)}",
        f"gh_account = {_s(web.gh_account)}",
    ]
    if web.tls_cert_file:
        lines.append(f"tls_cert_file = {_s(web.tls_cert_file)}")
    if web.tls_key_file:
        lines.append(f"tls_key_file = {_s(web.tls_key_file)}")
    if web.gh_config_dir:
        lines.append(f"gh_config_dir = {_s(web.gh_config_dir)}")
    lines += [
        f"runner_root = {_s(web.runner_root)}",
        f"runner_user = {_s(web.runner_user)}",
    ]
    if web.runner_version:
        lines.append(f"runner_version = {_s(web.runner_version)}")
    lines.append(f"audit_file = {_s(web.audit_file)}")

    for scope in cfg.scopes:
        lines += [
            "",
            "[[scope]]",
            f"name = {_s(scope.name)}",
            f"kind = {_s(scope.kind)}",
        ]
        if scope.repo:
            lines.append(f"repo = {_s(scope.repo)}")
        lines.append(f"runner_units = {_list(scope.runner_units)}")
        lines.append(f"watch_repos = {_list(scope.watch_repos)}")
    return "\n".join(lines) + "\n"


def write_config(path: str, cfg: Config) -> None:
    """Write cfg to path atomically, after validating the generated TOML."""
    with _LOCK:
        write_text(path, dumps(cfg))


def update_config(path: str, mutate) -> Config:
    """Read the current on-disk config, mutate it, and write it back.

    The read and the write happen under the shared lock, so a caller changing
    one field (e.g. a runner unit) cannot overwrite an edit made concurrently
    by the web API. Returns the config that was written.
    """
    with _LOCK:
        current = load(os.path.expanduser(path))
        updated = mutate(current)
        if updated is None:  # "nothing to change"; leave the file untouched
            return current
        write_config(path, updated)
        return updated


def write_text(path: str, text: str) -> None:
    """Validate raw TOML text and atomically replace path with it.

    Keeps the hand-edited file's comments intact (unlike write_config) while
    still refusing to install anything config.load cannot parse.
    """
    with _LOCK:
        _write_text_locked(path, text)


def _write_text_locked(path: str, text: str) -> None:
    path = os.path.expanduser(path)
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".huskarl-", suffix=".toml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        load(tmp)  # never replace a live config with something invalid
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
