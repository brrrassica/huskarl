"""Config validation tests."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.config import ConfigError, load


def _write_config(data: str) -> str:
    d = tempfile.mkdtemp()
    path = os.path.join(d, "huskarl.toml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(data)
    return path


def _load_toml(body: str):
    return load(_write_config(body))


def test_repo_empty_name_segment_raises():
    for body in (
        """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/"
runner_units = ["actions.runner.o.r1.service"]
""",
        """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
watch_repos = ["owner/"]
""",
    ):
        path = _write_config(body)
        try:
            load(path)
            assert False, "expected ConfigError"
        except ConfigError as exc:
            msg = str(exc)
            assert "owner/" in msg or "owner/name" in msg


def test_repo_whitespace_only_segment_raises():
    for bad in (" /name", "owner/ "):
        path = _write_config(
            f"""
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "{bad}"
runner_units = ["actions.runner.o.r1.service"]
"""
        )
        try:
            load(path)
            assert False, f"expected ConfigError for {bad!r}"
        except ConfigError as exc:
            msg = str(exc)
            assert "owner/name" in msg or bad in msg


def test_valid_owner_name_accepted():
    cfg = _load_toml(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    assert len(cfg.scopes) == 1
    assert cfg.scopes[0].repo == "owner/name"
    assert cfg.scopes[0].watch_repos == ("owner/name",)


def test_repo_whitespace_padded_value_normalized():
    cfg = _load_toml(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = " owner/name "
runner_units = ["actions.runner.o.r1.service"]
watch_repos = ["owner/other "]
"""
    )
    assert cfg.scopes[0].repo == "owner/name"
    assert cfg.scopes[0].watch_repos == ("owner/other",)


