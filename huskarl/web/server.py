"""Embedded HTTP server for the huskarl web UI.

Runs inside the daemon but is deliberately decoupled from it: the daemon
passes a `snapshot` callable and the server only reads configuration and
serves requests. One ThreadingHTTPServer is started per configured bind
address (``"tailscale"`` resolves to the Tailscale IPv4 and ``"lan"`` to the
primary LAN IPv4 at start time).
"""

from __future__ import annotations

import hashlib
import http.server
import mimetypes
import os
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse

from .. import log
from ..config import Config
from . import api
from .auth import (
    SESSION_COOKIE,
    ApiKeyStore,
    ConcurrencyLimiter,
    ConfirmationStore,
    LoginLimiter,
    RequestLimiter,
    SessionStore,
    load_or_create_token,
    token_ok,
)

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_MAX_BODY = 1 << 20


class IdempotencyStore:
    """Short-lived cache of mutation responses, keyed by caller + header."""

    def __init__(self, ttl: float = 600.0, keep: int = 200) -> None:
        self._ttl = ttl
        self._keep = keep
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[float, api.Response]] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._entries.items() if exp <= now]
        for key in expired:
            del self._entries[key]
        while len(self._entries) > self._keep:
            oldest = min(self._entries, key=lambda k: self._entries[k][0])
            del self._entries[oldest]

    def get(self, actor: str, key: str) -> api.Response | None:
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            hit = self._entries.get((actor, key))
            return hit[1] if hit else None

    def put(self, actor: str, key: str, response: api.Response) -> None:
        # Only successful mutations are replayable; an error or busy refusal
        # must be retried for real.
        if not 200 <= response.status < 300:
            return
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            self._entries[(actor, key)] = (now + self._ttl, response)


