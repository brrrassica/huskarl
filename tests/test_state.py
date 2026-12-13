"""State persistence tests."""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.state import State


def _write(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def test_malformed_quiet_since_epoch_does_not_brick(tmp_path=None):
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    _write(path, {"myscope": {"quiet_since_epoch": "soon", "boot_id": "b1"}})
    st = State(path)
    st.load()
    # malformed epoch dropped, so quiet_since is absent rather than raising
    assert "quiet_since_epoch" not in st.data.get("myscope", {})
    assert st.quiet_since("myscope") is None


def test_malformed_started_epoch_ignored(tmp_path=None):
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    _write(path, {"_units": {"u.service": {"started_epoch": "nope"}}})
    st = State(path)
    st.load()
    assert st.recently_started(9999) == set()


def test_malformed_epoch_fields_sanitized_on_load():
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    _write(path, {
        "s": {
            "quiet_since_epoch": "soon",
            "last_active_epoch": [],
            "last_quiet_seen_epoch": {},
            "boot_id": "b1",
        },
        "_units": {"u.service": {"started_epoch": {"bad": True}}},
    })
    st = State(path)
    st.load()
    entry = st.data["s"]
    assert "quiet_since_epoch" not in entry
    assert "last_active_epoch" not in entry
    assert "last_quiet_seen_epoch" not in entry
    assert entry["boot_id"] == "b1"
    assert st.data["_units"]["u.service"] == {}


def test_quiet_since_tolerates_malformed_in_memory_value():
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    st = State(path)
    st.data = {"s": {"quiet_since_epoch": "soon", "boot_id": st.boot_id}}
    assert st.quiet_since("s") is None


def test_note_quiet_resets_stale_epoch_on_boot_change():
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    old_boot = "old-boot"
    st = State(path)
    st.data = {
        "s": {
            "quiet_since_epoch": time.time() - 86400,
            "boot_id": old_boot,
        }
    }
    assert st.boot_id != old_boot
    # Simulate first quiet poll on this boot.
    st.note_quiet("s", time.monotonic())
    qs = st.quiet_since("s")
    assert qs is not None
    # Should be recent (this boot), not a day old.
    assert time.monotonic() - qs < 5.0
    assert st.data["s"]["boot_id"] == st.boot_id


def test_note_quiet_keeps_epoch_on_same_boot():
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    st = State(path)
    st.data = {
        "s": {
            "quiet_since_epoch": time.time() - 300,
            "boot_id": st.boot_id,
        }
    }
    before = st.data["s"]["quiet_since_epoch"]
    st.note_quiet("s", time.monotonic())
    assert st.data["s"]["quiet_since_epoch"] == before


def test_save_creates_state_file_with_0600():
    import stat, tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    st = State(path)
    st.data = {"s": {"quiet_since_epoch": 1.0}}
    st.save()
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, oct(mode)


def test_save_fsyncs_file_and_directory(monkeypatch=None):
    import tempfile
    class _Shim:
        def __init__(self):
            self._old = []
        def setattr(self, obj, name, val):
            self._old.append((obj, name, getattr(obj, name)))
            setattr(obj, name, val)
        def undo(self):
            for obj, name, old in reversed(self._old):
                setattr(obj, name, old)
    mp = monkeypatch if monkeypatch is not None else _Shim()
    try:
        d = tempfile.mkdtemp()
        path = os.path.join(d, "state.json")
        st = State(path)
        st.data = {"s": {"k": 1}}
        fsync_calls = []
        real_fsync = os.fsync
        real_open = os.open
        def spy_fsync(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)
        def spy_open(p, flags, *a):
            fd = real_open(p, flags, *a)
            spy_open.seen.append((p, flags, fd))
            return fd
        spy_open.seen = []
        mp.setattr(os, "fsync", spy_fsync)
        mp.setattr(os, "open", spy_open)
        st.save()
        assert len(fsync_calls) >= 2  # file + directory
        assert any(flags & getattr(os, "O_DIRECTORY", 0) for _, flags, _ in spy_open.seen)
    finally:
        if hasattr(mp, "undo"):
            mp.undo()

def test_quiet_since_uses_monotonic_anchor_not_wall_clock():
    st = State("/tmp/nonexistent-huskarl-state.json")
    mono_now = 1000.0
    st.note_quiet("s", mono_now)
    # Simulate wall clock jumping forward 500s after quiet started.
    entry = st.data["s"]
    entry["quiet_since_epoch"] = time.time() - 500
    assert st.quiet_since("s") == mono_now


def test_quiet_since_legacy_wall_clock_fallback():
    st = State("/tmp/nonexistent-huskarl-state.json")
    # Legacy state: epoch recorded but no monotonic anchor.
    st.data["s"] = {
        "quiet_since_epoch": time.time() - 30,
        "boot_id": st.boot_id,
    }
    qs = st.quiet_since("s")
    assert qs is not None
    # Should be roughly 30s ago in monotonic terms.
    assert 20 <= (time.monotonic() - qs) <= 40


def test_pause_quiet_reanchors_existing_quiet_period():
    st = State("/tmp/nonexistent-huskarl-state.json")
    st.note_quiet("s", 100.0)
    st.pause_quiet("s", 250.0)
    assert st.quiet_since("s") == 250.0
    # wall epoch also refreshed
    assert time.time() - float(st.data["s"]["quiet_since_epoch"]) < 5


def test_pause_quiet_noop_when_not_quiet():
    st = State("/tmp/nonexistent-huskarl-state.json")
    st.pause_quiet("s", 250.0)
    assert "s" not in st.data



def test_load_invalid_utf8_state_starts_fresh():
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "state.json")
    with open(path, "wb") as fh:
        fh.write(b"\xff\xfe\x00not-utf8")
    st = State(path)
    st.load()
    assert st.data == {}


def test_save_without_path_is_noop():
    import shutil
    import tempfile
    d = tempfile.mkdtemp()
    old = os.getcwd()
    os.chdir(d)
    try:
        st = State("")
        st.data["s"] = {"quiet_since_epoch": 1.0}
        st.save()
        assert os.listdir(d) == []
    finally:
        os.chdir(old)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    import tempfile, shutil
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
