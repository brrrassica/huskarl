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
