"""Thin wrapper around the gh CLI for web-driven runner management.

Only account/host metadata and API results cross this boundary. Tokens are
never read, stored, logged, or returned by huskarl: gh keeps its own
credential store and huskarl shells out to the authenticated session.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass


class GhError(Exception):
    """gh is missing, failed, or returned something unusable."""


@dataclass(frozen=True)
class GhAccount:
    host: str
    account: str
    active: bool = False


def hosts_path(config_dir: str | None = None) -> str:
    """gh's hosts.yml for a config dir (GH_CONFIG_DIR aware)."""
    base = config_dir or os.environ.get("GH_CONFIG_DIR") or "~/.config/gh"
    return os.path.join(os.path.expanduser(base), "hosts.yml")


def _strip(value: str) -> str:
    return value.strip().strip("'\"")


def parse_accounts(path: str) -> list[GhAccount]:
    """Every host/account pair in gh's hosts.yml, default user marked active.

    Deliberately minimal YAML handling (same shape as huskarl.token): quoted
    keys are stripped, and no token value is ever returned.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return []

    out: list[GhAccount] = []
    host: str | None = None
    default_user = ""
    users: list[str] = []
    in_users = False
    users_indent = -1

    def flush() -> None:
        if not host:
            return
        seen: list[str] = []
        if default_user:
            seen.append(default_user)
        for user in users:
            if user not in seen:
                seen.append(user)
        for user in seen:
            out.append(GhAccount(host=host, account=user, active=user == default_user))

    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()

        if indent == 0:
            flush()
            host = line.rstrip(":") or None
            default_user = ""
            users = []
            in_users = False
            users_indent = -1
            continue
        if host is None:
            continue

        if line == "users:":
            in_users = True
            users_indent = indent
            continue
        if in_users and indent <= users_indent:
            in_users = False
        if in_users:
            if line.endswith(":") and not line.startswith("oauth_token"):
                users.append(_strip(line[:-1]))
            continue
        if line.startswith("user:"):
            default_user = _strip(line.split(":", 1)[1])

    flush()
    return out


def list_accounts(path: str | None = None, host: str | None = None) -> list[GhAccount]:
    accounts = parse_accounts(path or hosts_path())
    if host:
        accounts = [a for a in accounts if a.host == host]
    return accounts


_SCOPES_RE = re.compile(r"Token scopes:\s*(.*)", re.IGNORECASE)


def parse_scopes(text: str) -> list[str]:
    match = _SCOPES_RE.search(text or "")
    if not match:
        return []
    return [s for s in (_strip(part) for part in match.group(1).split(",")) if s]


def _run(argv: list[str], config_dir: str | None, timeout: float) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if config_dir:
        env["GH_CONFIG_DIR"] = config_dir
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, check=False, env=env)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GhError(str(exc)) from exc


def auth_status(host: str = "github.com", config_dir: str | None = None) -> dict:
    """Structured auth status for one host: never the raw gh output."""
    try:
        cp = _run(["gh", "auth", "status", "--hostname", host],
                  config_dir=config_dir, timeout=15)
    except GhError as exc:
        return {"ok": False, "host": host, "scopes": [],
                "error": f"gh unavailable: {exc}"}
    text = (cp.stdout or "") + (cp.stderr or "")
    return {"ok": cp.returncode == 0, "host": host, "scopes": parse_scopes(text)}


def api_json(args: list[str], host: str = "github.com",
             config_dir: str | None = None, timeout: float = 30.0):
    """Run `gh api` and return parsed JSON. Never includes a token."""
    cp = _run(["gh", "api", "--hostname", host, *args],
              config_dir=config_dir, timeout=timeout)
    if cp.returncode != 0:
        msg = (cp.stderr or cp.stdout or "").strip()
        raise GhError(f"gh api failed: {msg[:500]}")
    text = (cp.stdout or "").strip()
    if not text:
        return None  # e.g. a 204 from DELETE
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise GhError("gh api returned invalid JSON") from exc


def _token(scope_path: str, kind: str, host: str, config_dir: str | None) -> str:
    data = api_json(["-X", "POST", f"{scope_path}/actions/runners/{kind}-token"],
                    host=host, config_dir=config_dir)
    value = data.get("token") if isinstance(data, dict) else None
    if not value:
        raise GhError(f"GitHub returned no {kind} token")
    return value


def registration_token(scope_path: str, host: str = "github.com",
                       config_dir: str | None = None) -> str:
    """Short-lived token to register a new self-hosted runner."""
    return _token(scope_path, "registration", host, config_dir)


def removal_token(scope_path: str, host: str = "github.com",
                  config_dir: str | None = None) -> str:
    """Short-lived token to remove a self-hosted runner."""
    return _token(scope_path, "remove", host, config_dir)


def list_runners(scope_path: str, host: str = "github.com",
                 config_dir: str | None = None) -> list[dict]:
    data = api_json([f"{scope_path}/actions/runners?per_page=100"],
                    host=host, config_dir=config_dir)
    runners = data.get("runners") if isinstance(data, dict) else None
    if not isinstance(runners, list):
        return []
    return [r for r in runners if isinstance(r, dict)]


def find_runner_id(scope_path: str, name: str, host: str = "github.com",
                   config_dir: str | None = None) -> int | None:
    for runner in list_runners(scope_path, host, config_dir):
        if runner.get("name") == name and isinstance(runner.get("id"), int):
            return runner["id"]
    return None


def delete_runner(scope_path: str, runner_id: int, host: str = "github.com",
                  config_dir: str | None = None) -> None:
    api_json(["-X", "DELETE", f"{scope_path}/actions/runners/{runner_id}"],
             host=host, config_dir=config_dir)
