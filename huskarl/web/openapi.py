"""Machine-readable description of the huskarl HTTP API.

The spec is intentionally hand-written next to the router: it documents the
contract an LLM tool catalog is generated from, without adding a runtime
dependency.
"""

from __future__ import annotations

import re

from .. import __version__

_PATH_PARAM = re.compile(r"\{([^{}]+)\}")

_READ = "read"
_CONTROL = "control"
_ADMIN = "admin"


def _op(summary: str, tag: str, scope: str = _READ, *, public: bool = False,
        request: str | None = None) -> dict:
    op: dict = {
        "summary": summary,
        "tags": [tag],
        "responses": {
            "200": {"description": "OK"},
            "401": {"$ref": "#/components/responses/Unauthorized"},
            "403": {"$ref": "#/components/responses/Forbidden"},
            "429": {"$ref": "#/components/responses/RateLimited"},
        },
    }
    if public:
        op["security"] = []
    else:
        op["x-required-scope"] = scope
    if request:
        op["requestBody"] = {
            "required": True,
            "content": {"application/json": {
                "schema": {"$ref": f"#/components/schemas/{request}"}}},
        }
    return op


def spec() -> dict:
    """Return the OpenAPI document for the currently served API."""
    doc = {
        "openapi": "3.1.0",
        "info": {
            "title": "huskarl API",
            "version": __version__,
            "description": (
                "REST control plane for the huskarl GitHub Actions runner "
                "governor. Authenticate automation with an API key as an "
                "HTTP bearer token. Browser sessions use a cookie plus CSRF."
            ),
        },
        "servers": [{"url": "/"}],
        "security": [{"bearerAuth": []}],
        "tags": [
            {"name": "monitor"}, {"name": "control"},
            {"name": "admin"}, {"name": "keys"},
        ],
        "paths": {
            "/api/healthz": {"get": _op(
                "Liveness and served version", "monitor", public=True)},
            "/api/openapi.json": {"get": _op(
                "This document", "monitor")},
            "/api/capabilities": {"get": _op(
                "Scopes, limits and enabled features", "monitor")},
            "/api/status": {"get": _op(
                "Daemon snapshot and web bindings", "monitor")},
            "/api/plan": {"get": _op(
                "Last reconcile plan", "monitor")},
            "/api/runners": {
                "get": _op("Configured, installed and orphaned runner units",
                           "monitor"),
                "post": _op("Provision a new runner", "control", _CONTROL,
                            request="CreateRunner"),
            },
            "/api/jobs": {"get": _op(
                "Provisioning and discard jobs", "monitor")},
            "/api/jobs/{id}": {"get": _op("One job", "monitor")},
            "/api/jobs/{id}/cancel": {"post": _op(
                "Cancel a running job", "control", _CONTROL)},
            "/api/operations": {"get": _op(
                "List long-running operations", "monitor")},
            "/api/operations/{id}": {"get": _op(
                "Poll one operation", "monitor")},
            "/api/operations/{id}/cancel": {"post": _op(
                "Cancel one operation", "control", _CONTROL)},
            "/api/runners/{unit}/activate": {"post": _op(
                "Activate a runner unit", "control", _CONTROL)},
            "/api/runners/{unit}/deactivate": {"post": _op(
                "Stop and disable a runner unit", "control", _CONTROL)},
            "/api/runners/{unit}/discard/preview": {"post": _op(
                "Issue a short-lived, one-time token for discarding a runner",
                "admin", _ADMIN)},
            "/api/runners/{unit}": {"delete": _op(
                "Discard a runner permanently (confirm by name and token)",
                "admin", _ADMIN)},
            "/api/units/{unit}/{action}": {"post": _op(
                "start, stop, enable or disable a unit", "control", _CONTROL)},
            "/api/scopes/{scope}/{action}": {"post": _op(
                "pause, resume, unpin, drain or target a scope", "control",
                _CONTROL)},
            "/api/budget": {"get": _op(
                "GitHub REST budget", "monitor")},
            "/api/budget/refresh": {"post": _op(
                "Force a live GitHub rate-limit read", "control", _CONTROL)},
            "/api/audit": {"get": _op(
                "Recent audit entries", "monitor")},
            "/api/logs": {"get": _op(
                "Daemon journal tail", "monitor")},
            "/api/config": {
                "get": _op("Read huskarl.toml", "admin", _ADMIN),
                "put": _op("Validate and replace huskarl.toml", "admin",
                           _ADMIN, request="ConfigWrite"),
            },
            "/api/setup": {
                "get": _op("Read setup metadata", "admin", _ADMIN),
                "post": _op("Update setup metadata", "admin", _ADMIN,
                            request="SetupWrite"),
            },
            "/api/gh/accounts": {"get": _op(
                "gh host/account candidates", "admin", _ADMIN)},
            "/api/session": {"get": _op(
                "Session identity and CSRF token", "monitor")},
            "/api/login": {"post": _op(
                "Exchange the operator token for a session cookie", "monitor",
                public=True, request="Login")},
            "/api/logout": {"post": _op("Drop the session", "monitor")},
            "/api/keys": {
                "get": _op("List API keys (hashes never returned)", "keys",
                           _ADMIN),
                "post": _op("Create an API key; the secret is returned once",
                            "keys", _ADMIN, request="CreateKey"),
            },
            "/api/keys/{id}": {"delete": _op(
                "Revoke an API key", "keys", _ADMIN)},
            "/api/keys/{id}/rotate": {"post": _op(
                "Replace an API key secret, returning it once", "keys",
                _ADMIN)},
            "/api/clients": {"get": _op(
                "Active browser sessions and API-key counts", "admin", _ADMIN)},
            "/api/clients/{id}": {"delete": _op(
                "Revoke a browser session", "admin", _ADMIN)},
        },
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "hk_<id>_<secret> or operator token",
                },
            },
            "responses": {
                "Unauthorized": {"description": "Missing or invalid credentials"},
                "Forbidden": {"description": "The key lacks the required scope"},
                "RateLimited": {"description": "Per-key request limit exceeded"},
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {
                        "error": {"type": "string"},
                        "code": {"type": "string"},
                        "request_id": {"type": "string"},
                    },
                },
                "CreateRunner": {
                    "type": "object",
                    "required": ["scope", "name"],
                    "properties": {
                        "scope": {"type": "string"},
                        "name": {"type": "string"},
                        "labels": {"type": "array",
                                   "items": {"type": "string"}},
                    },
                },
                "CreateKey": {
                    "type": "object",
                    "required": ["name", "scopes"],
                    "properties": {
                        "name": {"type": "string"},
                        "scopes": {"type": "array",
                                   "items": {"type": "string",
                                             "enum": ["read", "control",
                                                      "admin"]}},
                        "expires_days": {"type": "number"},
                        "rate_limit": {"type": "integer", "minimum": 1},
                    },
                },
                "Login": {
                    "type": "object",
                    "required": ["token"],
                    "properties": {"token": {"type": "string"}},
                },
                "ConfigWrite": {
                    "type": "object",
                    "required": ["text"],
                    "properties": {"text": {"type": "string"}},
                },
                "SetupWrite": {
                    "type": "object",
                    "properties": {
                        "gh_host": {"type": "string"},
                        "gh_account": {"type": "string"},
                        "gh_config_dir": {"type": "string"},
                        "runner_root": {"type": "string"},
                        "runner_user": {"type": "string"},
                        "runner_version": {"type": "string"},
                        "bind": {"type": "array",
                                 "items": {"type": "string"}},
                        "port": {"type": "integer"},
                    },
                },
            },
        },
    }
    # Every {placeholder} in a path needs a matching required path parameter.
    for path, item in doc["paths"].items():
        names = _PATH_PARAM.findall(path)
        if names:
            item["parameters"] = [
                {"name": name, "in": "path", "required": True,
                 "schema": {"type": "string"}}
                for name in dict.fromkeys(names)
            ]
    return doc
