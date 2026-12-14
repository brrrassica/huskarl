"""API key store and per-key request limiter tests."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.web.auth import (
    ApiKeyStore,
    ConcurrencyLimiter,
    ConfirmationStore,
    RequestLimiter,
)


def test_create_verify_and_hash_at_rest():
    path = os.path.join(tempfile.mkdtemp(), "sub", "api-keys.json")
    store = ApiKeyStore(path)
    record, secret = store.create("agent", ["read", "control"])
    assert secret.startswith(f"hk_{record['id']}_")
    assert os.stat(path).st_mode & 0o777 == 0o600
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    assert secret not in raw
    assert record["id"] in raw

    key = store.verify(secret)
    assert key is not None
    assert key.name == "agent"
    assert key.allows("read") and key.allows("control")
    assert not key.allows("admin")
    assert store.verify("hk_bogus_nope") is None
    assert store.verify(secret[:-1] + "x") is None

    listed = store.list()
    assert listed[0]["id"] == record["id"]
    assert "hash" not in listed[0]


def test_revoke_expiry_and_rotate():
    path = os.path.join(tempfile.mkdtemp(), "api-keys.json")
    store = ApiKeyStore(path)
    record, secret = store.create("agent", ["read"])
    assert store.revoke(record["id"])
    assert store.verify(secret) is None
    assert not store.revoke("missing")

    _, expired = store.create("old", ["read"], expires_at=1.0)
    assert store.verify(expired) is None
    expired_record = next(k for k in store.list() if k["name"] == "old")
    assert store.rotate(expired_record["id"]) is None

    record2, secret2 = store.create("rotate-me", ["read"])
    rotated = store.rotate(record2["id"])
    assert rotated is not None
    record2b, secret2b = rotated
    assert secret2b != secret2
    assert store.verify(secret2) is None
    assert store.verify(secret2b) is not None
    assert record2b["id"] == record2["id"]


def test_invalid_scope_rejected():
    store = ApiKeyStore(os.path.join(tempfile.mkdtemp(), "api-keys.json"))
    for scopes in ([], ["root"], ["read", "root"]):
        try:
            store.create("bad", scopes)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted scopes {scopes!r}")


def test_request_limiter_window():
    now = [0.0]
    limiter = RequestLimiter(window=10, clock=lambda: now[0])
    assert limiter.allow("k", 2) == (True, 0.0)
    assert limiter.allow("k", 2) == (True, 0.0)
    ok, retry = limiter.allow("k", 2)
    assert not ok and 0 < retry <= 10
    assert limiter.allow("other", 1) == (True, 0.0)
    now[0] = 11.0
    assert limiter.allow("k", 2) == (True, 0.0)


def test_confirmation_token_is_bound_and_one_time():
    now = [0.0]
    store = ConfirmationStore(ttl=10, clock=lambda: now[0])
    token, ttl = store.issue("discard", "unit-a", "key-1")
    assert ttl == 10
    assert not store.consume(token, "discard", "unit-b", "key-1")
    assert not store.consume(token, "discard", "unit-a", "key-2")
    assert store.consume(token, "discard", "unit-a", "key-1")
    assert not store.consume(token, "discard", "unit-a", "key-1")

    expired, _ = store.issue("discard", "unit-a", "key-1")
    now[0] = 11.0
    assert not store.consume(expired, "discard", "unit-a", "key-1")


def test_concurrency_limiter_caps_in_flight():
    limiter = ConcurrencyLimiter(limit=2)
    assert limiter.acquire()
    assert limiter.acquire()
    assert not limiter.acquire()
    assert limiter.active == 2
    limiter.release()
    assert limiter.acquire()
    limiter.release()
    limiter.release()
    assert limiter.active == 0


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
