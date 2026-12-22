"""TOML round-trip and atomic rewrite of huskarl.toml."""

from __future__ import annotations

import dataclasses
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl import config_write
from huskarl.config import ConfigError, load

CFG = """
[huskarl]
poll_interval = 30
idle_per_scope = 0
warm_per_active_scope = 2
global_max_busy = 4

[web]
enabled = true
bind = ["127.0.0.1", "tailscale"]
port = 7000
gh_account = "alice"
api_key_file = "/etc/huskarl/custom-keys.json"
api_rate_limit = 50
api_max_concurrent = 2
tls_cert_file = "/etc/huskarl/tls/cert.pem"
tls_key_file = "/etc/huskarl/tls/key.pem"
runner_version = "2.1.0"

[[scope]]
name = "s1"
kind = "repo"
repo = "o/r"
runner_units = ["actions.runner.o-r.a.service"]

[[scope]]
name = "s2"
kind = "org"
watch_repos = ["o/x"]
runner_units = ["actions.runner.o.b.service"]
"""


def _write(text: str) -> str:
    path = os.path.join(tempfile.mkdtemp(), "huskarl.toml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def test_dumps_round_trips_through_load():
    cfg = load(_write(CFG))
    again = load(_write(config_write.dumps(cfg)))
    assert again == cfg


def test_dumps_keeps_web_tls_and_api_settings():
    cfg = load(_write(CFG))
    again = load(_write(config_write.dumps(cfg)))
    assert again.web.tls_cert_file == "/etc/huskarl/tls/cert.pem"
    assert again.web.tls_key_file == "/etc/huskarl/tls/key.pem"
    assert again.web.api_key_file == "/etc/huskarl/custom-keys.json"
    assert again.web.api_rate_limit == 50
    assert again.web.api_max_concurrent == 2


def test_write_config_backs_up_and_replaces():
    path = _write(CFG)
    cfg = load(path)
    config_write.write_config(path, cfg)
    assert os.path.exists(path + ".bak")
    assert load(path) == cfg


def test_write_config_validates_before_replace():
    path = _write(CFG)
    cfg = load(path)
    bad = dataclasses.replace(cfg, scopes=cfg.scopes + (cfg.scopes[0],))
    try:
        config_write.write_config(path, bad)
        assert False, "expected ConfigError"
    except ConfigError:
        pass
    assert load(path) == cfg


def test_write_text_keeps_comments_and_validates():
    text = "# keep me\n" + CFG
    path = _write(CFG)
    config_write.write_text(path, text)
    with open(path, encoding="utf-8") as fh:
        assert fh.read().startswith("# keep me")
    assert os.path.exists(path + ".bak")

    try:
        config_write.write_text(path, "[huskarl\nbroken")
        assert False, "expected ConfigError"
    except ConfigError:
        pass
    with open(path, encoding="utf-8") as fh:
        assert fh.read().startswith("# keep me")


def test_update_config_mutates_fresh_on_disk_state():
    path = _write(CFG)
    # A concurrent change lands first; update must build on it, not snapshot.
    current = load(path)
    config_write.write_config(
        path, dataclasses.replace(current, poll_interval=55))
    seen = {}

    def mutate(cfg):
        seen["poll"] = cfg.poll_interval
        return dataclasses.replace(cfg, poll_interval=cfg.poll_interval + 1)

    result = config_write.update_config(path, mutate)
    assert seen["poll"] == 55
    assert result.poll_interval == 56
    assert load(path).poll_interval == 56


def test_update_config_none_skips_write():
    path = _write(CFG)
    with open(path, "rb") as fh:
        before = fh.read()
    config_write.update_config(path, lambda cfg: None)
    with open(path, "rb") as fh:
        assert fh.read() == before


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