def test_watch_repos_duplicate_raises():
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
watch_repos = ["owner/name", "owner/other", "owner/name"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "duplicate" in str(exc).lower()


def test_scope_named_units_reserved_raises():
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "_units"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "reserved" in str(exc).lower()


def test_scope_named_underscore_prefix_reserved_raises():
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "_foo"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "reserved" in str(exc).lower()


def test_org_scope_with_repo_rejected():
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "org"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        msg = str(exc)
        assert "org" in msg and "repo" in msg and "watch_repos" in msg


def test_org_scope_with_repo_and_watch_repos_still_rejected():
    # Even an explicit watch_repos must not pair with 'repo' on an org
    # scope: the key itself is rejected so the watch set stays unambiguous.
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "org"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
watch_repos = ["owner/other"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "must not set 'repo'" in str(exc)


def test_org_scope_with_watch_repos_accepted():
    cfg = _load_toml(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "org"
runner_units = ["actions.runner.o.r1.service"]
watch_repos = ["owner/a", "owner/b"]
"""
    )
    assert cfg.scopes[0].repo == ""
    assert cfg.scopes[0].watch_repos == ("owner/a", "owner/b")


def test_explicit_config_path_expands_tilde():
    home = tempfile.mkdtemp()
    old_home = os.environ["HOME"]
    os.environ["HOME"] = home
    try:
        with open(os.path.join(home, "huskarl.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
            )
        cfg = load("~/huskarl.toml")
    finally:
        os.environ["HOME"] = old_home
    assert cfg.scopes[0].repo == "owner/name"


def test_api_base_must_be_absolute_http_url():
    for bad in ["", "ftp://example.com", "github.com/api", "/rate_limit"]:
        try:
            _load_toml(
                f"""
[huskarl]
api_base = "{bad}"
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
            )
            assert False, f"expected ConfigError for {bad!r}"
        except ConfigError as exc:
            assert "api_base" in str(exc)


def test_unreadable_config_raises_config_error():
    # A directory passed as --config: open() fails with IsADirectoryError,
    # which must surface as ConfigError, not a raw OSError traceback.
    import tempfile
    d = tempfile.mkdtemp()
    try:
        load(d)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "cannot read config" in str(exc)


def test_missing_config_raises_config_error():
    import tempfile
    p = os.path.join(tempfile.mkdtemp(), "absent.toml")
    try:
        load(p)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "cannot read config" in str(exc)

def test_runner_unit_must_match_actions_runner_prefix():
    for bad in ["r1.service", "nginx.service", "actions.runner.o.r1"]:
        try:
            _load_toml(
                f"""
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["{bad}"]
"""
            )
            assert False, f"expected ConfigError for {bad!r}"
        except ConfigError as exc:
            assert "actions.runner" in str(exc)


def test_watch_repos_overlap_across_scopes_rejected():
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "a"
kind = "repo"
repo = "owner/one"
runner_units = ["actions.runner.o.a.service"]

[[scope]]
name = "b"
kind = "org"
runner_units = ["actions.runner.o.b.service"]
watch_repos = ["owner/two", "owner/one"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        msg = str(exc)
        assert "overlap" in msg.lower() or "already watched" in msg.lower()
        assert "owner/one" in msg


def test_default_watch_repo_overlap_across_scopes_rejected():
    path = _write_config(
        """
[huskarl]
[[scope]]
name = "a"
kind = "repo"
repo = "owner/one"
runner_units = ["actions.runner.o.a.service"]

[[scope]]
name = "b"
kind = "repo"
repo = "owner/one"
runner_units = ["actions.runner.o.b.service"]
"""
    )
    try:
        load(path)
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "already watched" in str(exc).lower()


def test_web_defaults_when_absent():
    cfg = _load_toml(
        """
[huskarl]
[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    assert cfg.web.enabled is False
    assert cfg.web.bind == ("127.0.0.1",)
    assert cfg.web.port == 6767


def test_web_section_parsed():
    cfg = _load_toml(
        """
[huskarl]

[web]
enabled = true
bind = ["127.0.0.1", "tailscale"]
port = 7000
token_file = "~/tok"
audit_file = "/tmp/a.jsonl"
gh_account = "alice"
gh_config_dir = "~/gh"
runner_version = "2.1.0"

[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    assert cfg.web.enabled is True
    assert cfg.web.bind == ("127.0.0.1", "tailscale")
    assert cfg.web.port == 7000
    assert cfg.web.token_file == os.path.expanduser("~/tok")
    assert cfg.web.gh_account == "alice"
    assert cfg.web.gh_config_dir == os.path.expanduser("~/gh")
    assert cfg.web.runner_version == "2.1.0"


def test_web_nested_under_huskarl():
    cfg = _load_toml(
        """
[huskarl.web]
port = 7001

[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    )
    assert cfg.web.port == 7001


def test_web_both_locations_rejected():
    try:
        _load_toml(
            """
[web]
port = 7001

[huskarl.web]
port = 7002

[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
        )
        assert False, "expected ConfigError"
    except ConfigError as exc:
        assert "not both" in str(exc)


def test_web_invalid_port_raises():
    for bad in ("0", "70000", '"x"'):
        try:
            _load_toml(
                f"""
[huskarl]

[web]
port = {bad}

[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
            )
            assert False, f"expected ConfigError for {bad}"
        except ConfigError as exc:
            assert "port" in str(exc)


def test_web_bind_must_be_non_empty_list():
    for bad in ("[]", '"127.0.0.1"', '[""]'):
        try:
            _load_toml(
                f"""
[huskarl]

[web]
bind = {bad}

[[scope]]
name = "s1"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
            )
            assert False, f"expected ConfigError for {bad}"
        except ConfigError as exc:
            assert "bind" in str(exc)


def test_tls_cert_and_key_must_be_paired():
    base = """
[huskarl]
[web]
enabled = true
{}

[[scope]]
name = "s"
kind = "repo"
repo = "owner/name"
runner_units = ["actions.runner.o.r1.service"]
"""
    for body in ('tls_cert_file = "/tmp/cert.pem"',
                 'tls_key_file = "/tmp/key.pem"'):
        try:
            _load_toml(base.format(body))
            assert False, f"expected ConfigError for {body}"
        except ConfigError as exc:
            assert "tls" in str(exc)

    cfg = _load_toml(base.format(
        'tls_cert_file = "/tmp/cert.pem"\ntls_key_file = "/tmp/key.pem"'))
    assert cfg.web.tls_cert_file == "/tmp/cert.pem"
    assert cfg.web.tls_key_file == "/tmp/key.pem"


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
            except Exception as exc:
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"\n{'FAILED' if failed else 'ALL PASS'} ({failed} failures)")
    raise SystemExit(1 if failed else 0)
