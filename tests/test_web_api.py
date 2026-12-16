"""Embedded web server: auth, CSRF, audit, static fallback, API routes."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.config import Config, Scope, Web, load
from huskarl.web.server import WebServer


def _mk_cfg(tmp: str, api_max_concurrent: int = 4) -> Config:
    scope = Scope(
        name="s",
        repo="owner/repo",
        kind="repo",
        runner_units=("actions.runner.owner-repo.runner.service",),
        watch_repos=("owner/repo",),
    )
    web = Web(
        enabled=True,
        bind=("127.0.0.1",),
        port=0,
        token_file=os.path.join(tmp, "token"),
        api_key_file=os.path.join(tmp, "api-keys.json"),
        api_max_concurrent=api_max_concurrent,
        audit_file=os.path.join(tmp, "audit.jsonl"),
        gh_config_dir=tmp,
    )
    return Config(scopes=(scope,), web=web)


def _start(tmp: str, snapshot=None, control=None, jobs=None, runner_ops=None,
           config_path=None, budget_refresh=None, api_max_concurrent=4):
    cfg = _mk_cfg(tmp, api_max_concurrent=api_max_concurrent)
    srv = WebServer(cfg, snapshot=snapshot, control=control,
                    jobs=jobs, runner_ops=runner_ops, config_path=config_path,
                    budget_refresh=budget_refresh)
    addrs = srv.start()
    assert addrs, "server did not bind"
    host, port = addrs[0]
    return cfg, srv, f"http://{host}:{port}"


def _req(base: str, method: str, path: str, body=None, headers=None):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _token(cfg: Config) -> str:
    with open(cfg.web.token_file, encoding="utf-8") as fh:
        return fh.read().strip()


def _api_key(cfg: Config, scopes=("read",), rate_limit: int = 120,
             expires_at=None):
    from huskarl.web.auth import ApiKeyStore

    store = ApiKeyStore(cfg.web.api_key_file)
    return store.create("test-key", list(scopes), rate_limit=rate_limit,
                        expires_at=expires_at)


def _discard_token(base: str, unit: str, auth: dict) -> str:
    status, _, body = _req(
        base, "POST", f"/api/runners/{unit}/discard/preview", {}, headers=auth)
    assert status == 200, body
    return json.loads(body)["confirmation_token"]


def test_bind_addrs_resolve_lan_and_tailscale():
    from huskarl.web import server as server_mod

    old_lan, old_ts = server_mod._lan_ip, server_mod._tailscale_ip
    server_mod._lan_ip = lambda: "192.168.1.5"
    server_mod._tailscale_ip = lambda: "100.64.0.2"
    try:
        assert server_mod.WebServer._bind_addrs(
            ("127.0.0.1", "lan", "tailscale", "192.168.1.5", " lan ")) == [
                "127.0.0.1", "192.168.1.5", "100.64.0.2"]
        server_mod._lan_ip = lambda: None
        assert server_mod.WebServer._bind_addrs(("lan", "127.0.0.1")) == ["127.0.0.1"]
    finally:
        server_mod._lan_ip, server_mod._tailscale_ip = old_lan, old_ts


def test_pending_binds_track_late_addresses():
    from huskarl.web import server as server_mod

    old_lan, old_ts = server_mod._lan_ip, server_mod._tailscale_ip
    server_mod._lan_ip = lambda: None
    server_mod._tailscale_ip = lambda: None
    try:
        assert server_mod.WebServer._pending_binds(
            ("127.0.0.1", "lan", "tailscale")) == ["lan", "tailscale"]
        server_mod._tailscale_ip = lambda: "100.64.0.2"
        assert server_mod.WebServer._pending_binds(
            ("127.0.0.1", "lan", "tailscale")) == ["lan"]
        server_mod._lan_ip = lambda: "192.168.1.5"
        assert server_mod.WebServer._pending_binds(
            ("lan", "tailscale")) == []
    finally:
        server_mod._lan_ip, server_mod._tailscale_ip = old_lan, old_ts


def test_healthz_without_auth():
    tmp = tempfile.mkdtemp()
    _, srv, base = _start(tmp)
    try:
        status, _, body = _req(base, "GET", "/api/healthz")
        assert status == 200
        assert json.loads(body)["ok"] is True
    finally:
        srv.stop()


def test_api_requires_auth():
    tmp = tempfile.mkdtemp()
    _, srv, base = _start(tmp)
    try:
        status, _, _ = _req(base, "GET", "/api/status")
        assert status == 401
    finally:
        srv.stop()


def test_login_cookie_csrf_and_logout():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        token = _token(cfg)
        status, headers, body = _req(base, "POST", "/api/login", {"token": token})
        assert status == 200
        csrf = json.loads(body)["csrf"]
        assert csrf
        set_cookie = headers.get("Set-Cookie", "")
        assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
        assert "Secure" not in set_cookie, "plain HTTP must not force Secure"
        cookie = set_cookie.split(";", 1)[0]

        status, _, _ = _req(base, "GET", "/api/status", headers={"Cookie": cookie})
        assert status == 200

        status, _, _ = _req(base, "POST", "/api/logout", {}, headers={"Cookie": cookie})
        assert status == 403

        status, _, _ = _req(base, "POST", "/api/logout", {},
                            headers={"Cookie": cookie, "X-CSRF-Token": csrf})
        assert status == 200
    finally:
        srv.stop()


def test_bearer_token_auth():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        token = _token(cfg)
        status, _, _ = _req(base, "GET", "/api/status",
                            headers={"Authorization": f"Bearer {token}"})
        assert status == 200
        status, _, _ = _req(base, "GET", "/api/status",
                            headers={"Authorization": "Bearer wrong"})
        assert status == 401
    finally:
        srv.stop()


def test_head_is_routed_like_get_without_a_body():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    try:
        status, headers, body = _req(base, "HEAD", "/api/status", headers=auth)
        assert status == 200
        assert body == b""
        assert int(headers.get("Content-Length", "0")) > 0
        status, _, _ = _req(base, "HEAD", "/api/logout", headers=auth)
        assert status == 405
    finally:
        srv.stop()


def test_login_rate_limit():
    tmp = tempfile.mkdtemp()
    _, srv, base = _start(tmp)
    try:
        for _ in range(5):
            status, _, _ = _req(base, "POST", "/api/login", {"token": "wrong"})
            assert status == 401
        status, _, _ = _req(base, "POST", "/api/login", {"token": "wrong"})
        assert status == 429
    finally:
        srv.stop()


def test_audit_log_records_actions_without_token():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        token = _token(cfg)
        _req(base, "POST", "/api/login", {"token": token})
        with open(cfg.web.audit_file, encoding="utf-8") as fh:
            content = fh.read()
        assert token not in content
        entries = [json.loads(line) for line in content.splitlines()]
        assert any(e["action"] == "login" and e["result"] == "ok" for e in entries)
    finally:
        srv.stop()


def test_static_serves_spa_index_and_assets():
    tmp = tempfile.mkdtemp()
    _, srv, base = _start(tmp)
    try:
        status, headers, body = _req(base, "GET", "/")
        assert status == 200
        assert headers.get("Content-Type", "").startswith("text/html")
        assert b'id="root"' in body
        match = re.search(rb'src="(/assets/[^"]+\.js)"', body)
        assert match, body
        status, asset_headers, asset = _req(base, "GET", match.group(1).decode())
        assert status == 200
        assert "javascript" in asset_headers.get("Content-Type", "")
        assert asset
    finally:
        srv.stop()


def test_static_placeholder_when_bundle_absent():
    from huskarl.web import server as server_mod

    old = server_mod._STATIC_DIR
    server_mod._STATIC_DIR = tempfile.mkdtemp()
    tmp = tempfile.mkdtemp()
    _, srv, base = _start(tmp)
    try:
        status, headers, body = _req(base, "GET", "/")
        assert status == 200
        assert headers.get("Content-Type", "").startswith("text/html")
        assert b"huskarl web" in body
    finally:
        srv.stop()
        server_mod._STATIC_DIR = old


def test_status_uses_snapshot():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, snapshot=lambda: {"scopes": ["s"]})
    try:
        status, _, body = _req(base, "GET", "/api/status",
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 200
        body = json.loads(body)
        assert body["daemon"] == {"scopes": ["s"]}
        from huskarl import __version__
        assert body["version"] == __version__
    finally:
        srv.stop()


def _rich_snapshot():
    unit = "actions.runner.owner-repo.runner.service"
    orphan = "actions.runner.owner-repo.orphan.service"
    return {
        "installed_units": [unit, orphan],
        "scopes": [{"name": "s", "runner_units": [unit]}],
        "last_tick": {
            "at": 123.0,
            "budget": {"remaining": 4000, "limit": 5000},
            "plan": {
                "actions": [{"verb": "start", "unit": unit, "scope": "s"}],
                "want": {"s": 2},
                "notes": {"s": "work q=1 r=0 -> 2"},
            },
            "scopes": [{
                "name": "s",
                "units": [{"unit": unit, "state": ["active", "running"],
                          "running": True, "busy": False}],
            }],
        },
    }


def test_plan_endpoint_serves_last_plan():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, snapshot=_rich_snapshot)
    try:
        status, _, body = _req(base, "GET", "/api/plan",
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        data = json.loads(body)
        assert status == 200
        assert data["available"] is True
        assert data["plan"]["want"] == {"s": 2}
    finally:
        srv.stop()


def test_budget_endpoint_serves_last_budget():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, snapshot=_rich_snapshot)
    try:
        status, _, body = _req(base, "GET", "/api/budget",
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        data = json.loads(body)
        assert status == 200
        assert (data["remaining"], data["limit"]) == (4000, 5000)
    finally:
        srv.stop()


def test_budget_refresh_endpoint_returns_live_value():
    tmp = tempfile.mkdtemp()
    calls = []

    def refresh():
        calls.append(1)
        return {"remaining": 1234, "limit": 5000, "at": 99.0}

    cfg, srv, base = _start(tmp, budget_refresh=refresh)
    try:
        status, _, body = _req(base, "POST", "/api/budget/refresh", body={},
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 200
        assert json.loads(body) == {"remaining": 1234, "limit": 5000, "at": 99.0}
        assert calls == [1]
    finally:
        srv.stop()


def test_budget_refresh_endpoint_unavailable_without_callback():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        status, _, _ = _req(base, "POST", "/api/budget/refresh", body={},
                            headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 503
    finally:
        srv.stop()


def test_runners_endpoint_joins_observed_and_orphans():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, snapshot=_rich_snapshot)
    try:
        status, _, body = _req(base, "GET", "/api/runners",
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        data = json.loads(body)
        assert status == 200
        assert data["configured"][0]["installed"] is True
        assert data["configured"][0]["running"] is True
        assert data["orphans"] == ["actions.runner.owner-repo.orphan.service"]
    finally:
        srv.stop()


def _fake_control(calls):
    def control(kind, **params):
        calls.append((kind, params))
        future = concurrent.futures.Future()
        future.set_result({"ok": True, "kind": kind, **params})
        return future
    return control


def test_client_sessions_can_be_listed_and_revoked():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        def login():
            status, headers, body = _req(base, "POST", "/api/login",
                                        {"token": _token(cfg)})
            assert status == 200
            return (headers["Set-Cookie"].split(";", 1)[0],
                    json.loads(body)["csrf"])

        cookie1, _ = login()
        cookie2, csrf2 = login()
        status, _, body = _req(base, "GET", "/api/clients",
                               headers={"Cookie": cookie2})
        assert status == 200
        data = json.loads(body)
        assert len(data["sessions"]) == 2
        assert sum(1 for s in data["sessions"] if s["current"]) == 1
        assert data["active_api_keys"] == 0

        current = next(s for s in data["sessions"] if s["current"])
        status, _, _ = _req(base, "DELETE", f"/api/clients/{current['id']}",
                            headers={"Cookie": cookie2,
                                     "X-CSRF-Token": csrf2})
        assert status == 400

        other = next(s for s in data["sessions"] if not s["current"])
        status, _, _ = _req(base, "DELETE", f"/api/clients/{other['id']}",
                            headers={"Cookie": cookie2,
                                     "X-CSRF-Token": csrf2})
        assert status == 200
        status, _, _ = _req(base, "GET", "/api/session",
                            headers={"Cookie": cookie1})
        assert status == 401
    finally:
        srv.stop()


def test_control_routes_submit_daemon_commands():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    unit = "actions.runner.owner-repo.runner.service"
    try:
        status, _, _ = _req(base, "POST", f"/api/units/{unit}/stop", {}, headers=auth)
        assert status == 200
        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {}, headers=auth)
        assert status == 200
        status, _, _ = _req(base, "POST", "/api/scopes/s/target", {"target": 2}, headers=auth)
        assert status == 200
        status, _, _ = _req(base, "POST", "/api/scopes/s/unpin", {}, headers=auth)
        assert status == 200
        status, _, _ = _req(base, "POST", "/api/config/reload", {}, headers=auth)
        assert status == 200
        assert calls == [
            ("stop_unit", {"unit": unit}),
            ("pause_scope", {"scope": "s"}),
            ("set_scope_target", {"scope": "s", "target": 2}),
            ("unpin_scope", {"scope": "s"}),
            ("reload_config", {}),
        ]
        with open(cfg.web.audit_file, encoding="utf-8") as fh:
            assert "control:pause_scope" in fh.read()
    finally:
        srv.stop()


def test_control_requires_csrf_for_cookie_auth():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    try:
        status, headers, body = _req(base, "POST", "/api/login", {"token": _token(cfg)})
        assert status == 200
        csrf = json.loads(body)["csrf"]
        cookie = headers["Set-Cookie"].split(";", 1)[0]

        status, _, _ = _req(base, "POST", "/api/scopes/s/resume", {},
                            headers={"Cookie": cookie})
        assert status == 403
        assert calls == []

        status, _, _ = _req(base, "POST", "/api/scopes/s/resume", {},
                            headers={"Cookie": cookie, "X-CSRF-Token": csrf})
        assert status == 200
        assert calls == [("resume_scope", {"scope": "s"})]
    finally:
        srv.stop()


def test_control_unavailable_without_daemon():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        status, _, body = _req(base, "POST", "/api/scopes/s/pause", {},
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 503
        assert "unavailable" in json.loads(body)["error"]
    finally:
        srv.stop()


class _FakeJob:
    def __init__(self, kind):
        self.kind = kind

    def snapshot(self):
        return {"id": "j1", "kind": self.kind, "status": "pending", "progress": []}


class _FakeRunnerOps:
    def __init__(self):
        self.calls = []

    def create(self, scope, name, labels):
        self.calls.append(("create", scope, name, labels))
        return _FakeJob("create")

    def activate(self, scope, name, labels, unit=None):
        self.calls.append(("activate", scope, name, labels, unit))
        return _FakeJob("activate")

    def discard(self, unit, confirm):
        self.calls.append(("discard", unit, confirm))
        return _FakeJob("discard")


class _FakeJobs:
    def list(self):
        return [{"id": "j1"}]

    def get(self, jid):
        return {"id": jid} if jid == "j1" else None

    def cancel(self, jid):
        return jid == "j1"


def test_runner_job_routes():
    tmp = tempfile.mkdtemp()
    ops = _FakeRunnerOps()
    cfg, srv, base = _start(tmp, control=_fake_control([]), jobs=_FakeJobs(),
                           runner_ops=ops)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    unit = "actions.runner.owner-repo.runner.service"
    try:
        status, _, body = _req(base, "POST", "/api/runners",
                               {"scope": "s", "name": "runner", "labels": ["linux"]},
                               headers=auth)
        assert status == 202
        assert json.loads(body)["job"]["kind"] == "create"

        status, _, _ = _req(base, "POST", f"/api/runners/{unit}/activate",
                            {"scope": "s"}, headers=auth)
        assert status == 202

        token = _discard_token(base, unit, auth)
        status, _, _ = _req(
            base, "DELETE",
            f"/api/runners/{unit}?confirm=runner&confirmation_token={token}",
            headers=auth)
        assert status == 202

        assert ops.calls == [
            ("create", "s", "runner", ["linux"]),
            ("activate", "s", "runner", [], unit),
            ("discard", unit, "runner"),
        ]
    finally:
        srv.stop()


def test_discard_requires_confirmation_and_token():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, jobs=_FakeJobs(), runner_ops=_FakeRunnerOps())
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    unit = "actions.runner.owner-repo.runner.service"
    try:
        status, _, _ = _req(base, "DELETE", f"/api/runners/{unit}", headers=auth)
        assert status == 400

        status, _, _ = _req(base, "DELETE", f"/api/runners/{unit}?confirm=runner",
                            headers=auth)
        assert status == 428

        token = _discard_token(base, unit, auth)
        # A mismatched name is rejected without burning the token.
        status, _, _ = _req(
            base, "DELETE",
            f"/api/runners/{unit}?confirm=wrong&confirmation_token={token}",
            headers=auth)
        assert status == 400
        status, _, _ = _req(
            base, "DELETE",
            f"/api/runners/{unit}?confirm=runner&confirmation_token={token}",
            headers=auth)
        assert status == 202
        # A token is one-time.
        status, _, _ = _req(
            base, "DELETE",
            f"/api/runners/{unit}?confirm=runner&confirmation_token={token}",
            headers=auth)
        assert status == 428
    finally:
        srv.stop()


def test_discard_preview_requires_admin():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, jobs=_FakeJobs(), runner_ops=_FakeRunnerOps())
    _, control_key = _api_key(cfg, ("control",))
    _, admin_key = _api_key(cfg, ("admin",))
    unit = "actions.runner.owner-repo.runner.service"
    try:
        status, _, _ = _req(
            base, "POST", f"/api/runners/{unit}/discard/preview", {},
            headers={"Authorization": f"Bearer {control_key}"})
        assert status == 403
        status, _, _ = _req(
            base, "POST", f"/api/runners/{unit}/discard/preview", {},
            headers={"Authorization": f"Bearer {admin_key}"})
        assert status == 200
    finally:
        srv.stop()


def test_runner_jobs_unavailable_without_ops():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        status, _, _ = _req(base, "POST", "/api/runners",
                            {"scope": "s", "name": "r"},
                            headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 503
    finally:
        srv.stop()


def test_jobs_routes():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp, jobs=_FakeJobs())
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    try:
        status, _, body = _req(base, "GET", "/api/jobs", headers=auth)
        assert status == 200
        assert json.loads(body)["jobs"] == [{"id": "j1"}]

        status, _, body = _req(base, "GET", "/api/jobs/j1", headers=auth)
        assert status == 200
        assert json.loads(body)["job"]["id"] == "j1"

        status, _, _ = _req(base, "GET", "/api/jobs/nope", headers=auth)
        assert status == 404

        status, _, _ = _req(base, "POST", "/api/jobs/j1/cancel", {}, headers=auth)
        assert status == 200
        status, _, _ = _req(base, "POST", "/api/jobs/nope/cancel", {}, headers=auth)
        assert status == 404

        status, _, body = _req(base, "GET", "/api/operations", headers=auth)
        assert status == 200
        assert json.loads(body)["operations"] == [{"id": "j1"}]
        status, _, body = _req(base, "GET", "/api/operations/j1", headers=auth)
        assert status == 200
        assert json.loads(body)["operation"]["id"] == "j1"
        status, _, _ = _req(base, "POST", "/api/operations/j1/cancel", {},
                            headers=auth)
        assert status == 200
    finally:
        srv.stop()


def test_deactivate_stops_then_disables():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    unit = "actions.runner.owner-repo.runner.service"
    try:
        status, _, _ = _req(base, "POST", f"/api/runners/{unit}/deactivate", {},
                            headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 200
        assert calls == [("stop_unit", {"unit": unit}),
                         ("disable_unit", {"unit": unit})]
    finally:
        srv.stop()


def test_config_get_and_put():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "huskarl.toml")
    base_toml = (
        "[huskarl]\npoll_interval = 20\n\n"
        "[[scope]]\nname = \"s\"\nkind = \"repo\"\nrepo = \"o/r\"\n"
        "runner_units = [\"actions.runner.o-r.a.service\"]\n"
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(base_toml)
    cfg, srv, base = _start(tmp, config_path=path)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    try:
        status, _, body = _req(base, "GET", "/api/config", headers=auth)
        assert status == 200
        assert json.loads(body)["text"].startswith("[huskarl]")

        new = base_toml.replace("poll_interval = 20", "poll_interval = 45")
        status, _, body = _req(base, "PUT", "/api/config", {"text": new},
                               headers=auth)
        assert status == 200
        assert json.loads(body)["ok"] is True
        with open(path, encoding="utf-8") as fh:
            assert "45" in fh.read()

        status, _, _ = _req(base, "PUT", "/api/config", {"text": "broken ["},
                            headers=auth)
        assert status == 400
        with open(path, encoding="utf-8") as fh:
            assert "45" in fh.read()
    finally:
        srv.stop()


def test_config_unavailable_without_path():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        status, _, _ = _req(base, "GET", "/api/config",
                            headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 503
    finally:
        srv.stop()


def test_logs_endpoint():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    from huskarl.web import api as api_mod

    old = api_mod._journal
    api_mod._journal = lambda lines: f"last {lines}\n"
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    try:
        status, _, body = _req(base, "GET", "/api/logs?lines=5", headers=auth)
        assert status == 200
        assert json.loads(body)["text"] == "last 5\n"

        def boom(lines):
            raise RuntimeError("no journal")

        api_mod._journal = boom
        status, _, _ = _req(base, "GET", "/api/logs", headers=auth)
        assert status == 503
    finally:
        api_mod._journal = old
        srv.stop()


def test_setup_save_updates_config_file():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "huskarl.toml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "[huskarl]\n\n[[scope]]\nname = \"s\"\nkind = \"repo\"\n"
            "repo = \"o/r\"\nrunner_units = [\"actions.runner.o-r.a.service\"]\n"
        )
    cfg, srv, base = _start(tmp, config_path=path)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    try:
        status, _, _ = _req(base, "POST", "/api/setup", {
            "gh_account": "alice",
            "bind": ["127.0.0.1", "tailscale"],
            "port": 7000,
            "runner_root": os.path.join(tmp, "runners"),
            "runner_user": "runner",
        }, headers=auth)
        assert status == 200
        saved = load(path)
        assert saved.web.gh_account == "alice"
        assert saved.web.bind == ("127.0.0.1", "tailscale")
        assert saved.web.port == 7000
        assert saved.scopes[0].name == "s"

        status, _, _ = _req(base, "POST", "/api/setup",
                            {"gh_account": "  "}, headers=auth)
        assert status == 400
        status, _, _ = _req(base, "POST", "/api/setup",
                            {"gh_host": "  "}, headers=auth)
        assert status == 400
        status, _, _ = _req(base, "POST", "/api/setup",
                            {"port": 70000}, headers=auth)
        assert status == 400
    finally:
        srv.stop()


def test_gh_accounts_endpoint():
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, "hosts.yml"), "w", encoding="utf-8") as fh:
        fh.write("github.com:\n  user: alice\n  users:\n    alice:\n      oauth_token: x\n")
    bindir = tempfile.mkdtemp()
    exe = os.path.join(bindir, "gh")
    with open(exe, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\necho \"Token scopes: 'repo'\"\nexit 0\n")
    os.chmod(exe, 0o755)

    cfg, srv, base = _start(tmp)
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        status, _, body = _req(base, "GET", "/api/gh/accounts",
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        data = json.loads(body)
        assert status == 200
        assert data["accounts"][0]["account"] == "alice"
        assert data["status"]["scopes"] == ["repo"]
    finally:
        os.environ["PATH"] = old_path
        srv.stop()


def test_api_key_scopes_are_enforced():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    _, read_key = _api_key(cfg, ("read",))
    _, control_key = _api_key(cfg, ("control",))
    _, admin_key = _api_key(cfg, ("admin",))
    try:
        status, _, _ = _req(base, "GET", "/api/status",
                            headers={"Authorization": f"Bearer {read_key}"})
        assert status == 200

        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers={"Authorization": f"Bearer {read_key}"})
        assert status == 403
        assert calls == []

        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers={"Authorization": f"Bearer {control_key}"})
        assert status == 200
        assert calls == [("pause_scope", {"scope": "s"})]

        status, _, _ = _req(base, "GET", "/api/keys",
                            headers={"Authorization": f"Bearer {control_key}"})
        assert status == 403
        status, _, body = _req(base, "GET", "/api/keys",
                               headers={"Authorization": f"Bearer {admin_key}"})
        assert status == 200
        assert len(json.loads(body)["keys"]) == 3

        with open(cfg.web.audit_file, encoding="utf-8") as fh:
            entries = [json.loads(line) for line in fh if line.strip()]
        pause = next(e for e in entries if e["action"] == "control:pause_scope")
        assert pause["key_name"] == "test-key"
        assert pause["key_id"]
        assert any(e["action"] == "api:access" and e["result"] == "authorized"
                   and e["key_id"] == pause["key_id"] for e in entries)
        assert any(e["action"] == "api:access" and e["result"] == "denied"
                   for e in entries)
    finally:
        srv.stop()


def test_api_key_revoked_expired_and_rate_limited():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        rec, revoked = _api_key(cfg, ("read",))
        from huskarl.web.auth import ApiKeyStore

        ApiKeyStore(cfg.web.api_key_file).revoke(rec["id"])
        status, _, _ = _req(base, "GET", "/api/status",
                            headers={"Authorization": f"Bearer {revoked}"})
        assert status == 401

        _, expired = _api_key(cfg, ("read",), expires_at=1.0)
        status, _, _ = _req(base, "GET", "/api/status",
                            headers={"Authorization": f"Bearer {expired}"})
        assert status == 401

        _, limited = _api_key(cfg, ("read",), rate_limit=2)
        for _ in range(2):
            status, _, _ = _req(base, "GET", "/api/status",
                                headers={"Authorization": f"Bearer {limited}"})
            assert status == 200
        status, headers, _ = _req(base, "GET", "/api/status",
                                  headers={"Authorization": f"Bearer {limited}"})
        assert status == 429
        assert any(k.lower() == "retry-after" for k in headers)
    finally:
        srv.stop()


def test_api_key_admin_endpoints_and_secret_once():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    try:
        status, _, body = _req(base, "POST", "/api/keys",
                               {"name": "agent", "scopes": ["read"]},
                               headers=auth)
        assert status == 201
        created = json.loads(body)
        assert created["secret"].startswith("hk_")
        assert "hash" not in created["key"]
        key_id = created["key"]["id"]

        status, _, _ = _req(base, "POST", "/api/keys",
                            {"name": "stale", "scopes": ["read"],
                             "expires_at": 1.0}, headers=auth)
        assert status == 400
        status, _, _ = _req(base, "POST", "/api/keys",
                            {"name": "bad", "scopes": ["read"],
                             "expires_days": -1}, headers=auth)
        assert status == 400
        status, _, _ = _req(base, "POST", "/api/keys",
                            {"name": "nan", "scopes": ["read"],
                             "expires_days": float("nan")}, headers=auth)
        assert status == 400

        status, _, _ = _req(base, "GET", "/api/status",
                            headers={"Authorization": f"Bearer {created['secret']}"})
        assert status == 200

        status, _, body = _req(base, "POST", f"/api/keys/{key_id}/rotate", {},
                               headers=auth)
        assert status == 200
        rotated = json.loads(body)["secret"]
        assert rotated != created["secret"]

        status, _, _ = _req(base, "DELETE", f"/api/keys/{key_id}", headers=auth)
        assert status == 200
        for secret in (created["secret"], rotated):
            status, _, _ = _req(base, "GET", "/api/status",
                                headers={"Authorization": f"Bearer {secret}"})
            assert status == 401
    finally:
        srv.stop()


def test_idempotency_key_replays_mutation():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    headers = {"Authorization": f"Bearer {_token(cfg)}",
               "Idempotency-Key": "pause-once"}
    try:
        for _ in range(2):
            status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                                headers=headers)
            assert status == 200
        assert calls == [("pause_scope", {"scope": "s"})]
    finally:
        srv.stop()


def test_idempotent_replay_requires_a_valid_key():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    record, secret = _api_key(cfg, ("control",))
    headers = {"Authorization": f"Bearer {secret}",
               "Idempotency-Key": "pause-once"}
    try:
        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers=headers)
        assert status == 200
        from huskarl.web.auth import ApiKeyStore

        ApiKeyStore(cfg.web.api_key_file).revoke(record["id"])
        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers=headers)
        assert status == 401
        assert calls == [("pause_scope", {"scope": "s"})]
    finally:
        srv.stop()


def test_idempotent_replay_requires_csrf_for_sessions():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    cfg, srv, base = _start(tmp, control=_fake_control(calls))
    try:
        status, headers, body = _req(base, "POST", "/api/login",
                                    {"token": _token(cfg)})
        assert status == 200
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        csrf = json.loads(body)["csrf"]
        replay = {"Cookie": cookie, "Idempotency-Key": "pause-once"}
        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers={**replay, "X-CSRF-Token": csrf})
        assert status == 200
        # Same cookie and idempotency key, but no CSRF proof: not a replay.
        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers=replay)
        assert status == 403
        assert calls == [("pause_scope", {"scope": "s"})]
    finally:
        srv.stop()


def test_concurrent_mutations_are_capped():
    tmp = tempfile.mkdtemp()
    entered = threading.Event()
    gate = threading.Event()

    def control(kind, **params):
        entered.set()
        assert gate.wait(5)
        future = concurrent.futures.Future()
        future.set_result({"ok": True})
        return future

    cfg, srv, base = _start(tmp, control=control, api_max_concurrent=1)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    first: list[int] = []

    def slow_request():
        first.append(_req(base, "POST", "/api/scopes/s/pause", {},
                          headers=auth)[0])

    thread = threading.Thread(target=slow_request)
    thread.start()
    try:
        assert entered.wait(5)
        status, headers, body = _req(base, "POST", "/api/scopes/s/resume", {},
                                     headers=auth)
        assert status == 429
        assert json.loads(body)["code"] == "busy"
        assert headers.get("X-Request-ID")
        assert json.loads(body)["request_id"] == headers["X-Request-ID"]
        gate.set()
        thread.join(5)
        assert first == [200]
    finally:
        gate.set()
        thread.join(5)
        srv.stop()


def test_dry_run_previews_without_submitting():
    tmp = tempfile.mkdtemp()
    calls: list[tuple[str, dict]] = []
    ops = _FakeRunnerOps()
    cfg, srv, base = _start(tmp, control=_fake_control(calls), runner_ops=ops)
    auth = {"Authorization": f"Bearer {_token(cfg)}"}
    unit = "actions.runner.owner-repo.runner.service"
    try:
        status, _, body = _req(base, "POST", "/api/scopes/s/pause?dry_run=1",
                               {}, headers=auth)
        assert status == 200
        assert json.loads(body)["dry_run"] is True
        assert calls == []

        status, _, _ = _req(base, "POST",
                            f"/api/units/{unit}/stop?dry_run=1", {},
                            headers=auth)
        assert status == 200
        assert calls == []

        status, _, _ = _req(base, "POST", "/api/scopes/s/target?dry_run=1",
                            {"target": 99}, headers=auth)
        assert status == 400

        status, _, _ = _req(base, "POST", "/api/runners?dry_run=1",
                            {"scope": "s", "name": "r"}, headers=auth)
        assert status == 200
        assert ops.calls == []
    finally:
        srv.stop()


def test_tls_serves_https_when_configured():
    if not shutil.which("openssl"):
        return
    tmp = tempfile.mkdtemp()
    cert = os.path.join(tmp, "cert.pem")
    key = os.path.join(tmp, "key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", key,
         "-out", cert, "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1"],
        check=True, capture_output=True)
    cfg = _mk_cfg(tmp)
    cfg = dataclasses.replace(
        cfg, web=dataclasses.replace(cfg.web, tls_cert_file=cert,
                                    tls_key_file=key))
    srv = WebServer(cfg)
    addrs = srv.start()
    assert addrs
    host, port = addrs[0]
    try:
        assert srv.scheme == "https"
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(f"https://{host}:{port}/api/healthz",
                                    context=ctx, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True
        # A login over direct TLS marks the session cookie Secure.
        req = urllib.request.Request(
            f"https://{host}:{port}/api/login",
            data=json.dumps({"token": _token(cfg)}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
            assert "Secure" in resp.headers.get("Set-Cookie", "")
    finally:
        srv.stop()


def test_v1_path_alias():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        status, _, body = _req(base, "GET", "/api/v1/status",
                               headers={"Authorization": f"Bearer {_token(cfg)}"})
        assert status == 200
        assert "daemon" in json.loads(body)
    finally:
        srv.stop()


def test_json_content_type_required_for_bodies():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    try:
        status, _, _ = _req(base, "POST", "/api/scopes/s/pause", {},
                            headers={"Authorization": f"Bearer {_token(cfg)}",
                                     "Content-Type": "text/plain"})
        assert status == 415
    finally:
        srv.stop()


def test_request_id_openapi_and_capabilities():
    tmp = tempfile.mkdtemp()
    cfg, srv, base = _start(tmp)
    auth = {"Authorization": f"Bearer {_token(cfg)}",
            "X-Request-ID": "req-123"}
    try:
        status, headers, _ = _req(base, "GET", "/api/status", headers=auth)
        assert status == 200
        assert any(k.lower() == "x-request-id" and v == "req-123"
                   for k, v in headers.items())

        status, _, body = _req(base, "GET", "/api/openapi.json", headers=auth)
        assert status == 200
        spec = json.loads(body)
        assert spec["openapi"].startswith("3.1")
        assert "bearerAuth" in spec["components"]["securitySchemes"]
        assert "/api/keys" in spec["paths"]
        assert "/api/v1" in spec["info"]["description"]
        for path, item in spec["paths"].items():
            for name in re.findall(r"\{([^}]+)\}", path):
                params = item.get("parameters", [])
                assert any(p["name"] == name and p["in"] == "path"
                           and p["required"] for p in params), path
        ids = [op["operationId"] for item in spec["paths"].values()
               for method, op in item.items()
               if method in ("get", "post", "put", "patch", "delete")]
        assert len(ids) == len(set(ids)), "operation ids must be unique"
        discard = {p["name"]: p for p in
                   spec["paths"]["/api/runners/{unit}"]["delete"]["parameters"]}
        assert discard["confirm"]["in"] == "query" and discard["confirm"]["required"]
        assert "confirmation_token" in discard
        assert "Idempotency-Key" in discard
        control = {p["name"]: p for p in
                   spec["paths"]["/api/scopes/{scope}/{action}"]["post"]["parameters"]}
        assert "dry_run" in control
        assert "202" in spec["paths"]["/api/runners"]["post"]["responses"]

        status, _, body = _req(base, "GET", "/api/capabilities", headers=auth)
        assert status == 200
        caps = json.loads(body)
        assert caps["scopes"] == ["read", "control", "admin"]
        assert caps["features"]["confirmation_tokens"] is True
        assert caps["api_max_concurrent"] == 4

        status, _, _ = _req(base, "GET", "/api/openapi.json")
        assert status == 401
    finally:
        srv.stop()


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
