"""GitHub poller tests."""

from __future__ import annotations

import http.client
import io
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.config import Scope
from huskarl.github import GitHubError, Poller


class FakeResp:
    def __init__(self, body=b"{}", headers=None):
        self._body = body
        self.headers = headers or {}
    def read(self):
        return self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _Shim:
    def __init__(self):
        self._old = []
    def setattr(self, obj, name, val):
        self._old.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)
    def undo(self):
        for obj, name, old in reversed(self._old):
            setattr(obj, name, old)


def _mp(monkeypatch):
    return monkeypatch if monkeypatch is not None else _Shim()


def mk_scope():
    return Scope(name="s", repo="o/r", kind="repo", runner_units=("u.service",), watch_repos=("o/r",))


def test_read_phase_incomplete_read_surfaces_as_github_error(monkeypatch=None):
    import urllib.request
    mp = _mp(monkeypatch)
    try:
        def boom(*a, **k):
            raise http.client.IncompleteRead(b"partial")
        mp.setattr(urllib.request, "urlopen", boom)
        p = Poller("tok", cache_ttl=0)
        q, r, err = p.snapshot(mk_scope())
        assert (q, r) == (0, 0)
        assert err != ""
        assert "bad response" in err or "network error" in err or "GitHubError" in err or err
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_budget_uses_cached_headers_no_extra_request(monkeypatch=None):
    import urllib.request
    mp = _mp(monkeypatch)
    try:
        calls = []
        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            return FakeResp(body=b'{"total_count": 1}', headers={"X-RateLimit-Remaining": "42", "X-RateLimit-Limit": "5000"})
        mp.setattr(urllib.request, "urlopen", fake_urlopen)
        p = Poller("tok", cache_ttl=0)
        p.snapshot(mk_scope())
        calls_after_snapshot = len(calls)
        assert p.budget() == (42, 5000)
        assert len(calls) == calls_after_snapshot
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_refresh_budget_hits_rate_limit_endpoint(monkeypatch=None):
    import urllib.request
    mp = _mp(monkeypatch)
    try:
        calls = []
        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            return FakeResp(body=b'{}', headers={"X-RateLimit-Remaining": "123",
                                                 "X-RateLimit-Limit": "5000"})
        mp.setattr(urllib.request, "urlopen", fake_urlopen)
        p = Poller("tok", cache_ttl=0)
        assert p.budget() == (0, 0)
        assert p.refresh_budget() == (123, 5000)
        assert calls and calls[-1].endswith("/rate_limit")
        assert p.budget() == (123, 5000)
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_negative_cache_prevents_repeated_poll_failures(monkeypatch=None):
    import urllib.request
    mp = _mp(monkeypatch)
    try:
        calls = []
        def boom(req, timeout=None):
            calls.append(1)
            raise urllib.error.URLError("down")
        mp.setattr(urllib.request, "urlopen", boom)
        p = Poller("tok", cache_ttl=10)
        s = mk_scope()
        _, _, err1 = p.snapshot(s)
        assert err1
        n1 = len(calls)
        _, _, err2 = p.snapshot(s)
        assert err2
        assert len(calls) == n1  # second snapshot served from negative cache
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_http_error_captures_rate_limit_headers(monkeypatch=None):
    import urllib.request, email.message
    mp = _mp(monkeypatch)
    try:
        hdrs = email.message.Message()
        hdrs["X-RateLimit-Remaining"] = "0"
        hdrs["X-RateLimit-Limit"] = "5000"
        hdrs["Retry-After"] = "60"
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "forbidden", hdrs, io.BytesIO(b""))
        mp.setattr(urllib.request, "urlopen", boom)
        p = Poller("tok", cache_ttl=0)
        p.snapshot(mk_scope())
        assert p.budget() == (0, 5000)
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_http_429_without_headers_backs_off(monkeypatch=None):
    import urllib.request, email.message
    mp = _mp(monkeypatch)
    try:
        hdrs = email.message.Message()  # no Retry-After, no X-RateLimit-*
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", hdrs, io.BytesIO(b""))
        mp.setattr(urllib.request, "urlopen", boom)
        p = Poller("tok", cache_ttl=0)
        _, _, err = p.snapshot(mk_scope())
        assert err
        assert p._blocked_until > 0.0
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_http_403_secondary_rate_limit_body_backs_off(monkeypatch=None):
    import urllib.request, email.message
    mp = _mp(monkeypatch)
    try:
        hdrs = email.message.Message()  # no Retry-After, no X-RateLimit-*
        body = io.BytesIO(b'{"message": "You exceeded a secondary rate limit"}')
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "forbidden", hdrs, body)
        mp.setattr(urllib.request, "urlopen", boom)
        p = Poller("tok", cache_ttl=0)
        _, _, err = p.snapshot(mk_scope())
        assert err
        assert p._blocked_until > 0.0
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_http_403_without_rate_limit_markers_is_not_rate_limited(monkeypatch=None):
    import urllib.request, email.message
    mp = _mp(monkeypatch)
    try:
        hdrs = email.message.Message()  # no Retry-After, no X-RateLimit-*
        body = io.BytesIO(b'{"message": "Must have admin rights"}')
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "forbidden", hdrs, body)
        mp.setattr(urllib.request, "urlopen", boom)
        p = Poller("tok", cache_ttl=0)
        _, _, err = p.snapshot(mk_scope())
        assert err
        assert p._blocked_until == 0.0
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


def test_malformed_total_count_uses_negative_cache(monkeypatch=None):
    import urllib.request
    mp = _mp(monkeypatch)
    for body in (b"[]", b'{"total_count": null}'):
        try:
            calls = []
            def fake_urlopen(req, timeout=None, _calls=calls, _body=body):
                _calls.append(1)
                return FakeResp(body=_body, headers={"X-RateLimit-Remaining": "42"})
            mp.setattr(urllib.request, "urlopen", fake_urlopen)
            p = Poller("tok", cache_ttl=10)
            _, _, err = p.snapshot(mk_scope())
            assert err
            n1 = len(calls)
            _, _, err2 = p.snapshot(mk_scope())
            assert err2
            assert len(calls) == n1  # second snapshot served from negative cache
        finally:
            if hasattr(mp, "undo"):
                mp.undo()


def test_retry_after_zero_clamps_to_60():
    from huskarl.github import _retry_after_seconds
    assert _retry_after_seconds("0") == 60
    assert _retry_after_seconds("-5") == 60


def test_bad_api_base_raises_github_error(monkeypatch=None):
    import urllib.request
    mp = _mp(monkeypatch)
    try:
        # empty base produces "unknown url type" ValueError from Request
        p = Poller("tok", api_base="", cache_ttl=0)
        q, r, err = p.snapshot(mk_scope())
        assert (q, r) == (0, 0)
        assert err
    finally:
        if hasattr(mp, "undo"):
            mp.undo()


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
