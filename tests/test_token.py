"""Token resolution tests."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl import token


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def test_parse_prefers_default_user():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "hosts.yml")
    _write(p, """github.com:\n  user: alice\n  oauth_token: top\n  users:\n    alice:\n      oauth_token: alice_tok\n    bob:\n      oauth_token: bob_tok\n""")
    assert token.parse_gh_hosts(p) == "alice_tok"


def test_parse_no_default_user_returns_empty_when_ambiguous():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "hosts.yml")
    _write(p, """github.com:\n  users:\n    alice:\n      oauth_token: alice_tok\n    bob:\n      oauth_token: bob_tok\n""")
    assert token.parse_gh_hosts(p) == ""


def test_parse_falls_back_to_top_level_oauth_token():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "hosts.yml")
    _write(p, """github.com:\n  oauth_token: top\n""")
    assert token.parse_gh_hosts(p) == "top"


def test_parse_strips_quotes_from_user_keys():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "hosts.yml")
    _write(p, """github.com:\n  user: alice\n  users:\n    \"alice\":\n      oauth_token: alice_tok\n""")
    assert token.parse_gh_hosts(p) == "alice_tok"


def test_read_file_token_invalid_utf8_is_empty():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "token")
    with open(p, "wb") as fh:
        fh.write(b"\xff\xfe\x00not-utf8")
    assert token._read_file_token(p) == ""


def test_parse_gh_hosts_invalid_utf8_returns_empty():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "hosts.yml")
    with open(p, "wb") as fh:
        fh.write(b"\xff\xfe\x00")
    assert token.parse_gh_hosts(p) == ""


def test_resolve_invalid_utf8_token_file_raises_token_error():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "token")
    with open(p, "wb") as fh:
        fh.write(b"\xff\xfe\x00not-utf8")
    old = {v: os.environ.pop(v, None) for v in ("HUSKARL_GITHUB_TOKEN", "GITHUB_TOKEN")}
    old_hosts = token.GH_HOSTS
    token.GH_HOSTS = os.path.join(d, "absent-hosts.yml")
    try:
        try:
            token.resolve(p)
            raise AssertionError("expected TokenError")
        except token.TokenError:
            pass
    finally:
        token.GH_HOSTS = old_hosts
        for var, val in old.items():
            if val is not None:
                os.environ[var] = val


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {name}: {exc}")
    print(f"\n{'FAILED' if failed else 'ALL PASS'} ({failed} failures)")
    raise SystemExit(1 if failed else 0)
