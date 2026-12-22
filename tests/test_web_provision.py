"""Runner provisioning/discard with faked gh, systemd, and downloads."""

from __future__ import annotations

import dataclasses
import io
import os
import pwd
import sys
import tarfile
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl import config_write, units
from huskarl.config import Config, Scope, load
from huskarl.web import gh, provision
from huskarl.web.jobs import JobRegistry

BASE = """
[huskarl]
idle_per_scope = 1
global_max_busy = 8

[web]
enabled = true
runner_root = "{root}"
runner_user = "runner"
runner_version = "2.0.0"
token_file = "{root}/token"
audit_file = "{root}/audit.jsonl"

[[scope]]
name = "demo"
kind = "repo"
repo = "owner/repo"
runner_units = ["actions.runner.owner-repo.existing.service", "actions.runner.owner-repo.spare.service"]
"""


class CP:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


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


def _cfg(root: str):
    path = os.path.join(root, "huskarl.toml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(BASE.format(root=root))
    return load(path), path


def _make_tarball(dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with tarfile.open(dest, "w:gz") as archive:
        for name in ("config.sh", "svc.sh", "run.sh"):
            data = b"#!/bin/sh\n"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))


def _ops(cfg, path, calls):
    jobs = JobRegistry(max_workers=1)
    ops = provision.RunnerOps(get_config=lambda: cfg, config_path=path,
                              control=None, jobs=jobs)
    return ops, jobs


