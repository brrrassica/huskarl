"""GitHub Actions queue polling — stdlib urllib only.

Reports, per scope, how much work is waiting or executing across every repo
that scope's runners can serve.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime

from . import log
from .config import Scope


class GitHubError(Exception):
    """Transport or auth failure; callers must treat counts as unknown."""


class RepoNotFound(GitHubError):
    """404 — the repo in the config does not exist (or is not visible to the token).

    A repo with Actions disabled returns total_count=0, NOT 404, so a 404 is
    always a configuration bug. Surfaced separately so it is loud rather than
    being mistaken for a quiet repo.
    """


class RateLimited(GitHubError):
    def __init__(self, wait: int) -> None:
        super().__init__(f"rate limited for {wait}s")
        self.wait = wait


def _retry_after_seconds(value: str | None) -> int:
    """Parse a Retry-After header as delta-seconds or HTTP-date, else 60s."""
    if not value:
        return 60
    try:
        n = int(value.strip())
    except ValueError:
        pass
    else:
        return n if n > 0 else 60
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return 60
    if dt is None:
        return 60
    try:
        wait = int(dt.timestamp() - time.time())
    except (OSError, OverflowError, ValueError):
        return 60
    return wait if wait > 0 else 60


class Poller:
    def __init__(self, token: str, api_base: str = "https://api.github.com",
                 cache_ttl: float = 10.0, timeout: float = 12.0) -> None:
        self._token = token
        self._base = api_base.rstrip("/")
        self._ttl = cache_ttl
        self._timeout = timeout
        self._cache: dict[str, tuple[float, int]] = {}
        self._neg_cache: dict[str, tuple[float, GitHubError]] = {}
        self._blocked_until = 0.0
        self._rate_remaining = 0
        self._rate_limit = 0

    def _capture_rate_headers(self, headers: object) -> None:
        if not headers:
            return
        try:
            remaining = headers.get("X-RateLimit-Remaining")
            limit = headers.get("X-RateLimit-Limit")
            if remaining is not None:
                self._rate_remaining = int(remaining)
            if limit is not None:
                self._rate_limit = int(limit)
        except (TypeError, ValueError):
            pass

    def _get(self, path: str, params: dict | None = None) -> dict:
        if time.monotonic() < self._blocked_until:
            raise RateLimited(int(self._blocked_until - time.monotonic()) + 1)

        url = f"{self._base}/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        try:
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "huskarl/1.0",
            })
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                self._capture_rate_headers(resp.headers)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            hdrs = exc.headers or {}
            self._capture_rate_headers(hdrs)
            retry_after = hdrs.get("Retry-After")
            remaining = hdrs.get("X-RateLimit-Remaining")
            if exc.code == 429 or exc.code == 403:
                if exc.code == 429 or retry_after or remaining == "0":
                    wait = _retry_after_seconds(retry_after)
                    self._blocked_until = time.monotonic() + wait
                    log.warn(f"GitHub rate limited; backing off {wait}s")
                    raise RateLimited(wait) from None
                # Secondary/abuse limiting returns 403 with neither
                # Retry-After nor X-RateLimit-Remaining: 0 (the marker is in
                # the body); back off instead of re-polling into the limit.
                # The body is inspected but never logged or included in
                # error messages.
                try:
                    body = exc.read().decode("utf-8", "replace").lower()
                except (OSError, ValueError):
                    body = ""
                if "secondary rate limit" in body or "abuse" in body:
                    wait = _retry_after_seconds(retry_after)
                    self._blocked_until = time.monotonic() + wait
                    log.warn(f"GitHub secondary rate limited; backing off {wait}s")
                    raise RateLimited(wait) from None
            if exc.code == 401:
                raise GitHubError("HTTP 401 — token invalid or expired") from None
            if exc.code == 404:
                raise RepoNotFound(f"HTTP 404 for {path}") from None
            raise GitHubError(f"HTTP {exc.code} for {path}") from None
        except urllib.error.URLError as exc:
            raise GitHubError(f"network error for {path}: {exc.reason}") from None
        except http.client.HTTPException as exc:
            raise GitHubError(f"bad response for {path}: {exc}") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise GitHubError(f"bad response for {path}") from None
        except ValueError as exc:
            raise GitHubError(f"bad request for {path}: {exc}") from None
        except OSError as exc:
            raise GitHubError(f"network error for {path}: {exc}") from None

    def _count(self, repo: str, status: str) -> int:
        key = f"{repo}:{status}"
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < self._ttl:
            return hit[1]
        neg = self._neg_cache.get(key)
        if neg and now - neg[0] < min(60.0, self._ttl * 2):
            raise neg[1]
        try:
            data = self._get(f"repos/{repo}/actions/runs",
                             {"status": status, "per_page": 1})
            if not isinstance(data, dict) or "total_count" not in data:
                raise GitHubError(f"no total_count for {repo} {status}")
            try:
                count = int(data["total_count"])
            except (TypeError, ValueError) as exc:
                raise GitHubError(f"bad total_count for {repo} {status}") from exc
        except RateLimited:
            raise
        except GitHubError as exc:
            self._neg_cache[key] = (now, exc)
            raise
        self._cache.pop(key, None)  # should not exist, but be tidy
        self._neg_cache.pop(key, None)
        self._cache[key] = (now, count)
        return count

    def snapshot(self, scope: Scope) -> tuple[int, int, str]:
        """(queued, in_progress, error) across all repos the scope serves.

        On any error the caller gets ok=False semantics via a non-empty error
        string, so it can hold state instead of mistaking failure for "quiet".
        """
        queued = running = 0
        for repo in scope.watch_repos:
            try:
                queued += self._count(repo, "queued")
                running += self._count(repo, "in_progress")
            except RepoNotFound as exc:
                return 0, 0, f"CONFIG: {repo} does not exist ({exc})"
            except GitHubError as exc:
                return 0, 0, f"{repo}: {exc}"
        return queued, running, ""

    def budget(self) -> tuple[int, int]:
        """(remaining, limit) for the core REST bucket; (0,0) when unknown.

        Derived from response headers captured on normal API calls, so checking
        the budget does not itself spend quota.
        """
        return self._rate_remaining, self._rate_limit

    def refresh_budget(self) -> tuple[int, int]:
        """Ask GitHub for the current rate limit and return (remaining, limit).

        ``GET /rate_limit`` does not count against the REST quota. Raises
        GitHubError when the request fails, so callers can report the error
        instead of showing a stale value as if it were fresh.
        """
        self._get("rate_limit")
        return self._rate_remaining, self._rate_limit

    def token_ok(self) -> bool:
        try:
            self._get("rate_limit")
            return True
        except GitHubError:
            return False
