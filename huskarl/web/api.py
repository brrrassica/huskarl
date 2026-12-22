"""JSON API for the embedded web UI.

Handlers are pure request/response functions: they never touch systemd or the
network directly. Mutations will go through the daemon's control queue in a
later phase; Phase 0 is auth, setup metadata, gh account discovery, status,
and audit.
"""

from __future__ import annotations

import dataclasses
import json
import math
import subprocess
import time
import urllib.parse
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field

from .. import __version__
from .. import config, config_write
from ..github import GitHubError
from . import audit, gh, openapi
from .auth import API_SCOPES, SESSION_COOKIE, ApiKey, token_ok
from .provision import ProvisionError, runner_name_from_unit, scope_for_unit

_REQUEST_ID: ContextVar[str] = ContextVar("huskarl_request_id", default="")
_DRY_RUN: ContextVar[bool] = ContextVar("huskarl_dry_run", default=False)


@dataclass
class Response:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: list[tuple[str, str]] = field(default_factory=list)


def json_response(status: int, obj, headers=None) -> Response:
    out = list(headers or ())
    rid = _REQUEST_ID.get()
    if rid and not any(k.lower() == "x-request-id" for k, _ in out):
        out.append(("X-Request-ID", rid))
    return Response(
        status,
        json.dumps(obj, sort_keys=True).encode("utf-8"),
        "application/json",
        out,
    )


def _error(status: int, message: str, code: str | None = None,
           headers=None) -> Response:
    obj: dict = {"error": message}
    if code:
        obj["code"] = code
    rid = _REQUEST_ID.get()
    if rid:
        obj["request_id"] = rid
    return json_response(status, obj, headers)


def request_id(headers) -> str:
    """Sanitized caller-supplied request id, or a fresh one."""
    raw = headers.get("X-Request-ID", "") or ""
    clean = "".join(c for c in raw if c.isalnum() or c in "-._")[:128]
    return clean or uuid.uuid4().hex


def _allows(scopes, scope: str) -> bool:
    if "admin" in scopes:
        return True
    if scope == "read":
        return bool(scopes)
    if scope == "control":
        return "control" in scopes
    return scope in scopes


@dataclass(frozen=True)
class Auth:
    """Verified caller identity for one request."""

    kind: str
    sid: str | None = None
    key_id: str = "operator"
    key_name: str = "operator token"
    scopes: tuple[str, ...] = ("admin",)


def _actor(auth: Auth) -> dict:
    return {"key_id": auth.key_id, "key_name": auth.key_name,
            "request_id": _REQUEST_ID.get()}


