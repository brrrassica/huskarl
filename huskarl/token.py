"""Token resolution for the GitHub API.

Order of precedence:
  1. $HUSKARL_GITHUB_TOKEN
  2. $GITHUB_TOKEN
  3. /etc/huskarl/token          (preferred for the systemd service)
  4. ~/.config/gh/hosts.yml      (whatever `gh` is logged in as)

The token value is never logged, echoed into errors, or written to state.
"""

from __future__ import annotations

import os

DEFAULT_TOKEN_FILE = "/etc/huskarl/token"
GH_HOSTS = os.path.expanduser("~/.config/gh/hosts.yml")


class TokenError(Exception):
    pass


def _read_file_token(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError):
        # Malformed bytes behave exactly like an absent file so resolution
        # falls through to the next source instead of crashing the caller.
        return ""


def parse_gh_hosts(path: str = GH_HOSTS, account: str | None = None) -> str:
    """Extract a github.com oauth token from gh's YAML without needing PyYAML.

    Deliberately minimal: we only care about `oauth_token` values under the
    github.com host. Never raises with token material in the message.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return ""

    in_github = False
    in_users = False
    users_indent = -1
    current_user: str | None = None
    default_user = ""
    default_token = ""
    user_tokens: dict[str, str] = {}

    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()

        # Top-level host keys are unindented.
        if indent == 0:
            in_github = line.rstrip(":") == "github.com"
            in_users = False
            current_user = None
            users_indent = -1
            continue
        if not in_github:
            continue

        if line == "users:":
            in_users = True
            users_indent = indent
            continue
        if in_users and indent <= users_indent:
            in_users = False
            current_user = None

        if in_users:
            if line.endswith(":") and not line.startswith("oauth_token"):
                current_user = line[:-1].strip().strip("'\"")
                continue
            if line.startswith("oauth_token:") and current_user:
                user_tokens[current_user] = line.split(":", 1)[1].strip().strip("'\"")
                continue
        elif line.startswith("oauth_token:"):
            default_token = line.split(":", 1)[1].strip().strip("'\"")
        elif line.startswith("user:"):
            default_user = line.split(":", 1)[1].strip().strip("'\"")

    if account:
        return user_tokens.get(account, "")
    if default_user and user_tokens.get(default_user):
        return user_tokens[default_user]
    if default_token:
        return default_token
    return ""


def resolve(explicit_file: str | None = None) -> str:
    """Return a usable token or raise TokenError."""
    for env in ("HUSKARL_GITHUB_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env, "").strip()
        if val:
            return val

    path = explicit_file or DEFAULT_TOKEN_FILE
    val = _read_file_token(path)
    if val:
        return val

    val = parse_gh_hosts(GH_HOSTS)
    if val:
        return val

    raise TokenError(
        f"no GitHub token: set HUSKARL_GITHUB_TOKEN, write {path}, "
        f"or log in with `gh auth login`"
    )
