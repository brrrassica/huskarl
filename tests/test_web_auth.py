"""Web UI auth primitives: token file, comparison, sessions, rate limit."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.web import auth


def test_token_created_0600_and_stable():
    path = os.path.join(tempfile.mkdtemp(), "sub", "web-token")
    first = auth.load_or_create_token(path)
    assert first
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert auth.load_or_create_token(path) == first


def test_token_ok_constant_time_compare():
    assert auth.token_ok("abc", "abc")
    assert not auth.token_ok("abc", "abd")
    assert not auth.token_ok("abc", "")
    assert not auth.token_ok("abc", None)


def test_session_lifecycle_and_expiry():
    now = [0.0]
    store = auth.SessionStore(ttl=10, clock=lambda: now[0])
    sid, csrf = store.create()
    assert store.csrf_for(sid) == csrf
    assert store.csrf_ok(sid, csrf)
    assert not store.csrf_ok(sid, "nope")
    assert not store.csrf_ok("missing", csrf)

    now[0] = 11.0
    assert store.csrf_for(sid) is None
    store.drop(sid)


def test_session_listing_and_revoke():
    now = [0.0]
    store = auth.SessionStore(ttl=10, clock=lambda: now[0])
    sid1, _ = store.create(client_ip="10.0.0.1", user_agent="ua1")
    sid2, _ = store.create(client_ip="10.0.0.2", user_agent="ua2")
    entries = store.list()
    assert len(entries) == 2
    assert {e["id"] for e in entries} == {store.client_id(sid1),
                                         store.client_id(sid2)}
    assert all("csrf" not in e for e in entries)
    assert {e["client_ip"] for e in entries} == {"10.0.0.1", "10.0.0.2"}

    target = store.client_id(sid1)
    assert store.revoke(target)
    assert not store.revoke(target)
    assert [e["id"] for e in store.list()] == [store.client_id(sid2)]

    now[0] = 11.0
    assert store.list() == []


def test_login_limiter_blocks_then_expires_and_resets():
    now = [0.0]
    limiter = auth.LoginLimiter(max_failures=3, window=10, clock=lambda: now[0])
    for _ in range(3):
        limiter.fail("10.0.0.1")
    assert limiter.blocked("10.0.0.1")
    assert not limiter.blocked("10.0.0.2")

    now[0] = 11.0
    assert not limiter.blocked("10.0.0.1")

    limiter.fail("10.0.0.1")
    limiter.reset("10.0.0.1")
    assert not limiter.blocked("10.0.0.1")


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
