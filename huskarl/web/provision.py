"""Runner provisioning, activation, and permanent removal.

Long operations run as background jobs (see jobs.py). GitHub registration is
delegated to the gh CLI, and every systemd mutation that huskarl's governor
also owns goes through the daemon's control queue. File-level work (download,
extract, config.sh, svc.sh) happens in the job thread.
"""

from __future__ import annotations

import os
import platform
import pwd
import re
import shutil
import subprocess
import tarfile
import urllib.request
from dataclasses import dataclass, replace

from .. import config_write, log, units
from ..config import Config, Scope
from . import gh
from .jobs import Job, JobRegistry

RUNNER_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9._ -]{1,64}$")
_UNIT_PREFIX = "actions.runner."
_UNIT_SUFFIX = ".service"


class ProvisionError(Exception):
    """A runner lifecycle step failed, with a user-facing message."""


@dataclass(frozen=True)
class RunnerSpec:
    scope: str
    name: str
    labels: tuple[str, ...] = ()


# -- small, individually testable steps --------------------------------------
def scope_target(scope: Scope) -> tuple[str, str, str]:
    """(API path, unit-name scope, registration URL) for a repo or org scope.

    Org scopes do not store an org name, so it is inferred from watch_repos;
    an ambiguous owner list is an error rather than a guess.
    """
    if scope.repo:
        return (f"repos/{scope.repo}", scope.repo.replace("/", "-"),
                f"https://github.com/{scope.repo}")
    owners = {repo.split("/", 1)[0] for repo in scope.watch_repos if "/" in repo}
    if len(owners) != 1:
        raise ProvisionError(
            f"scope {scope.name!r}: cannot infer the org for registration "
            f"(watch_repos owners: {sorted(owners) or 'none'})")
    owner = owners.pop()
    return f"orgs/{owner}", owner, f"https://github.com/{owner}"


def unit_name(scope: Scope, runner_name: str) -> str:
    _, unit_scope, _ = scope_target(scope)
    return f"actions.runner.{unit_scope}.{runner_name}{_UNIT_SUFFIX}"


def unit_runner_stem(unit: str) -> str:
    """Unit name without the fixed 'actions.runner.' prefix and '.service'
    suffix, i.e. "<unit-scope>.<runner-name>" (either may contain dots)."""
    stem = unit[len(_UNIT_PREFIX):] if unit.startswith(_UNIT_PREFIX) else unit
    return stem[:-len(_UNIT_SUFFIX)] if stem.endswith(_UNIT_SUFFIX) else stem


def runner_name_from_unit(unit: str, scope: Scope | None = None) -> str:
    """Runner name from a unit name.

    Names may contain dots, so the name is not the last dot-separated
    segment. When the owning scope is known, strip its unit-scope prefix
    from the stem; otherwise fall back to the last segment, which is only
    exact for dot-free names.
    """
    stem = unit_runner_stem(unit)
    if scope is not None:
        try:
            _, unit_scope, _ = scope_target(scope)
        except ProvisionError:
            unit_scope = ""
        if unit_scope and stem.startswith(unit_scope + "."):
            return stem[len(unit_scope) + 1:]
    parts = stem.split(".")
    return parts[-1] if parts else ""


def install_path(cfg: Config, scope: Scope, runner_name: str) -> str:
    return os.path.join(cfg.web.runner_root, scope.name, runner_name)


def locate_install_path(cfg: Config, scope: Scope, runner_name: str) -> str:
    """Installed runner directory, following a renamed scope if needed.

    The directory is normally ``<runner_root>/<scope>/<runner>``. If the scope
    was renamed, the old directory survives; fall back to a safe search so a
    discard still finds the files it should remove.
    """
    primary = install_path(cfg, scope, runner_name)
    if os.path.isdir(primary):
        return primary
    root = os.path.realpath(cfg.web.runner_root)
    try:
        entries = os.listdir(root)
    except OSError:
        return primary
    for entry in entries:
        candidate = os.path.join(root, entry, runner_name)
        if (os.path.isdir(candidate)
                and os.path.realpath(candidate).startswith(root + os.sep)):
            return candidate
    return primary