def _actor_fingerprint(headers) -> str:
    """Stable caller id without keeping the credential itself."""
    raw = (headers.get("Authorization", "")
           or headers.get("Cookie", "") or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cookie_session(headers) -> str | None:
    for part in (headers.get("Cookie", "") or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == SESSION_COOKIE:
            return value
    return None


def _credential_valid(ctx, headers) -> bool:
    """Re-check auth before replaying a cached mutation response.

    A revoked key must not keep replaying an old success, so the cache is only
    consulted while the presented credential still authenticates.
    """
    raw = headers.get("Authorization", "") or ""
    if raw.lower().startswith("bearer "):
        bearer = raw[7:].strip()
        if token_ok(ctx.token, bearer):
            return True
        return ctx.api_keys is not None and ctx.api_keys.verify(bearer) is not None
    sid = _cookie_session(headers)
    # A replay is a mutation, so it must carry the same CSRF proof as the
    # original request; a bare cookie is not enough.
    return bool(sid and ctx.sessions.csrf_ok(sid, headers.get("X-CSRF-Token")))


class Context:
    """Per-server request context shared by all handler threads.

    Config is read through a getter because the daemon can reload huskarl.toml
    while the server is running.
    """

    def __init__(self, get_config, token: str, sessions: SessionStore,
                 limiter: LoginLimiter, snapshot=None, control=None,
                 jobs=None, runner_ops=None, config_path=None,
                 budget_refresh=None, api_keys: ApiKeyStore | None = None,
                 api_limiter: RequestLimiter | None = None) -> None:
        self._get_config = get_config
        self.token = token
        self.sessions = sessions
        self.limiter = limiter
        self.api_keys = api_keys
        self.api_limiter = api_limiter or RequestLimiter()
        self.idempotency = IdempotencyStore()
        self.confirmations = ConfirmationStore()
        self.mutations = ConcurrencyLimiter(
            get_config().web.api_max_concurrent)
        self.snapshot = snapshot
        self.control = control
        self.jobs = jobs
        self.runner_ops = runner_ops
        self.config_path = config_path
        self.budget_refresh = budget_refresh

    @property
    def config(self) -> Config:
        return self._get_config()

    @property
    def audit_file(self) -> str:
        return self.config.web.audit_file

    @property
    def gh_config_dir(self) -> str | None:
        return self.config.web.gh_config_dir or None


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "huskarl"
    sys_version = ""

    @property
    def ctx(self) -> Context:
        return self.server.ctx  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # never log bodies or tokens
        log.debug("web: " + fmt % args)

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")

    def _read_body(self) -> bytes | None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            return None
        if length < 0 or length > _MAX_BODY:
            return None
        return self.rfile.read(length) if length else b""

    def _dispatch(self, method: str) -> None:
        mutating = method in ("POST", "PUT", "PATCH", "DELETE")
        if mutating and not self.ctx.mutations.acquire():
            rid = api.request_id(self.headers)
            self._send(api.json_response(
                429, {"error": "too many concurrent mutations", "code": "busy",
                      "request_id": rid},
                [("Retry-After", "1"), ("X-Request-ID", rid)]))
            return
        try:
            self._dispatch_inner(method)
        finally:
            if mutating:
                self.ctx.mutations.release()

    def _dispatch_inner(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        body = self._read_body() if method in ("POST", "PUT", "DELETE") else b""
        if body is None:
            self._send(api.json_response(413, {"error": "request body too large"}))
            return
        client_ip = self.client_address[0] if self.client_address else ""
        idem_raw = (self.headers.get("Idempotency-Key", "") or "").strip()
        if len(idem_raw) > 128:
            idem_raw = ""
        # Scope the key to the operation so one id cannot replay a different
        # endpoint's response. The /api/v1 alias names the same operation.
        idem_path = parsed.path
        if idem_path.startswith("/api/v1/"):
            idem_path = "/api/" + idem_path[len("/api/v1/"):]
        idem = (f"{method} {idem_path}?{parsed.query}:{idem_raw}"
                if idem_raw else "")
        actor = _actor_fingerprint(self.headers)
        if (idem and method in ("POST", "PUT", "DELETE")
                and _credential_valid(self.ctx, self.headers)):
            cached = self.ctx.idempotency.get(actor, idem)
            if cached is not None:
                self._send(cached)
                return
        try:
            resp = api.handle(self.ctx, method, parsed.path, parsed.query,
                              body, self.headers, client_ip)
        except Exception as exc:  # a handler bug must not kill the server thread
            log.error(f"web: unhandled error for {parsed.path}: {exc}")
            resp = api.json_response(500, {"error": "internal error"})
        if resp is not None:
            if idem and method in ("POST", "PUT", "DELETE"):
                self.ctx.idempotency.put(actor, idem, resp)
            self._send(resp, head_only=(method == "HEAD"))
        elif method in ("GET", "HEAD"):
            self._send_static(parsed.path, head_only=(method == "HEAD"))
        else:
            self._send(api.json_response(405, {"error": "method not allowed"}))

    def _send(self, resp: api.Response, head_only: bool = False) -> None:
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.content_type)
        self.send_header("Content-Length", str(len(resp.body)))
        if resp.content_type.startswith("application/json"):
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "no-cache")
        for key, value in resp.headers:
            self.send_header(key, value)
        self._security_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(resp.body)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'",
        )

    def _send_static(self, path: str, head_only: bool = False) -> None:
        root = os.path.realpath(_STATIC_DIR)
        rel = path.lstrip("/") or "index.html"
        target = os.path.realpath(os.path.join(root, rel))
        if not (target == root or target.startswith(root + os.sep)):
            self._send(api.json_response(404, {"error": "not found"}))
            return
        if os.path.isdir(target):
            target = os.path.join(target, "index.html")
        if not os.path.isfile(target) and "." not in os.path.basename(path):
            # SPA history fallback: unknown client route -> index.html.
            target = os.path.join(root, "index.html")
        if not os.path.isfile(target):
            if os.path.basename(path) in ("", "index.html"):
                self._send(api.placeholder_page(), head_only=head_only)
            else:
                self._send(api.json_response(404, {"error": "not found"}))
            return
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        try:
            with open(target, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send(api.json_response(404, {"error": "not found"}))
            return
        self._send(api.Response(200, data, ctype), head_only=head_only)


class _ThreadingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _ThreadingServerV6(_ThreadingServer):
    address_family = socket.AF_INET6


def _tailscale_ip() -> str | None:
    try:
        cp = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                            text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    for line in cp.stdout.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def _lan_ip() -> str | None:
    """Best-effort primary LAN IPv4 (no packets are sent for a UDP connect)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))  # TEST-NET-1; connect() only picks a route
            ip = sock.getsockname()[0]
    except OSError:
        return None
    return None if ip.startswith("127.") else ip


class WebServer:
    """Owns the listener threads; started/stopped by the daemon."""

    def __init__(self, config: Config, snapshot=None, control=None,
                 get_config=None, jobs=None, runner_ops=None,
                 config_path=None, budget_refresh=None) -> None:
        self.config = config
        self._get_config = get_config or (lambda: self.config)
        self.snapshot = snapshot
        self.control = control
        self.jobs = jobs
        self.runner_ops = runner_ops
        self.config_path = config_path
        self.budget_refresh = budget_refresh
        self.token = load_or_create_token(config.web.token_file)
        self.api_keys = ApiKeyStore(config.web.api_key_file)
        self.api_limiter = RequestLimiter()
        self.sessions = SessionStore()
        self.limiter = LoginLimiter()
        self._servers: list[http.server.ThreadingHTTPServer] = []
        self._threads: list[threading.Thread] = []
        self._retry_stop = threading.Event()

    @property
    def addresses(self) -> list[tuple[str, int]]:
        return [srv.server_address[:2] for srv in self._servers]  # type: ignore[misc]

    @property
    def scheme(self) -> str:
        web = self._get_config().web
        return "https" if web.tls_cert_file and web.tls_key_file else "http"

    @staticmethod
    def _bind_addrs(bind: tuple[str, ...]) -> list[str]:
        out: list[str] = []
        for entry in bind:
            entry = entry.strip()
            if entry == "tailscale":
                ip = _tailscale_ip()
                if ip is None:
                    log.warn("web: 'tailscale' bind requested but no Tailscale "
                             "IPv4 address was found; skipping it")
                    continue
                entry = ip
            elif entry == "lan":
                ip = _lan_ip()
                if ip is None:
                    log.warn("web: 'lan' bind requested but no LAN IPv4 "
                             "address was found; skipping it")
                    continue
                entry = ip
            if entry not in out:
                out.append(entry)
        return out

    @staticmethod
    def _pending_binds(bind: tuple[str, ...]) -> list[str]:
        """Special bind entries whose address does not exist yet.

        They are retried in the background after start-up, so a host that
        boots before Tailscale (or its LAN address) comes up still ends up
        listening on the requested address instead of only on loopback.
        """
        pending: list[str] = []
        for entry in bind:
            entry = entry.strip()
            if entry == "tailscale" and _tailscale_ip() is None:
                pending.append(entry)
            elif entry == "lan" and _lan_ip() is None:
                pending.append(entry)
        return pending

    def _bind_one(self, addr: str, port: int, ctx: Context,
                  tls_ctx: ssl.SSLContext | None) -> bool:
        cls = _ThreadingServerV6 if ":" in addr else _ThreadingServer
        try:
            srv = cls((addr, port), _Handler)
            if tls_ctx is not None:
                srv.socket = tls_ctx.wrap_socket(srv.socket,
                                                server_side=True)
        except OSError as exc:
            log.error(f"web: cannot bind {addr}:{port}: {exc}")
            return False
        srv.ctx = ctx  # type: ignore[attr-defined]
        thread = threading.Thread(target=srv.serve_forever,
                                  name=f"huskarl-web-{addr}",
                                  daemon=True)
        thread.start()
        self._servers.append(srv)
        self._threads.append(thread)
        return True

    def _retry_binds(self, pending: list[str], port: int, ctx: Context,
                     tls_ctx: ssl.SSLContext | None) -> None:
        while pending and not self._retry_stop.wait(30):
            for entry in list(pending):
                addr = (_tailscale_ip() if entry == "tailscale"
                        else _lan_ip())
                if addr is None:
                    continue
                if self._bind_one(addr, port, ctx, tls_ctx):
                    log.info(f"web: late-bound {entry} address "
                             f"{addr}:{port}")
                pending.remove(entry)

    def start(self) -> list[tuple[str, int]]:
        ctx = Context(self._get_config, self.token, self.sessions,
                      self.limiter, self.snapshot, self.control,
                      self.jobs, self.runner_ops, self.config_path,
                      self.budget_refresh, api_keys=self.api_keys,
                      api_limiter=self.api_limiter)
        port = self.config.web.port
        tls_ctx: ssl.SSLContext | None = None
        if self.config.web.tls_cert_file and self.config.web.tls_key_file:
            try:
                tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls_ctx.load_cert_chain(self.config.web.tls_cert_file,
                                       self.config.web.tls_key_file)
            except (OSError, ssl.SSLError) as exc:
                log.error(f"web: cannot load TLS certificate: {exc}")
                return []
        self._retry_stop.clear()
        for addr in self._bind_addrs(self.config.web.bind):
            self._bind_one(addr, port, ctx, tls_ctx)
        pending = self._pending_binds(self.config.web.bind)
        if pending:
            threading.Thread(target=self._retry_binds,
                             args=(pending, port, ctx, tls_ctx),
                             name="huskarl-web-retry", daemon=True).start()
        if not self._servers:
            log.error("web: no listening address could be bound")
        return self.addresses

    def stop(self) -> None:
        self._retry_stop.set()
        for srv in self._servers:
            try:
                srv.shutdown()
            except Exception:
                pass
        for srv in self._servers:
            try:
                srv.server_close()
            except Exception:
                pass
        for thread in self._threads:
            thread.join(timeout=5)
        self._servers.clear()
        self._threads.clear()
