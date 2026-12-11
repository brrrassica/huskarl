"""gh CLI wrapper: account parsing, scope parsing, structured calls."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.web import gh


def _write(path: str, text: str, mode: int | None = None) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if mode is not None:
        os.chmod(path, mode)
    return path


def test_parse_accounts_quoted_keys_and_active_user():
    path = _write(
        os.path.join(tempfile.mkdtemp(), "hosts.yml"),
        """github.com:
  user: alice
  users:
    "alice":
      oauth_token: a
    bob:
      oauth_token: b
other.example.com:
  user: carol
  users:
    carol:
      oauth_token: c
""",
    )
    accounts = gh.parse_accounts(path)
    assert [(a.host, a.account, a.active) for a in accounts] == [
        ("github.com", "alice", True),
        ("github.com", "bob", False),
        ("other.example.com", "carol", True),
    ]


def test_parse_accounts_missing_file_returns_empty():
    assert gh.parse_accounts(os.path.join(tempfile.mkdtemp(), "absent.yml")) == []


def test_parse_scopes():
    assert gh.parse_scopes("  - Token scopes: 'repo', 'admin:org'") == ["repo", "admin:org"]
    assert gh.parse_scopes("no scopes here") == []


def _fake_gh(body: str) -> str:
    d = tempfile.mkdtemp()
    exe = _write(os.path.join(d, "gh"), "#!/bin/sh\n" + body, mode=0o755)
    return os.path.dirname(exe)


def test_auth_status_uses_gh_and_returns_scopes():
    bindir = _fake_gh("echo \"Token scopes: 'repo', 'read:org'\"\nexit 0\n")
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        status = gh.auth_status("github.com")
    finally:
        os.environ["PATH"] = old_path
    assert status["ok"] is True
    assert status["scopes"] == ["repo", "read:org"]


def test_auth_status_without_gh_reports_error():
    old_path = os.environ["PATH"]
    os.environ["PATH"] = tempfile.mkdtemp()
    try:
        status = gh.auth_status("github.com")
    finally:
        os.environ["PATH"] = old_path
    assert status["ok"] is False
    assert "gh" in status["error"].lower()
    assert status["scopes"] == []


def test_api_json_parses_output_and_reports_failure():
    bindir = _fake_gh('echo \'{"login": "alice"}\'\nexit 0\n')
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        assert gh.api_json(["user"]) == {"login": "alice"}
    finally:
        os.environ["PATH"] = old_path

    bindir = _fake_gh("echo 'boom' >&2\nexit 1\n")
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        try:
            gh.api_json(["user"])
            assert False, "expected GhError"
        except gh.GhError as exc:
            assert "boom" in str(exc)
    finally:
        os.environ["PATH"] = old_path


def test_registration_and_removal_tokens():
    bindir = _fake_gh("echo '{\"token\": \"T\"}'\n")
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        assert gh.registration_token("repos/o/r") == "T"
        assert gh.removal_token("orgs/o") == "T"
    finally:
        os.environ["PATH"] = old_path


def test_list_find_and_delete_runner():
    bindir = _fake_gh("echo '{\"runners\": [{\"id\": 7, \"name\": \"r1\"}]}'\n")
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        assert gh.list_runners("repos/o/r")[0]["name"] == "r1"
        assert gh.find_runner_id("repos/o/r", "r1") == 7
        assert gh.find_runner_id("repos/o/r", "missing") is None
    finally:
        os.environ["PATH"] = old_path


def test_delete_runner_handles_empty_response():
    bindir = _fake_gh("exit 0\n")
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        assert gh.delete_runner("repos/o/r", 7) is None
    finally:
        os.environ["PATH"] = old_path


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