_PLACEHOLDER = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>huskarl web</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 3rem auto; max-width: 42rem;
         line-height: 1.5; color: #222; }
  code { background: #f2f2f2; padding: 0.1rem 0.3rem; border-radius: 3px; }
</style>
</head>
<body>
<h1>huskarl web</h1>
<p>The web UI bundle is not installed yet. The JSON API is available and
requires the operator token.</p>
<ul>
  <li><code>GET /api/healthz</code> &mdash; unauthenticated liveness</li>
  <li><code>POST /api/login</code> &mdash; <code>{"token": "..."}</code></li>
  <li><code>GET /api/status</code> &mdash; daemon snapshot</li>
</ul>
</body>
</html>
"""


def placeholder_page() -> Response:
    return Response(200, _PLACEHOLDER.encode("utf-8"), "text/html; charset=utf-8")


def _cookies(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            out[name] = value
    return out


def _bearer(headers) -> str | None:
    value = headers.get("Authorization", "") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return None


def _auth(ctx, method: str, headers) -> Auth | Response:
    """Verified caller identity, or an error Response."""
    bearer = _bearer(headers)
    if bearer is not None:
        if token_ok(ctx.token, bearer):
            key = ApiKey(id="operator", name="operator token",
                         scopes=("admin",),
                         rate_limit=ctx.config.web.api_rate_limit)
        else:
            key = ctx.api_keys.verify(bearer) if ctx.api_keys else None
            if key is None:
                return _error(401, "invalid token", "invalid_token")
        limiter = ctx.api_limiter
        limit = key.rate_limit or ctx.config.web.api_rate_limit
        ok, retry = limiter.allow(key.id, limit) if limiter else (True, 0.0)
        if not ok:
            return _error(429, "rate limit exceeded", "rate_limited",
                          [("Retry-After", str(max(1, int(retry + 0.999))))])
        return Auth("bearer", key_id=key.id, key_name=key.name,
                    scopes=tuple(key.scopes))

    sid = _cookies(headers.get("Cookie", "")).get(SESSION_COOKIE)
    if not ctx.sessions.csrf_for(sid):
        return _error(401, "authentication required", "authentication_required")
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        if not ctx.sessions.csrf_ok(sid, headers.get("X-CSRF-Token")):
            return _error(403, "invalid CSRF token", "invalid_csrf")
    return Auth("session", sid=sid, key_id="operator",
                key_name="operator session", scopes=("admin",))


def _required_scope(method: str, path: str) -> str | None:
    """Minimum scope for a route; None means auth is enough."""
    if path.startswith("/api/keys"):
        return "admin"
    if path.startswith("/api/clients"):
        return "admin"
    if path.startswith("/api/setup") or path.startswith("/api/gh/accounts"):
        return "admin"
    if path.startswith("/api/config") or path in (
            "/api/system/daemon-reload", "/api/config/reload"):
        return "admin"
    if path.startswith("/api/runners/") and (
            method == "DELETE" or path.endswith("/discard/preview")):
        return "admin"
    if path in ("/api/logout", "/api/session"):
        return "read"
    if method in ("GET", "HEAD"):
        return "read"
    return "control"


_KNOWN = {
    "/api/logout": {"POST"},
    "/api/session": {"GET"},
    "/api/setup": {"GET", "POST"},
    "/api/gh/accounts": {"GET"},
    "/api/status": {"GET"},
    "/api/plan": {"GET"},
    "/api/runners": {"GET"},
    "/api/budget": {"GET"},
    "/api/budget/refresh": {"POST"},
    "/api/audit": {"GET"},
    "/api/config": {"GET", "PUT"},
    "/api/logs": {"GET"},
    "/api/system/daemon-reload": {"POST"},
    "/api/config/reload": {"POST"},
    "/api/openapi.json": {"GET"},
    "/api/capabilities": {"GET"},
    "/api/keys": {"GET", "POST"},
    "/api/clients": {"GET"},
    "/api/operations": {"GET"},
}


def handle(ctx, method: str, path: str, query: str, body: bytes,
           headers, client_ip: str) -> Response | None:
    """Route an API request; None means "not an API path, serve static"."""
    _REQUEST_ID.set(request_id(headers))
    _DRY_RUN.set(urllib.parse.parse_qs(query).get(
        "dry_run", ["0"])[0].lower() in ("1", "true", "yes"))
    # /api/v1 is the stable alias; /api stays for the existing SPA and clients.
    if path.startswith("/api/v1/"):
        path = "/api/" + path[len("/api/v1/"):]
    if method == "HEAD":
        method = "GET"  # routed like GET; the server omits the response body
    if (path.startswith("/api/") and method in ("POST", "PUT", "PATCH", "DELETE")
            and body):
        ctype = (headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return _error(415, "Content-Type must be application/json",
                          "unsupported_media_type")
    if path == "/api/healthz":
        if method not in ("GET", "HEAD"):
            return json_response(405, {"error": "method not allowed"})
        return json_response(200, {"ok": True, "service": "huskarl-web",
                                   "version": __version__})
    if path == "/api/login":
        if method != "POST":
            return json_response(405, {"error": "method not allowed"})
        return _login(ctx, body, client_ip, headers)
    if not path.startswith("/api/"):
        return None

    auth = _auth(ctx, method, headers)
    if isinstance(auth, Response):
        return auth
    kind, sid = auth.kind, auth.sid
    required = _required_scope(method, path)
    if required and not _allows(auth.scopes, required):
        if auth.kind == "bearer":
            audit.record(ctx.audit_file, "api:access", target=path,
                         result="denied", client_ip=client_ip,
                         method=method, route=path, **_actor(auth))
        return _error(403, f"{required} scope required", "forbidden")
    if auth.kind == "bearer":
        # Browser sessions poll constantly; record automation access only.
        audit.record(ctx.audit_file, "api:access", target=path,
                     result="authorized", client_ip=client_ip,
                     method=method, route=path, **_actor(auth))

    if path == "/api/openapi.json" and method in ("GET", "HEAD"):
        return json_response(200, openapi.spec())
    if path == "/api/capabilities" and method in ("GET", "HEAD"):
        return json_response(200, {
            "version": __version__,
            "scopes": list(API_SCOPES),
            "api_rate_limit": ctx.config.web.api_rate_limit,
            "api_max_concurrent": ctx.config.web.api_max_concurrent,
            "auth": ["bearer", "session"],
            "features": {
                "api_keys": True,
                "openapi": True,
                "idempotency": True,
                "dry_run": True,
                "operations": True,
                "confirmation_tokens": True,
                "versioned_alias": "/api/v1",
                "tls": bool(ctx.config.web.tls_cert_file
                            and ctx.config.web.tls_key_file),
            },
        })
    if path == "/api/keys":
        if method == "GET":
            return _list_keys(ctx)
        if method == "POST":
            return _create_key(ctx, body, client_ip, auth)
    if path == "/api/clients" and method == "GET":
        return _list_clients(ctx, auth)
    if path.startswith("/api/clients/") and method == "DELETE":
        parts = path.split("/")
        if len(parts) == 4:
            return _revoke_client(ctx, urllib.parse.unquote(parts[3]),
                                  client_ip, auth)
    if path.startswith("/api/keys/"):
        parts = path.split("/")
        if len(parts) == 4 and method == "DELETE":
            return _revoke_key(ctx, urllib.parse.unquote(parts[3]),
                               client_ip, auth)
        if len(parts) == 5 and parts[4] == "rotate" and method == "POST":
            return _rotate_key(ctx, urllib.parse.unquote(parts[3]),
                               client_ip, auth)

    if path == "/api/runners" and method == "POST":
        return _create_runner(ctx, body, client_ip, auth)
    if path.startswith("/api/runners/") and method == "POST":
        parts = path.split("/")
        if len(parts) == 5:
            unit = urllib.parse.unquote(parts[3])
            if parts[4] == "activate":
                return _activate_runner(ctx, unit, body, client_ip, auth)
            if parts[4] == "deactivate":
                return _deactivate_runner(ctx, unit, client_ip, auth)
        if len(parts) == 6 and parts[4] == "discard" and parts[5] == "preview":
            unit = urllib.parse.unquote(parts[3])
            return _preview_discard(ctx, unit, client_ip, auth)
    if path.startswith("/api/runners/") and method == "DELETE":
        parts = path.split("/")
        if len(parts) == 4:
            unit = urllib.parse.unquote(parts[3])
            params = urllib.parse.parse_qs(query)
            confirm = params.get("confirm", [""])[0]
            token = (params.get("confirmation_token", [""])[0]
                     or headers.get("X-Confirmation-Token", "") or "")
            return _discard_runner(ctx, unit, confirm, token, client_ip, auth)
    if path in ("/api/jobs", "/api/operations") and method == "GET":
        jobs = ctx.jobs.list() if ctx.jobs else []
        if path == "/api/operations":
            return json_response(200, {"operations": jobs})
        return json_response(200, {"jobs": jobs})
    if path.startswith("/api/operations/"):
        parts = path.split("/")
        if len(parts) == 4 and method == "GET":
            job = ctx.jobs.get(parts[3]) if ctx.jobs else None
            if job is None:
                return json_response(404, {"error": "unknown operation"})
            return json_response(200, {"operation": job})
        if len(parts) == 5 and parts[4] == "cancel" and method == "POST":
            ok = ctx.jobs.cancel(parts[3]) if ctx.jobs else False
            return json_response(200 if ok else 404, {"ok": ok})
    if path.startswith("/api/jobs/"):
        parts = path.split("/")
        if len(parts) == 4 and method == "GET":
            job = ctx.jobs.get(parts[3]) if ctx.jobs else None
            if job is None:
                return json_response(404, {"error": "unknown job"})
            return json_response(200, {"job": job})
        if len(parts) == 5 and parts[4] == "cancel" and method == "POST":
            ok = ctx.jobs.cancel(parts[3]) if ctx.jobs else False
            return json_response(200 if ok else 404, {"ok": ok})

    if path.startswith("/api/units/") and method == "POST":
        parts = path.split("/")
        if len(parts) == 5 and parts[4] in ("start", "stop", "enable", "disable"):
            unit = urllib.parse.unquote(parts[3])
            return _control(ctx, f"{parts[4]}_unit", client_ip,
                            {"unit": unit}, auth)
    if path.startswith("/api/scopes/") and method == "POST":
        parts = path.split("/")
        if len(parts) == 5:
            scope = urllib.parse.unquote(parts[3])
            action = parts[4]
            if action in ("pause", "resume", "unpin", "drain"):
                return _control(ctx, f"{action}_scope", client_ip,
                                {"scope": scope}, auth)
            if action == "target":
                data = _json_body(body)
                if isinstance(data, Response):
                    return data
                return _control(ctx, "set_scope_target", client_ip,
                                {"scope": scope, "target": data.get("target")},
                                auth)

    if path in _KNOWN and method not in _KNOWN[path]:
        return json_response(405, {"error": "method not allowed"})

    if path == "/api/system/daemon-reload":
        return _control(ctx, "daemon_reload", client_ip, {}, auth)
    if path == "/api/config/reload":
        return _control(ctx, "reload_config", client_ip, {}, auth)
    if path == "/api/logout":
        return _logout(ctx, kind, sid, client_ip)
    if path == "/api/config":
        if method == "GET":
            return _read_config(ctx)
        return _write_config(ctx, body, client_ip, auth)
    if path == "/api/logs":
        return _logs(query)
    if path == "/api/session":
        csrf = ctx.sessions.csrf_for(sid) if kind == "session" else None
        return json_response(200, {"csrf": csrf, "kind": kind,
                                   "gh_host": ctx.config.web.gh_host,
                                   "gh_account": ctx.config.web.gh_account})
    if path == "/api/setup":
        if method == "POST":
            return _save_setup(ctx, body, client_ip, auth)
        return _setup(ctx)
    if path == "/api/gh/accounts":
        return _gh_accounts(ctx)
    if path == "/api/status":
        snapshot = ctx.snapshot() if ctx.snapshot else {}
        return json_response(200, {
            "version": __version__,
            "web": {"bind": list(ctx.config.web.bind),
                    "port": ctx.config.web.port},
            "daemon": snapshot,
        })
    if path == "/api/plan":
        last = _last_tick(ctx)
        plan = last.get("plan")
        return json_response(200, {
            "available": plan is not None,
            "at": last.get("at"),
            "plan": plan,
        })
    if path == "/api/runners":
        return _runners(ctx)
    if path == "/api/budget":
        last = _last_tick(ctx)
        budget = last.get("budget") or {"remaining": 0, "limit": 0}
        return json_response(200, {
            "remaining": budget.get("remaining", 0),
            "limit": budget.get("limit", 0),
            "at": last.get("at"),
        })
    if path == "/api/budget/refresh":
        if ctx.budget_refresh is None:
            return json_response(503, {"error": "budget refresh unavailable"})
        try:
            result = ctx.budget_refresh()
        except GitHubError as exc:
            return json_response(502, {"error": str(exc)})
        return json_response(200, result)
    if path == "/api/audit":
        limit_raw = urllib.parse.parse_qs(query).get("limit", ["100"])[0]
        try:
            limit = max(1, min(500, int(limit_raw)))
        except ValueError:
            limit = 100
        return json_response(200, {"entries": audit.tail(ctx.audit_file, limit)})
    return json_response(404, {"error": "not found"})


def _serves_tls(ctx) -> bool:
    web = ctx.config.web
    return bool(web.tls_cert_file and web.tls_key_file)


def _login(ctx, body: bytes, client_ip: str, headers=None) -> Response:
    if ctx.limiter.blocked(client_ip):
        audit.record(ctx.audit_file, "login", result="throttled",
                     client_ip=client_ip, gh_account=ctx.config.web.gh_account)
        return json_response(429, {"error": "too many attempts; try again later"})
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return json_response(400, {"error": "invalid JSON"})
    token = data.get("token") if isinstance(data, dict) else None
    if not token_ok(ctx.token, token):
        ctx.limiter.fail(client_ip)
        audit.record(ctx.audit_file, "login", result="fail",
                     client_ip=client_ip, gh_account=ctx.config.web.gh_account)
        return json_response(401, {"error": "invalid token"})

    ctx.limiter.reset(client_ip)
    user_agent = (headers.get("User-Agent", "") if headers else "")
    sid, csrf = ctx.sessions.create(client_ip=client_ip,
                                   user_agent=user_agent)
    audit.record(ctx.audit_file, "login", result="ok", client_ip=client_ip,
                 gh_account=ctx.config.web.gh_account)
    # Mark the cookie `Secure` only when the daemon itself serves TLS. The
    # default deployment is plain HTTP on a LAN or Tailscale address; behind
    # a TLS-terminating proxy the daemon cannot know the browser's scheme.
    secure = "; Secure" if _serves_tls(ctx) else ""
    cookie = f"{SESSION_COOKIE}={sid}; HttpOnly; SameSite=Strict; Path=/{secure}"
    return json_response(200, {"ok": True, "csrf": csrf},
                         headers=[("Set-Cookie", cookie)])


def _logout(ctx, kind: str, sid: str | None, client_ip: str) -> Response:
    if kind == "session":
        ctx.sessions.drop(sid)
    audit.record(ctx.audit_file, "logout", client_ip=client_ip,
                 gh_account=ctx.config.web.gh_account)
    secure = "; Secure" if _serves_tls(ctx) else ""
    cookie = (f"{SESSION_COOKIE}=; Max-Age=0; HttpOnly; SameSite=Strict; "
              f"Path=/{secure}")
    return json_response(200, {"ok": True}, headers=[("Set-Cookie", cookie)])


def _setup(ctx) -> Response:
    web = ctx.config.web
    return json_response(200, {
        "configured": bool(web.gh_account),
        "gh_host": web.gh_host,
        "gh_account": web.gh_account,
        "gh_config_dir": web.gh_config_dir,
        "bind": list(web.bind),
        "port": web.port,
        "token_file": web.token_file,
        "audit_file": web.audit_file,
        "runner_root": web.runner_root,
        "runner_user": web.runner_user,
        "runner_version": web.runner_version,
    })


_SETUP_TEXT_FIELDS = ("gh_host", "gh_account", "gh_config_dir",
                      "runner_root", "runner_user", "runner_version")


def _save_setup(ctx, body: bytes, client_ip: str,
                auth: Auth | None = None) -> Response:
    """Persist first-run settings from the onboarding wizard."""
    path = ctx.config_path
    if not path:
        return json_response(503, {"error": "config path unavailable"})
    data = _json_body(body)
    if isinstance(data, Response):
        return data

    changes: dict = {}
    for key in _SETUP_TEXT_FIELDS:
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, str):
            return json_response(400, {"error": f"{key} must be a string"})
        changes[key] = value.strip()
    if "bind" in data:
        bind = data["bind"]
        if (not isinstance(bind, list) or not bind
                or not all(isinstance(b, str) and b.strip() for b in bind)):
            return json_response(400, {"error": "bind must be a non-empty list of addresses"})
        changes["bind"] = tuple(dict.fromkeys(b.strip() for b in bind))
    if "port" in data:
        port = data["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return json_response(400, {"error": "port must be between 1 and 65535"})
        changes["port"] = port
    if not changes:
        return json_response(400, {"error": "nothing to update"})
    for required in ("gh_host", "gh_account", "runner_root", "runner_user"):
        if required in changes and not changes[required]:
            return json_response(400, {"error": f"{required} cannot be empty"})

    try:
        def mutate(current):
            new_web = dataclasses.replace(current.web, **changes)
            return dataclasses.replace(current, web=new_web)
        config_write.update_config(path, mutate)
    except config.ConfigError as exc:
        return json_response(400, {"error": str(exc)})
    except OSError as exc:
        return json_response(500, {"error": f"cannot write config: {exc}"})

    reload_result = None
    if ctx.control is not None:
        try:
            reload_result = ctx.control("reload_config").result(timeout=20)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            reload_result = {"ok": False, "error": str(exc)}
    ok = not isinstance(reload_result, dict) or reload_result.get("ok", True)
    audit.record(ctx.audit_file, "setup:save", target=path, client_ip=client_ip,
                 gh_account=changes.get("gh_account", ctx.config.web.gh_account),
                 result="ok" if ok else "fail",
                 params={"keys": sorted(changes)},
                 **(_actor(auth) if auth is not None else {}))
    return json_response(200 if ok else 409, {
        "ok": bool(ok),
        "reload": reload_result,
        "restart_required": "bind" in changes or "port" in changes,
    })


def _gh_accounts(ctx) -> Response:
    accounts = gh.list_accounts(path=gh.hosts_path(ctx.gh_config_dir))
    status = gh.auth_status(ctx.config.web.gh_host, config_dir=ctx.gh_config_dir)
    return json_response(200, {
        "accounts": [
            {"host": a.host, "account": a.account, "active": a.active}
            for a in accounts
        ],
        "status": status,
    })


def _read_config(ctx) -> Response:
    path = ctx.config_path
    if not path:
        return json_response(503, {"error": "config path unavailable"})
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        return json_response(500, {"error": f"cannot read config: {exc}"})
    return json_response(200, {"path": path, "text": text})


def _write_config(ctx, body: bytes, client_ip: str,
                  auth: Auth | None = None) -> Response:
    path = ctx.config_path
    if not path:
        return json_response(503, {"error": "config path unavailable"})
    data = _json_body(body)
    if isinstance(data, Response):
        return data
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return json_response(400, {"error": "text is required"})
    try:
        config_write.write_text(path, text)
    except config.ConfigError as exc:
        return json_response(400, {"error": str(exc)})
    except OSError as exc:
        return json_response(500, {"error": f"cannot write config: {exc}"})

    reload_result = None
    if ctx.control is not None:
        try:
            reload_result = ctx.control("reload_config").result(timeout=20)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            reload_result = {"ok": False, "error": str(exc)}
    ok = not isinstance(reload_result, dict) or reload_result.get("ok", True)
    audit.record(ctx.audit_file, "config:write", target=path,
                 client_ip=client_ip, gh_account=ctx.config.web.gh_account,
                 result="ok" if ok else "fail", params={"bytes": len(text)},
                 **(_actor(auth) if auth is not None else {}))
    return json_response(200 if ok else 409,
                         {"ok": bool(ok), "reload": reload_result})


def _journal(lines: int) -> str:
    cp = subprocess.run(
        ["journalctl", "-u", "huskarl", "--no-pager", "-n", str(lines),
         "-o", "short-iso"],
        capture_output=True, text=True, timeout=10, check=False)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or "journalctl failed").strip())
    return cp.stdout


def _logs(query: str) -> Response:
    raw = urllib.parse.parse_qs(query).get("lines", ["200"])[0]
    try:
        lines = max(1, min(2000, int(raw)))
    except ValueError:
        lines = 200
    try:
        text = _journal(lines)
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return json_response(503, {"error": f"log unavailable: {exc}"})
    return json_response(200, {"text": text, "lines": lines})


def _json_body(body: bytes) -> dict | Response:
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return json_response(400, {"error": "invalid JSON"})
    if not isinstance(data, dict):
        return json_response(400, {"error": "expected a JSON object"})
    return data


def _preview_control(ctx, kind: str, params: dict) -> Response:
    """Validate a control request without submitting it to the daemon."""
    unit = params.get("unit")
    if kind.endswith("_unit"):
        known = {u for scope in ctx.config.scopes for u in scope.runner_units}
        if unit not in known:
            return json_response(400, {"error": f"unknown runner unit: {unit!r}"})
    if kind.endswith("_scope") or kind == "set_scope_target":
        try:
            scope = ctx.config.scope_by_name(params.get("scope"))
        except KeyError:
            return json_response(400, {"error": "unknown scope"})
        if kind == "set_scope_target":
            target = params.get("target")
            if (isinstance(target, bool) or not isinstance(target, int)
                    or not 0 <= target <= scope.total_runners):
                return json_response(400, {
                    "error": f"target must be between 0 and {scope.total_runners}"})
    return json_response(200, {"ok": True, "dry_run": True, "kind": kind,
                               "params": params})


def _control(ctx, kind: str, client_ip: str, params: dict,
             auth: Auth | None = None) -> Response:
    """Submit a mutation to the daemon and wait briefly for its result."""
    target = params.get("unit") or params.get("scope") or ""
    actor = _actor(auth) if auth is not None else {}
    if _DRY_RUN.get():
        return _preview_control(ctx, kind, params)
    if ctx.control is None:
        return json_response(503, {"error": "control API unavailable"})
    future = ctx.control(kind, **params)
    try:
        result = future.result(timeout=20)
    except TimeoutError:
        audit.record(ctx.audit_file, f"control:{kind}", target=target,
                     result="pending", client_ip=client_ip,
                     gh_account=ctx.config.web.gh_account, params=params,
                     **actor)
        return json_response(202, {"status": "accepted",
                                   "message": "command is still running"})
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        audit.record(ctx.audit_file, f"control:{kind}", target=target,
                     result="error", client_ip=client_ip,
                     gh_account=ctx.config.web.gh_account, params=params,
                     **actor)
        return json_response(400, {"error": str(exc)})

    ok = bool(result.get("ok", True)) if isinstance(result, dict) else bool(result)
    audit.record(ctx.audit_file, f"control:{kind}", target=target,
                 result="ok" if ok else "fail", client_ip=client_ip,
                 gh_account=ctx.config.web.gh_account, params=params, **actor)
    payload = result if isinstance(result, dict) else {"ok": ok}
    return json_response(200 if ok else 409, payload)


def _jobs_unavailable() -> Response:
    return json_response(503, {"error": "job runner unavailable"})


def _job_accepted(job) -> Response:
    snapshot = job.snapshot()
    return json_response(202, {"status": "accepted", "job": snapshot,
                               "operation_id": snapshot.get("id")})


def _audit_job(ctx, action: str, target: str, client_ip: str, params: dict,
               auth: Auth | None = None) -> None:
    actor = _actor(auth) if auth is not None else {}
    audit.record(ctx.audit_file, action, target=target, client_ip=client_ip,
                 gh_account=ctx.config.web.gh_account, params=params, **actor)


def _create_runner(ctx, body: bytes, client_ip: str,
                   auth: Auth | None = None) -> Response:
    if ctx.runner_ops is None:
        return _jobs_unavailable()
    data = _json_body(body)
    if isinstance(data, Response):
        return data
    scope = data.get("scope")
    name = data.get("name")
    labels = data.get("labels") or []
    if not isinstance(scope, str) or not scope:
        return json_response(400, {"error": "scope is required"})
    if not isinstance(name, str) or not name:
        return json_response(400, {"error": "name is required"})
    if not isinstance(labels, list):
        return json_response(400, {"error": "labels must be a list"})
    if _DRY_RUN.get():
        return json_response(200, {"ok": True, "dry_run": True,
                                   "action": "create", "scope": scope,
                                   "name": name, "labels": labels})
    try:
        job = ctx.runner_ops.create(scope, name, labels)
    except ProvisionError as exc:
        return json_response(400, {"error": str(exc)})
    _audit_job(ctx, "job:create", name, client_ip,
               {"scope": scope, "labels": labels}, auth)
    return _job_accepted(job)


def _activate_runner(ctx, unit: str, body: bytes, client_ip: str,
                     auth: Auth | None = None) -> Response:
    if ctx.runner_ops is None:
        return _jobs_unavailable()
    data = _json_body(body)
    if isinstance(data, Response):
        return data
    scope = data.get("scope")
    if not scope:
        scope = next((s.name for s in ctx.config.scopes
                      if unit in s.runner_units), None)
    if not isinstance(scope, str) or not scope:
        return json_response(400, {"error": "scope is required for an unconfigured unit"})
    labels = data.get("labels") or []
    if not isinstance(labels, list):
        return json_response(400, {"error": "labels must be a list"})
    # Dotted runner names need the owning scope to un-truncate the name.
    scope_obj = next((s for s in ctx.config.scopes if s.name == scope), None)
    name = runner_name_from_unit(unit, scope_obj)
    if not name:
        return json_response(400, {"error": "cannot derive runner name from unit"})
    if _DRY_RUN.get():
        return json_response(200, {"ok": True, "dry_run": True,
                                   "action": "activate", "unit": unit,
                                   "scope": scope, "labels": labels})
    try:
        job = ctx.runner_ops.activate(scope, name, labels, unit=unit)
    except ProvisionError as exc:
        return json_response(400, {"error": str(exc)})
    _audit_job(ctx, "job:activate", unit, client_ip, {"scope": scope}, auth)
    return _job_accepted(job)


def _deactivate_runner(ctx, unit: str, client_ip: str,
                       auth: Auth | None = None) -> Response:
    stopped = _control(ctx, "stop_unit", client_ip, {"unit": unit}, auth)
    if stopped.status != 200:
        return stopped
    return _control(ctx, "disable_unit", client_ip, {"unit": unit}, auth)


def _preview_discard(ctx, unit: str, client_ip: str, auth: Auth) -> Response:
    """Issue a short-lived, one-time token for discarding one runner."""
    if ctx.runner_ops is None:
        return _jobs_unavailable()
    # Dotted runner names need the owning scope to un-truncate the name.
    name = runner_name_from_unit(unit, scope_for_unit(ctx.config, unit))
    if not name:
        return json_response(400, {"error": "cannot derive runner name from unit"})
    if ctx.confirmations is None:
        return json_response(503, {"error": "confirmation store unavailable"})
    token, ttl = ctx.confirmations.issue("discard", unit, auth.key_id)
    _audit_job(ctx, "preview:discard", unit, client_ip, {"runner": name}, auth)
    return json_response(200, {
        "ok": True,
        "action": "discard",
        "unit": unit,
        "runner": name,
        "confirm": name,
        "confirmation_token": token,
        "expires_in": int(ttl),
    })


def _discard_runner(ctx, unit: str, confirm: str, token: str,
                    client_ip: str, auth: Auth | None = None) -> Response:
    if ctx.runner_ops is None:
        return _jobs_unavailable()
    if not confirm:
        return json_response(400, {"error": "confirm=<runner name> is required"})
    # Dotted runner names need the owning scope to un-truncate the name.
    name = runner_name_from_unit(unit, scope_for_unit(ctx.config, unit))
    if not name or confirm != name:
        return json_response(
            400, {"error": "confirmation must exactly match the runner name"})
    if _DRY_RUN.get():
        return json_response(200, {"ok": True, "dry_run": True,
                                   "action": "discard", "unit": unit,
                                   "confirm": confirm})
    actor = auth.key_id if auth is not None else ""
    if (ctx.confirmations is None
            or not ctx.confirmations.consume(token, "discard", unit, actor)):
        return json_response(428, {
            "error": ("a valid confirmation token is required; preview the "
                      "discard first"),
            "code": "confirmation_required",
            "preview": f"/api/runners/{urllib.parse.quote(unit, safe='')}"
                       "/discard/preview",
        })
    job = ctx.runner_ops.discard(unit, confirm)
    _audit_job(ctx, "job:discard", unit, client_ip, {"confirm": confirm}, auth)
    return _job_accepted(job)


def _last_tick(ctx) -> dict:
    snapshot = ctx.snapshot() if ctx.snapshot else {}
    last = snapshot.get("last_tick")
    return last if isinstance(last, dict) else {}


def _runners(ctx) -> Response:
    """Configured units joined with observed state, plus orphaned units."""
    snapshot = ctx.snapshot() if ctx.snapshot else {}
    installed = set(snapshot.get("installed_units") or ())
    configured: list[dict] = []
    for scope in snapshot.get("scopes") or ():
        for unit in scope.get("runner_units") or ():
            configured.append({"unit": unit, "scope": scope.get("name")})

    observed: dict[str, dict] = {}
    for scope in _last_tick(ctx).get("scopes") or ():
        for entry in scope.get("units") or ():
            observed[entry.get("unit", "")] = {
                "state": entry.get("state", ["unknown", "unknown"]),
                "running": bool(entry.get("running")),
                "busy": bool(entry.get("busy")),
            }
    for item in configured:
        info = observed.get(item["unit"], {})
        item.update({
            "installed": item["unit"] in installed,
            "running": info.get("running", False),
            "busy": info.get("busy", False),
            "state": info.get("state", ["unknown", "unknown"]),
        })

    configured_units = {item["unit"] for item in configured}
    return json_response(200, {
        "configured": configured,
        "installed": sorted(installed),
        "orphans": sorted(installed - configured_units),
    })


def _keys_unavailable() -> Response:
    return json_response(503, {"error": "API key store unavailable"})


def _list_keys(ctx) -> Response:
    if ctx.api_keys is None:
        return _keys_unavailable()
    return json_response(200, {"keys": ctx.api_keys.list()})


def _create_key(ctx, body: bytes, client_ip: str, auth: Auth) -> Response:
    if ctx.api_keys is None:
        return _keys_unavailable()
    data = _json_body(body)
    if isinstance(data, Response):
        return data
    name = data.get("name")
    scopes = data.get("scopes")
    if not isinstance(name, str) or not name.strip():
        return json_response(400, {"error": "name is required"})
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        return json_response(400, {"error": "scopes must be a list of strings"})
    expires_at = data.get("expires_at")
    if expires_at is not None and (isinstance(expires_at, bool)
                                   or not isinstance(expires_at, (int, float))
                                   or not math.isfinite(expires_at)):
        return json_response(400, {"error": "expires_at must be an epoch timestamp"})
    expires_days = data.get("expires_days")
    if expires_days is not None:
        if (isinstance(expires_days, bool)
                or not isinstance(expires_days, (int, float))
                or not math.isfinite(expires_days)
                or expires_days <= 0):
            return json_response(400, {"error": "expires_days must be positive"})
        expires_at = time.time() + float(expires_days) * 86400
    if expires_at is not None and expires_at <= time.time():
        return json_response(400, {"error": "expires_at must be in the future"})
    rate_limit = data.get("rate_limit", ctx.config.web.api_rate_limit)
    if isinstance(rate_limit, bool) or not isinstance(rate_limit, int):
        return json_response(400, {"error": "rate_limit must be an integer"})
    try:
        record, secret = ctx.api_keys.create(
            name, scopes, expires_at=expires_at, rate_limit=rate_limit)
    except ValueError as exc:
        return json_response(400, {"error": str(exc)})
    audit.record(ctx.audit_file, "apikey:create", target=record["id"],
                 client_ip=client_ip, gh_account=ctx.config.web.gh_account,
                 params={"name": record["name"], "scopes": record["scopes"]},
                 **_actor(auth))
    return json_response(201, {"ok": True, "key": record, "secret": secret})


def _revoke_key(ctx, key_id: str, client_ip: str, auth: Auth) -> Response:
    if ctx.api_keys is None:
        return _keys_unavailable()
    if not ctx.api_keys.revoke(key_id):
        return json_response(404, {"error": "unknown API key"})
    audit.record(ctx.audit_file, "apikey:revoke", target=key_id,
                 client_ip=client_ip, gh_account=ctx.config.web.gh_account,
                 **_actor(auth))
    return json_response(200, {"ok": True, "id": key_id, "revoked": True})


def _rotate_key(ctx, key_id: str, client_ip: str, auth: Auth) -> Response:
    if ctx.api_keys is None:
        return _keys_unavailable()
    rotated = ctx.api_keys.rotate(key_id)
    if rotated is None:
        return json_response(404, {"error": "unknown, revoked or expired API key"})
    record, secret = rotated
    audit.record(ctx.audit_file, "apikey:rotate", target=key_id,
                 client_ip=client_ip, gh_account=ctx.config.web.gh_account,
                 **_actor(auth))
    return json_response(200, {"ok": True, "key": record, "secret": secret})


def _list_clients(ctx, auth: Auth) -> Response:
    sessions = ctx.sessions.list()
    current = ctx.sessions.client_id(auth.sid) if auth.sid else None
    for entry in sessions:
        entry["current"] = entry["id"] == current
    now = time.time()
    keys = ctx.api_keys.list() if ctx.api_keys else []
    active_keys = sum(
        1 for key in keys
        if not key.get("revoked_at")
        and (key.get("expires_at") is None or key["expires_at"] > now))
    return json_response(200, {"sessions": sessions,
                               "active_api_keys": active_keys})


def _revoke_client(ctx, client_id: str, client_ip: str,
                   auth: Auth) -> Response:
    current = ctx.sessions.client_id(auth.sid) if auth.sid else None
    if client_id == current:
        return json_response(
            400, {"error": "cannot revoke the current session; sign out instead"})
    if not ctx.sessions.revoke(client_id):
        return json_response(404, {"error": "unknown client"})
    audit.record(ctx.audit_file, "session:revoke", target=client_id,
                 client_ip=client_ip, gh_account=ctx.config.web.gh_account,
                 **_actor(auth))
    return json_response(200, {"ok": True, "id": client_id, "revoked": True})