def scope_for_unit(cfg: Config, unit: str) -> Scope | None:
    """Scope that owns (or should own) ``unit``, even when it is orphaned.

    The fallback matches on the dot-safe unit-scope stem instead of
    rebuilding the unit from a runner name, so dotted names resolve too.
    """
    for scope in cfg.scopes:
        if unit in scope.runner_units:
            return scope
    for scope in cfg.scopes:
        try:
            _, unit_scope, _ = scope_target(scope)
        except ProvisionError:
            continue
        stem = unit_runner_stem(unit)
        if stem.startswith(unit_scope + ".") and stem[len(unit_scope) + 1:]:
            return scope
    return None


def runner_url(version: str) -> str:
    arch = {"x86_64": "x64", "amd64": "x64",
            "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
    if arch is None:
        raise ProvisionError(f"unsupported architecture: {platform.machine()}")
    return (f"https://github.com/actions/runner/releases/download/v{version}/"
            f"actions-runner-linux-{arch}-{version}.tar.gz")


def clean_labels(labels) -> tuple[str, ...]:
    out: list[str] = []
    for label in labels or ():
        label = str(label).strip()
        if not LABEL_RE.match(label):
            raise ProvisionError(f"invalid runner label: {label!r}")
        if label not in out:
            out.append(label)
    return tuple(out)


def _run(argv: list[str], cwd: str | None = None, timeout: float = 600.0,
         env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, check=False, env=env)
    except (subprocess.TimeoutExpired, OSError) as exc:
        # Never echo the full argv: config.sh carries a registration token.
        raise ProvisionError(f"{os.path.basename(argv[0])} failed: {exc}") from exc


def _run_as_runner(cfg: Config, argv: list[str], cwd: str | None = None,
                   timeout: float = 600.0) -> subprocess.CompletedProcess:
    spec = _runner_argv(cfg, argv)
    if isinstance(spec, tuple):
        argv, preexec, overrides = spec
        env = dict(os.environ, **overrides)
        try:
            return subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                                  timeout=timeout, check=False, env=env,
                                  preexec_fn=preexec)
        except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError) as exc:
            cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
            detail = f" ({type(cause).__name__}: {cause})" if cause else f" ({exc})"
            raise ProvisionError(
                f"{os.path.basename(argv[0])} failed: {detail}") from exc
    return _run(argv, cwd=cwd, timeout=timeout)


def _runner_argv(cfg: Config, argv: list[str]) -> list[str]:
    """Arguments for running a runner-tree script as the runner user, never root.

    config.sh refuses to run as root ("Must not run with sudo"), and the
    daemon typically runs as root. External privilege-dropping helpers
    (runuser/sudo) cannot be used when the service hardens itself with
    NoNewPrivileges/RestrictSUIDSGID, so instead the child process drops to
    the runner user directly via a preexec hook (the daemon keeps cap_setuid
    in its bounding set, which direct setuid(2) needs — no setuid binary).
    """
    if os.geteuid() != 0 or cfg.web.runner_user == "root":
        return argv

    import pwd

    pw = pwd.getpwnam(cfg.web.runner_user)
    uid, gid, home = pw.pw_uid, pw.pw_gid, pw.pw_dir

    def _drop() -> None:  # in the forked child, before exec
        os.initgroups(cfg.web.runner_user, gid)
        os.setgid(gid)
        os.setuid(uid)

    return argv, _drop, {"HOME": home, "USER": cfg.web.runner_user,
                         "LOGNAME": cfg.web.runner_user}


def _systemctl(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return _run(["systemctl", *args], timeout=timeout)


def _download(url: str, dest: str) -> None:
    with urllib.request.urlopen(url, timeout=120) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)


def _fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read().decode("utf-8", "replace")