def test_create_provisions_and_updates_config(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    calls: list = []
    try:
        mp.setattr(provision, "_download", lambda url, dest: _make_tarball(dest))
        mp.setattr(provision, "_verify_checksum", lambda p, u: None)
        mp.setattr(provision, "_chown_tree", lambda p, u: None)
        mp.setattr(provision, "_systemctl", lambda *a, **k: CP())
        mp.setattr(gh, "registration_token",
                   lambda scope_path, host=None, config_dir=None: "REG-SECRET")

        def fake_run(argv, cwd=None, timeout=600, env=None):
            calls.append((list(argv), cwd))
            return CP()

        mp.setattr(provision, "_run", fake_run)
        ops, jobs = _ops(cfg, path, calls)
        ops._control_wait = lambda kind, timeout=180, **params: (
            calls.append((kind, params)) or {"ok": True})

        progress: list[str] = []
        result = ops._create("demo", "new-runner", ("linux", "x64"),
                             progress.append, lambda: False)

        unit = "actions.runner.owner-repo.new-runner.service"
        assert result["unit"] == unit
        assert os.path.isdir(os.path.join(root, "demo", "new-runner"))
        assert unit in load(path).scopes[0].runner_units
        # config.sh was invoked with the token, but nothing logged it.
        assert any(argv[0] == "./config.sh" for argv, _ in calls)
        assert ("reload_config", {}) in calls
        assert ("start_unit", {"unit": unit}) in calls
        assert all("REG-SECRET" not in line for line in progress)
    finally:
        jobs.shutdown()
        mp.undo()


def test_create_rolls_back_on_start_failure(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    calls: list = []
    runs: list = []
    try:
        mp.setattr(provision, "_download", lambda url, dest: _make_tarball(dest))
        mp.setattr(provision, "_verify_checksum", lambda p, u: None)
        mp.setattr(provision, "_chown_tree", lambda p, u: None)
        mp.setattr(provision, "_systemctl", lambda *a, **k: CP())
        mp.setattr(provision, "_run",
                   lambda argv, **k: (runs.append(tuple(argv)), CP())[1])
        mp.setattr(provision, "_remove_dropin",
                   lambda u: calls.append(("dropin", u)))
        mp.setattr(gh, "registration_token",
                   lambda scope_path, host=None, config_dir=None: "REG")

        ops, jobs = _ops(cfg, path, calls)
        ops._deregister = lambda *a: calls.append("deregister")

        reloads = []
        def control(kind, timeout=180, **params):
            if kind == "start_unit":
                raise provision.ProvisionError("start exploded")
            if kind == "reload_config":
                reloads.append(kind)
            return {"ok": True}

        ops._control_wait = control
        try:
            ops._create("demo", "new-runner", (), lambda m: None, lambda: False)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "start exploded" in str(exc)

        assert not os.path.exists(os.path.join(root, "demo", "new-runner"))
        assert "deregister" in calls
        assert ("dropin", "actions.runner.owner-repo.new-runner.service") in calls
        assert ("./svc.sh", "uninstall") in runs
        assert len(reloads) == 2, "rollback must reload the daemon again"
        assert "actions.runner.owner-repo.new-runner.service" not in load(path).scopes[0].runner_units
    finally:
        jobs.shutdown()
        mp.undo()


def test_create_keeps_concurrent_config_edit(monkeypatch=None):
    """A create job must apply its unit delta to a fresh on-disk config."""
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    calls: list = []
    try:
        mp.setattr(provision, "_download", lambda url, dest: _make_tarball(dest))
        mp.setattr(provision, "_verify_checksum", lambda p, u: None)
        mp.setattr(provision, "_chown_tree", lambda p, u: None)
        mp.setattr(provision, "_systemctl", lambda *a, **k: CP())
        mp.setattr(gh, "registration_token",
                   lambda scope_path, host=None, config_dir=None: "REG")

        def fake_run(argv, **k):
            if tuple(argv[:2]) == ("./config.sh", "--unattended"):
                # Operator saves an unrelated edit while the job is running.
                current = load(path)
                scope = dataclasses.replace(
                    current.scopes[0],
                    watch_repos=current.scopes[0].watch_repos + ("owner/new",))
                config_write.write_config(
                    path, dataclasses.replace(current, scopes=(scope,)))
            return CP()

        mp.setattr(provision, "_run", fake_run)
        ops, jobs = _ops(cfg, path, calls)
        ops._control_wait = lambda kind, timeout=180, **params: {"ok": True}

        ops._create("demo", "new-runner", (), lambda m: None, lambda: False)
        saved = load(path)
        assert "owner/new" in saved.scopes[0].watch_repos
        assert "actions.runner.owner-repo.new-runner.service" in saved.scopes[0].runner_units
    finally:
        jobs.shutdown()
        mp.undo()


def test_discard_removes_unit_files_and_config(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.existing.service"
    dest = os.path.join(root, "demo", "existing")
    os.makedirs(dest)
    calls: list = []
    try:
        mp.setattr(units, "is_busy", lambda u: False)
        mp.setattr(provision, "_systemctl", lambda *a, **k: CP(stdout=""))
        ops, jobs = _ops(cfg, path, calls)
        ops._control_wait = lambda kind, timeout=180, **params: (
            calls.append(kind) or {"ok": True})
        ops._deregister = lambda *a: calls.append("deregister")
        mp.setattr(provision, "_remove_dropin",
                   lambda u: calls.append(("dropin", u)))

        result = ops._discard(unit, "existing", lambda m: None, lambda: False)
        assert result["discarded"] is True
        assert not os.path.isdir(dest)
        assert unit not in load(path).scopes[0].runner_units
        assert "deregister" in calls
        assert "daemon_reload" in calls
        assert ("dropin", unit) in calls
    finally:
        jobs.shutdown()
        mp.undo()


def test_discard_refuses_busy_and_bad_confirmation(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.existing.service"
    try:
        ops, jobs = _ops(cfg, path, [])
        mp.setattr(units, "is_busy", lambda u: True)
        try:
            ops._discard(unit, "existing", lambda m: None, lambda: False)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "busy" in str(exc)
        try:
            ops._discard(unit, "wrong", lambda m: None, lambda: False)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "confirmation" in str(exc)
    finally:
        jobs.shutdown()
        mp.undo()


def test_discard_refuses_last_runner_in_scope(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.existing.service"
    single = dataclasses.replace(
        cfg, scopes=(dataclasses.replace(cfg.scopes[0], runner_units=(unit,)),))
    jobs = JobRegistry(max_workers=1)
    try:
        mp.setattr(units, "is_busy", lambda u: False)
        ops = provision.RunnerOps(get_config=lambda: single, config_path=path,
                                  control=None, jobs=jobs)
        try:
            ops._discard(unit, "existing", lambda m: None, lambda: False)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "last runner" in str(exc)
    finally:
        jobs.shutdown()
        mp.undo()


def test_safe_extract_rejects_path_traversal():
    root = tempfile.mkdtemp()
    path = os.path.join(root, "evil.tar.gz")
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("../evil")
        info.size = 0
        archive.addfile(info)
    try:
        provision._safe_extract(path, root)
        assert False, "expected ProvisionError"
    except provision.ProvisionError as exc:
        assert "unsafe" in str(exc)


def test_safe_extract_rejects_escaping_symlink():
    root = tempfile.mkdtemp()
    dest = os.path.join(root, "dest")
    os.makedirs(dest)
    path = os.path.join(root, "link.tar.gz")
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("escape")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc"
        archive.addfile(info)
    try:
        provision._safe_extract(path, dest)
        assert False, "expected ProvisionError"
    except provision.ProvisionError as exc:
        assert "unsafe" in str(exc)


def test_safe_extract_fails_closed_without_data_filter():
    root = tempfile.mkdtemp()
    saved = getattr(provision.tarfile, "data_filter", None)
    try:
        if saved is not None:
            del provision.tarfile.data_filter
        provision._safe_extract(os.path.join(root, "missing.tar.gz"), root)
        assert False, "expected ProvisionError"
    except provision.ProvisionError as exc:
        assert "data filter" in str(exc)
    finally:
        if saved is not None:
            provision.tarfile.data_filter = saved


def test_chown_tree_skips_symlinks():
    root = tempfile.mkdtemp()
    target = os.path.join(root, "outside")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("x")
    tree = os.path.join(root, "tree")
    os.makedirs(tree)
    link = os.path.join(tree, "link")
    os.symlink(target, link)
    seen: list[str] = []
    old = provision.os.chown
    provision.os.chown = lambda p, u, g: seen.append(p)
    try:
        provision._chown_tree(tree, pwd.getpwuid(os.getuid()).pw_name)
    finally:
        provision.os.chown = old
    assert link not in seen
    assert tree in seen


def test_scope_target_infers_org_from_watch_repos():
    scope = Scope(name="x", repo="", kind="org",
                  runner_units=("actions.runner.o.a.service",),
                  watch_repos=("o/a", "o/b"))
    assert provision.scope_target(scope) == ("orgs/o", "o", "https://github.com/o")

    ambiguous = Scope(name="y", repo="", kind="org",
                      runner_units=("actions.runner.o.a.service",),
                      watch_repos=("o/a", "p/b"))
    try:
        provision.scope_target(ambiguous)
        assert False, "expected ProvisionError"
    except provision.ProvisionError as exc:
        assert "cannot infer" in str(exc)


def test_discard_orphan_unit_finds_scope_and_files(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.orphan.service"
    # Orphaned from the config, and its files live under the scope's old name.
    old_scope_dir = os.path.join(root, "old-name", "orphan")
    os.makedirs(old_scope_dir)
    orphan_cfg = dataclasses.replace(
        cfg, scopes=(dataclasses.replace(cfg.scopes[0], runner_units=()),))
    calls: list = []
    stopped: list[str] = []
    try:
        mp.setattr(units, "is_busy", lambda u: False)
        mp.setattr(units, "stop", lambda u: stopped.append(u) or True)
        mp.setattr(units, "disable", lambda u: stopped.append(f"dis:{u}") or True)
        mp.setattr(provision, "_systemctl", lambda *a, **k: CP(stdout=""))
        ops, jobs = _ops(orphan_cfg, path, calls)
        ops._control_wait = lambda kind, timeout=180, **params: (
            calls.append(kind) or {"ok": True})
        ops._deregister = lambda *a: calls.append("deregister")

        result = ops._discard(unit, "orphan", lambda m: None, lambda: False)
        assert result["discarded"] is True
        assert not os.path.isdir(old_scope_dir)
        assert "deregister" in calls
        # Orphaned units bypass the daemon control queue entirely.
        assert stopped == [unit, f"dis:{unit}"]
        assert "reload_config" not in calls, "nothing was configured to update"
    finally:
        jobs.shutdown()
        mp.undo()


def test_discard_dotted_orphan_unit_uses_full_name(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.my.runner.service"
    install_dir = os.path.join(root, "demo", "my.runner")
    os.makedirs(install_dir)
    orphan_cfg = dataclasses.replace(
        cfg, scopes=(dataclasses.replace(cfg.scopes[0], runner_units=()),))
    calls: list = []
    stopped: list[str] = []
    try:
        mp.setattr(units, "is_busy", lambda u: False)
        mp.setattr(units, "stop", lambda u: stopped.append(u) or True)
        mp.setattr(units, "disable", lambda u: stopped.append(f"dis:{u}") or True)
        mp.setattr(provision, "_systemctl", lambda *a, **k: CP(stdout=""))
        ops, jobs = _ops(orphan_cfg, path, calls)
        ops._control_wait = lambda kind, timeout=180, **params: (
            calls.append(kind) or {"ok": True})
        ops._deregister = lambda *a: calls.append("deregister")

        result = ops._discard(unit, "my.runner", lambda m: None, lambda: False)
        assert result["discarded"] is True
        # The full dotted name drives deregistration and install removal.
        assert not os.path.isdir(install_dir)
        assert "deregister" in calls
        assert "stop_unit" not in calls, "orphans bypass the daemon control queue"
        assert "reload_config" not in calls, "nothing was configured to update"
    finally:
        jobs.shutdown()
        mp.undo()


def test_discard_orphan_without_matching_scope_is_refused(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.orphan.service"
    other = dataclasses.replace(
        cfg.scopes[0], repo="other/repo", watch_repos=("other/repo",),
        runner_units=())
    other_cfg = dataclasses.replace(cfg, scopes=(other,))
    try:
        ops, jobs = _ops(other_cfg, path, [])
        try:
            ops._discard(unit, "orphan", lambda m: None, lambda: False)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "no configured scope matches" in str(exc)
    finally:
        jobs.shutdown()
        mp.undo()


def test_activate_rejects_a_unit_from_another_scope(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    requested = "actions.runner.other-repo.orphan.service"
    try:
        mp.setattr(units, "list_runner_units", lambda: [requested])
        ops, jobs = _ops(cfg, path, [])
        try:
            ops._activate("demo", "orphan", (), lambda m: None, lambda: False,
                          unit=requested)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "is not a runner of scope" in str(exc)
    finally:
        jobs.shutdown()
        mp.undo()


def test_activate_refuses_a_unit_owned_by_another_scope(monkeypatch=None):
    mp = _mp(monkeypatch)
    root = tempfile.mkdtemp()
    cfg, path = _cfg(root)
    unit = "actions.runner.owner-repo.orphan.service"
    first = dataclasses.replace(cfg.scopes[0], runner_units=(unit,))
    second = dataclasses.replace(cfg.scopes[0], name="demo2", runner_units=())
    two_scopes = dataclasses.replace(cfg, scopes=(first, second))
    try:
        mp.setattr(units, "list_runner_units", lambda: [unit])
        ops, jobs = _ops(two_scopes, path, [])
        try:
            ops._activate("demo2", "orphan", (), lambda m: None, lambda: False,
                          unit=unit)
            assert False, "expected ProvisionError"
        except provision.ProvisionError as exc:
            assert "already belongs to scope" in str(exc)
    finally:
        jobs.shutdown()
        mp.undo()


def test_runner_name_helpers_and_labels():
    assert provision.runner_name_from_unit(
        "actions.runner.owner-repo.my-runner.service") == "my-runner"
    assert "actions-runner-linux-" in provision.runner_url("2.0.0")
    assert provision.clean_labels(["linux", "x64", "linux"]) == ("linux", "x64")
    try:
        provision.clean_labels(["bad,label"])
        assert False, "expected ProvisionError"
    except provision.ProvisionError:
        pass


def test_dotted_runner_names_parse_with_owner_scope():
    scope = Scope(name="demo", repo="owner/repo", kind="repo",
                  runner_units=("actions.runner.owner-repo.my.runner.service",),
                  watch_repos=("owner/repo",))
    unit = provision.unit_name(scope, "my.runner")
    assert unit == "actions.runner.owner-repo.my.runner.service"
    # With the owning scope the full dotted name is recovered; without one
    # the last-segment fallback is only exact for dot-free names.
    assert provision.runner_name_from_unit(unit, scope) == "my.runner"
    assert provision.runner_name_from_unit(unit) == "runner"
    assert provision.unit_runner_stem(unit) == "owner-repo.my.runner"


def test_scope_for_unit_matches_dotted_orphan_by_scope_stem():
    cfg = Config(scopes=(Scope(name="demo", repo="owner/repo", kind="repo",
                               runner_units=(), watch_repos=("owner/repo",)),))
    assert provision.scope_for_unit(
        cfg, "actions.runner.owner-repo.my.runner.service") is cfg.scopes[0]
    assert provision.scope_for_unit(
        cfg, "actions.runner.other-repo.my.runner.service") is None


def test_dropin_dir_strips_service_suffix():
    assert (provision._dropin_dir("actions.runner.o-r.n.service")
            == "/etc/systemd/system/actions.runner.o-r.n.service.d")
    assert (provision._dropin_dir("actions.runner.o-r.n")
            == "/etc/systemd/system/actions.runner.o-r.n.service.d")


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