def _sha256(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_checksum(tar_path: str, url: str) -> None:
    try:
        text = _fetch_text(url + ".sha256")
    except Exception:
        log.warn(f"runner checksum unavailable for {os.path.basename(url)}; "
                 "continuing without verification")
        return
    expected = text.split()[0].strip().lower() if text.split() else ""
    if not expected:
        log.warn("runner checksum file was empty; continuing without verification")
        return
    actual = _sha256(tar_path)
    if actual != expected:
        raise ProvisionError("runner tarball checksum mismatch")


def _safe_extract(tar_path: str, dest: str) -> None:
    # PEP 706's "data" filter rejects symlinks and hard links that point
    # outside the destination, device files, and absolute paths. Without it
    # (Python < 3.11.4) the name scan below is not enough: a symlink member
    # can escape the tree and a later member can write through it. Fail
    # closed rather than extracting unprotected.
    if not hasattr(tarfile, "data_filter"):
        raise ProvisionError(
            "python >= 3.11.4 is required for safe tarball extraction "
            "(tarfile data filter is unavailable)")
    with tarfile.open(tar_path, "r:gz") as archive:
        for member in archive.getmembers():
            name = member.name
            if os.path.isabs(name) or name == ".." or name.startswith("../") or "/../" in name:
                raise ProvisionError(f"unsafe path in runner archive: {name!r}")
        # The data filter raises its own error for unsafe link targets; keep
        # the name pre-scan for a clear ProvisionError message.
        try:
            archive.extractall(dest, filter="data")
        except tarfile.FilterError as exc:
            raise ProvisionError(f"unsafe entry in runner archive: {exc}") from exc


def _chown_tree(path: str, user: str) -> None:
    try:
        entry = pwd.getpwnam(user)
    except KeyError as exc:
        raise ProvisionError(f"runner user {user!r} does not exist") from exc
    uid, gid = entry.pw_uid, entry.pw_gid
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            target = os.path.join(root, name)
            # Never chown through a symlink: its target can live outside the
            # install tree. The link itself needs no ownership change to be
            # usable, and the data filter already rejects escaping targets.
            if os.path.islink(target):
                continue
            os.chown(target, uid, gid)
    os.chown(path, uid, gid)


def _redact(text: str | None, secret: str) -> str:
    text = (text or "").strip()
    if secret and text:
        text = text.replace(secret, "<redacted>")
    return text[:500]


def with_unit(cfg: Config, scope_name: str, unit: str, add: bool) -> Config:
    scopes = []
    for scope in cfg.scopes:
        if scope.name == scope_name:
            current = list(scope.runner_units)
            if add:
                if unit not in current:
                    current.append(unit)
            else:
                current = [u for u in current if u != unit]
            scope = replace(scope, runner_units=tuple(current))
        scopes.append(scope)
    return replace(cfg, scopes=tuple(scopes))


def without_unit(cfg: Config, unit: str) -> Config | None:
    """Drop ``unit`` from whichever scope owns it; None when not present."""
    scopes = []
    changed = False
    for scope in cfg.scopes:
        if unit in scope.runner_units:
            scope = replace(
                scope, runner_units=tuple(u for u in scope.runner_units
                                          if u != unit))
            changed = True
        scopes.append(scope)
    return replace(cfg, scopes=tuple(scopes)) if changed else None


def _dropin_dir(unit: str) -> str:
    """Directory for a unit's systemd drop-ins (unit may carry '.service')."""
    stem = unit[:-len(_UNIT_SUFFIX)] if unit.endswith(_UNIT_SUFFIX) else unit
    return f"/etc/systemd/system/{stem}.service.d"


def _remove_dropin(unit: str) -> None:
    """Remove a unit's drop-in directory, never outside /etc/systemd/system."""
    dropin = _dropin_dir(unit)
    if os.path.realpath(dropin).startswith("/etc/systemd/system/"):
        shutil.rmtree(dropin, ignore_errors=True)


def _remove_unit_files(unit: str) -> None:
    """Remove a unit's fragment file and drop-ins from /etc/systemd/system.

    Shared by discard and the create rollback so every failure path leaves no
    ghost unit or stale drop-in behind (a later runner with the same name must
    not inherit an old PATH).
    """
    fragment = _systemctl(
        "show", unit, "-p", "FragmentPath", "--value").stdout.strip()
    if (fragment and os.path.basename(fragment) == unit
            and os.path.realpath(fragment).startswith("/etc/systemd/system/")):
        try:
            os.remove(fragment)
        except OSError as exc:
            log.warn(f"cannot remove {fragment}: {exc}")
    _remove_dropin(unit)


class RunnerOps:
    """Job-submitting facade used by the web API."""

    def __init__(self, get_config, config_path: str | None, control,
                 jobs: JobRegistry) -> None:
        self._get_config = get_config
        self._config_path = config_path
        self._control = control
        self._jobs = jobs

    def create(self, scope: str, name: str, labels=()) -> Job:
        labels = clean_labels(labels)
        return self._jobs.submit(
            "create",
            lambda progress, cancelled: self._create(scope, name, labels,
                                                    progress, cancelled))

    def activate(self, scope: str, name: str, labels=(),
                 unit: str | None = None) -> Job:
        labels = clean_labels(labels)
        return self._jobs.submit(
            "activate",
            lambda progress, cancelled: self._activate(scope, name, labels,
                                                       progress, cancelled,
                                                       unit=unit))

    def discard(self, unit: str, confirm: str) -> Job:
        return self._jobs.submit(
            "discard",
            lambda progress, cancelled: self._discard(unit, confirm,
                                                      progress, cancelled))

    # -- control plumbing ---------------------------------------------------
    def _control_wait(self, kind: str, timeout: float = 180.0, **params):
        if self._control is None:
            raise ProvisionError("daemon control is unavailable")
        future = self._control(kind, **params)
        try:
            result = future.result(timeout=timeout)
        except TimeoutError:
            raise ProvisionError(f"{kind} timed out") from None
        if isinstance(result, dict) and result.get("ok") is False:
            raise ProvisionError(result.get("error") or f"{kind} failed")
        return result

    def _write_config(self, mutate):
        if not self._config_path:
            raise ProvisionError("config path is unknown; start huskarl with -c")
        return config_write.update_config(self._config_path, mutate)

    def _add_unit(self, scope_name: str, unit: str) -> None:
        def mutate(current: Config) -> Config:
            try:
                current.scope_by_name(scope_name)
            except KeyError:
                raise ProvisionError(
                    f"scope {scope_name!r} no longer exists in the config") from None
            return with_unit(current, scope_name, unit, add=True)
        self._write_config(mutate)

    def _remove_unit(self, unit: str) -> None:
        # Fresh read: only this unit is removed, leaving any edit made while
        # the job ran (renamed scope, added watch repo) intact.
        self._write_config(lambda current: without_unit(current, unit))

    @staticmethod
    def _check_cancel(cancelled) -> None:
        if cancelled():
            raise ProvisionError("cancelled")

    # -- provisioning -------------------------------------------------------
    def _ensure_tarball(self, cfg: Config, progress) -> str:
        version = cfg.web.runner_version
        if not version:
            raise ProvisionError("web.runner_version is not configured")
        url = runner_url(version)
        cache = os.path.join(cfg.web.runner_root, ".cache")
        os.makedirs(cache, exist_ok=True)
        dest = os.path.join(cache, os.path.basename(url))
        if os.path.isfile(dest):
            return dest
        progress(f"downloading {url}")
        partial = dest + ".part"
        _download(url, partial)
        _verify_checksum(partial, url)
        os.replace(partial, dest)
        return dest

    def _create(self, scope_name: str, name: str, labels: tuple[str, ...],
                progress, cancelled) -> dict:
        cfg = self._get_config()
        try:
            scope = cfg.scope_by_name(scope_name)
        except KeyError:
            raise ProvisionError(f"unknown scope: {scope_name!r}") from None
        if not RUNNER_NAME_RE.match(name):
            raise ProvisionError(
                "runner name may contain only letters, digits, '.', '_' and '-' (max 64)")
        api_path, _, url = scope_target(scope)
        unit = unit_name(scope, name)
        if any(unit in s.runner_units for s in cfg.scopes):
            raise ProvisionError(f"{unit} is already configured")
        dest = install_path(cfg, scope, name)
        if os.path.exists(dest):
            raise ProvisionError(f"install path already exists: {dest}")

        progress(f"resolving registration token for {url}")
        token = gh.registration_token(api_path, host=cfg.web.gh_host,
                                      config_dir=cfg.web.gh_config_dir or None)
        created = False
        registered = False
        config_updated = False
        installed_service = False
        try:
            self._check_cancel(cancelled)
            tarball = self._ensure_tarball(cfg, progress)
            self._check_cancel(cancelled)

            progress(f"installing runner into {dest}")
            os.makedirs(dest)
            created = True
            _safe_extract(tarball, dest)
            _chown_tree(dest, cfg.web.runner_user)

            self._check_cancel(cancelled)
            progress("configuring runner")
            argv = ["./config.sh", "--unattended", "--replace",
                    "--url", url, "--token", token, "--name", name,
                    "--work", "_work"]
            if labels:
                argv += ["--labels", ",".join(labels)]
            cp = _run_as_runner(cfg, argv, cwd=dest, timeout=300)
            if cp.returncode != 0:
                raise ProvisionError(
                    "config.sh failed: " + _redact(cp.stderr or cp.stdout, token))
            registered = True

            self._check_cancel(cancelled)
            progress("installing systemd service")
            cp = _run(["./svc.sh", "install", cfg.web.runner_user],
                      cwd=dest, timeout=120)
            if cp.returncode != 0:
                raise ProvisionError(
                    "svc.sh install failed: " + _redact(cp.stderr or cp.stdout, token))
            installed_service = True
            _systemctl("daemon-reload")
            _systemctl("disable", unit)
            self._add_path_dropin(cfg, unit, dest)

            progress("adding unit to huskarl config")
            self._add_unit(scope.name, unit)
            config_updated = True
            self._control_wait("reload_config")
            progress("starting runner")
            self._control_wait("start_unit", unit=unit)
        except Exception:
            if config_updated:
                try:
                    # Remove just this unit from a fresh read, then make the
                    # daemon forget the unit it was told about. Otherwise it
                    # keeps planning a start for a unit the disk no longer has.
                    self._remove_unit(unit)
                    self._control_wait("reload_config")
                except Exception:  # best effort; the original error matters more
                    pass
            if installed_service:
                try:
                    # svc.sh uninstall stops/disables the unit and removes its
                    # fragment, so no ghost unit points at the deleted tree.
                    _run(["./svc.sh", "uninstall"], cwd=dest, timeout=120)
                except Exception:  # best effort; the original error matters more
                    pass
                _systemctl("daemon-reload")
            _remove_unit_files(unit)
            if registered:
                try:
                    self._deregister(cfg, scope, name, api_path)
                except Exception:  # best effort; the original error matters more
                    pass
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            raise
        progress("runner ready")
        return {"ok": True, "unit": unit, "path": dest}

    @staticmethod
    def _add_path_dropin(cfg: Config, unit: str, dest: str) -> None:
        """Put the runner user's cargo bin on the unit's PATH.

        Jobs that assume a Rust toolchain (e.g. `espup install`) look for
        rustup/cargo on PATH; the user-level toolchain lives in the runner
        user's ~/.cargo/bin, which systemd's default PATH does not include.

        Two places matter: a systemd drop-in for the service environment, and
        the runner's own `.path` file, which `runsvc.sh` uses to overwrite
        PATH at start-up when present (svc.sh writes it from the daemon's
        PATH, which usually lacks the cargo bin). Only acts when the cargo
        directory actually exists.
        """
        try:
            pw = pwd.getpwnam(cfg.web.runner_user)
            cargo_bin = os.path.join(pw.pw_dir, ".cargo", "bin")
            if not os.path.isdir(cargo_bin):
                return
        except KeyError:
            return
        default_path = ("/usr/local/sbin:/usr/local/bin:/usr/sbin:"
                        "/usr/bin:/sbin:/bin")
        path_value = f"{cargo_bin}:{default_path}"
        dropin_dir = _dropin_dir(unit)
        os.makedirs(dropin_dir, exist_ok=True)
        with open(os.path.join(dropin_dir, "path.conf"), "w",
                  encoding="utf-8") as fh:
            fh.write("[Service]\n"
                     f'Environment="PATH={path_value}"\n')
        path_file = os.path.join(dest, ".path")
        try:
            st = os.stat(path_file)
        except OSError:
            st = None
        with open(path_file, "w", encoding="utf-8") as fh:
            fh.write(path_value + "\n")
        if st is not None:
            try:
                os.chown(path_file, st.st_uid, st.st_gid)
            except OSError:
                pass
        _systemctl("daemon-reload")

    def _deregister(self, cfg: Config, scope: Scope, name: str,
                    api_path: str) -> None:
        dest = locate_install_path(cfg, scope, name)
        token = ""
        try:
            token = gh.removal_token(api_path, host=cfg.web.gh_host,
                                     config_dir=cfg.web.gh_config_dir or None)
        except gh.GhError as exc:
            log.warn(f"cannot get removal token: {exc}")

        removed = False
        if token and os.path.isfile(os.path.join(dest, "config.sh")):
            cp = _run_as_runner(cfg, ["./config.sh", "remove", "--token", token],
                                cwd=dest, timeout=120)
            removed = cp.returncode == 0
            if not removed:
                log.warn("config.sh remove failed: "
                         + _redact(cp.stderr or cp.stdout, token))
        if not removed:
            runner_id = gh.find_runner_id(api_path, name, host=cfg.web.gh_host,
                                          config_dir=cfg.web.gh_config_dir or None)
            if runner_id is not None:
                gh.delete_runner(api_path, runner_id, host=cfg.web.gh_host,
                                 config_dir=cfg.web.gh_config_dir or None)

    # -- activation ---------------------------------------------------------
    def _activate(self, scope_name: str, name: str, labels: tuple[str, ...],
                  progress, cancelled, unit: str | None = None) -> dict:
        cfg = self._get_config()
        try:
            scope = cfg.scope_by_name(scope_name)
        except KeyError:
            raise ProvisionError(f"unknown scope: {scope_name!r}") from None
        expected = unit_name(scope, name)
        if unit is not None and unit != expected:
            raise ProvisionError(
                f"{unit} is not a runner of scope {scope_name!r} "
                f"(expected {expected}); adopt it into the scope that "
                "matches its GitHub target")
        unit = expected
        installed = set(units.list_runner_units())
        owner = next((s for s in cfg.scopes if unit in s.runner_units), None)
        if owner is not None and owner.name != scope.name:
            raise ProvisionError(
                f"{unit} already belongs to scope {owner.name!r}")
        if unit not in installed:
            progress("runner is not installed; provisioning it")
            return self._create(scope_name, name, labels, progress, cancelled)

        if unit not in scope.runner_units:
            progress("adopting installed unit into the scope config")
            self._add_unit(scope.name, unit)
            self._control_wait("reload_config")

        self._check_cancel(cancelled)
        progress("enabling and starting runner")
        self._control_wait("enable_unit", unit=unit)
        self._control_wait("start_unit", unit=unit)
        return {"ok": True, "unit": unit, "activated": True}

    # -- discard ------------------------------------------------------------
    def _discard(self, unit: str, confirm: str, progress, cancelled) -> dict:
        cfg = self._get_config()
        # Resolve the owner before the name: with a dotted runner name the
        # unit-scope prefix is needed to recover the full name.
        owner = scope_for_unit(cfg, unit)
        if owner is None:
            raise ProvisionError(
                "unit is not in the huskarl config and no configured scope "
                "matches its GitHub target; add the matching scope first")
        name = runner_name_from_unit(unit, owner)
        if not name or confirm != name:
            raise ProvisionError("confirmation must exactly match the runner name")
        configured = unit in owner.runner_units
        if configured and len(owner.runner_units) <= 1:
            raise ProvisionError(
                "cannot discard the last runner of a scope; remove the scope "
                "from the config instead")
        api_path, _, _ = scope_target(owner)
        if units.is_busy(unit):
            raise ProvisionError("runner is busy; refusing to discard")

        progress("stopping and disabling unit")
        if configured:
            self._control_wait("stop_unit", unit=unit)
            self._control_wait("disable_unit", unit=unit)
        else:
            # Orphaned units are in no scope's runner_units, so the daemon
            # rejects control commands for them; stop and disable directly.
            units.stop(unit)
            units.disable(unit)
        self._check_cancel(cancelled)

        progress("deregistering from GitHub")
        self._deregister(cfg, owner, name, api_path)

        progress("removing systemd unit")
        _remove_unit_files(unit)
        self._control_wait("daemon_reload")

        progress("removing runner files")
        dest = locate_install_path(cfg, owner, name)
        root = os.path.realpath(cfg.web.runner_root)
        target = os.path.realpath(dest)
        if target.startswith(root + os.sep) and os.path.isdir(target):
            shutil.rmtree(target)

        if configured:
            progress("updating config")
            self._remove_unit(unit)
            self._control_wait("reload_config")
        progress("runner discarded")
        return {"ok": True, "unit": unit, "discarded": True}
