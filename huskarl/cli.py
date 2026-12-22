"""huskarl command line: run the daemon, or inspect state once.

    huskarl run            # daemon loop (what systemd runs)
    huskarl run --web      # daemon loop plus the embedded web UI
    huskarl once           # single reconcile pass, applies changes
    huskarl status         # report current vs desired, change nothing
    huskarl validate       # config check only
    huskarl web-token      # print (or --rotate) the web UI token
    huskarl api-key ...    # create, list, revoke or rotate REST API keys
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from . import config as config_mod
from . import log, mem, units
from .daemon import Daemon, build_poller
from .github import GitHubError


def _fmt_pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1f}%"


def cmd_validate(args: argparse.Namespace) -> int:
    cfg = config_mod.load(args.config)
    installed = set(units.list_runner_units())
    print(f"config OK: {len(cfg.scopes)} scopes, "
          f"{sum(s.total_runners for s in cfg.scopes)} runners")
    problems = 0
    for scope in cfg.scopes:
        absent = [u for u in scope.runner_units if u not in installed]
        flag = "ok" if not absent else f"{len(absent)} MISSING"
        print(f"  {scope.name:24s} {scope.kind:5s} {scope.repo:38s} "
              f"{len(scope.runner_units)} units {flag}")
        for unit in absent:
            print(f"      missing: {unit}")
            problems += 1
    return 1 if problems else 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = config_mod.load(args.config)
    log.set_level("warn")
    # Imported lazily like the other web imports: runner names may contain
    # dots, so the display name must be parsed the way provisioning does.
    from .web.provision import runner_name_from_unit

    all_units = [u for s in cfg.scopes for u in s.runner_units]
    states = units.unit_states(all_units)

    daemon = Daemon(cfg, build_poller(cfg))
    daemon.state.load()
    now = 0.0  # status is a snapshot; grace timers are informational only

    print(f"MemAvailable={mem.available_mib()}MiB "
          f"swap_free={_fmt_pct(mem.swap_free_pct())}")
    print()
    total_up = total_busy = 0
    for scope in cfg.scopes:
        running = [u for u in scope.runner_units
                   if units.is_ready(states.get(u, ("unknown", "unknown")))]
        busy = [u for u in running if units.is_busy(u)]
        total_up += len(running)
        total_busy += len(busy)
        q, r, err = daemon.poller.snapshot(scope)
        work = "POLL-ERR" if err else f"q={q} r={r}"
        print(f"{scope.name:24s} up={len(running)}/{scope.total_runners} "
              f"busy={len(busy)} {work}")
        for unit in scope.runner_units:
            st = states.get(unit, ("unknown", "unknown"))
            mark = "*" if unit in busy else ("+" if unit in running else "-")
            print(f"   {mark} {runner_name_from_unit(unit, scope):34s} {st[0]}/{st[1]}")
    print()
    print(f"TOTAL up={total_up} busy={total_busy} "
          f"global_max_busy={cfg.global_max_busy}")
    return 0


def cmd_once(args: argparse.Namespace) -> int:
    cfg = config_mod.load(args.config)
    log.set_level(cfg.log_level)
    daemon = Daemon(cfg, build_poller(cfg))
    daemon.state.load()
    plan = daemon.tick(apply=not args.dry_run)
    print(f"actions={len(plan.actions)} "
          f"(starts={len(plan.starts)} stops={len(plan.stops)})")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = config_mod.load(args.config)
    log.set_level(cfg.log_level)
    daemon = Daemon(cfg, build_poller(cfg), dry_run=args.dry_run,
                    web=True if args.web else None,
                    config_path=config_mod.resolve_path(args.config))
    return daemon.run_forever()


def cmd_web_token(args: argparse.Namespace) -> int:
    from .web.auth import WebAuthError, load_or_create_token

    cfg = config_mod.load(args.config)
    path = cfg.web.token_file
    if args.rotate:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"cannot rotate web token: {exc}", file=sys.stderr)
            return 2
    try:
        token = load_or_create_token(path)
    except WebAuthError as exc:
        print(f"web token error: {exc}", file=sys.stderr)
        return 2
    print(token)
    return 0


def _key_store(args: argparse.Namespace):
    from .web.auth import ApiKeyStore

    cfg = config_mod.load(args.config)
    return cfg, ApiKeyStore(cfg.web.api_key_file)


def cmd_api_key_create(args: argparse.Namespace) -> int:
    cfg, store = _key_store(args)
    expires_at = None
    if args.expires_days is not None:
        if args.expires_days <= 0:
            print("expires-days must be positive", file=sys.stderr)
            return 2
        expires_at = time.time() + args.expires_days * 86400
    scopes = args.scope or ["read"]
    rate_limit = (args.rate_limit if args.rate_limit is not None
                  else cfg.web.api_rate_limit)
    try:
        record, secret = store.create(
            args.name, scopes, expires_at=expires_at,
            rate_limit=rate_limit)
    except ValueError as exc:
        print(f"cannot create API key: {exc}", file=sys.stderr)
        return 2
    print(f"id:     {record['id']}")
    print(f"name:   {record['name']}")
    print(f"scopes: {', '.join(record['scopes'])}")
    print(f"secret: {secret}")
    print("Store the secret now; it is not shown again.", file=sys.stderr)
    return 0


def cmd_api_key_list(args: argparse.Namespace) -> int:
    _, store = _key_store(args)
    keys = store.list()
    if not keys:
        print("no API keys")
        return 0
    def when(value):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(value)) if value else "never"

    print(f"{'id':18s} {'name':24s} {'scopes':20s} {'expires':18s} "
          f"{'req/min':8s} {'revoked':8s} last used")
    for key in keys:
        expires = when(key.get("expires_at"))
        print(f"{key['id']:18s} {key['name']:24s} "
              f"{','.join(key.get('scopes') or []):20s} {expires:18s} "
              f"{str(key.get('rate_limit') or 'default'):8s} "
              f"{'yes' if key.get('revoked_at') else 'no':8s} "
              f"{when(key.get('last_used_at'))}")
    return 0


def cmd_api_key_revoke(args: argparse.Namespace) -> int:
    _, store = _key_store(args)
    if not store.revoke(args.id):
        print(f"unknown API key: {args.id}", file=sys.stderr)
        return 2
    print(f"revoked {args.id}")
    return 0


def cmd_api_key_rotate(args: argparse.Namespace) -> int:
    _, store = _key_store(args)
    rotated = store.rotate(args.id)
    if rotated is None:
        print(f"unknown, revoked or expired API key: {args.id}", file=sys.stderr)
        return 2
    record, secret = rotated
    print(f"id:     {record['id']}")
    print(f"name:   {record['name']}")
    print(f"secret: {secret}")
    print("Store the secret now; it is not shown again.", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="huskarl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-c", "--config", default=None, help="path to huskarl.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate", help="check config and unit inventory").set_defaults(func=cmd_validate)
    sub.add_parser("status", help="one-shot status report").set_defaults(func=cmd_status)

    once = sub.add_parser("once", help="single reconcile pass")
    once.add_argument("--dry-run", action="store_true", help="log without applying")
    once.set_defaults(func=cmd_once)

    run = sub.add_parser("run", help="daemon loop")
    run.add_argument("--dry-run", action="store_true", help="log without applying")
    run.add_argument("--web", action="store_true", help="serve the web UI on this run")
    run.set_defaults(func=cmd_run)

    web_token = sub.add_parser("web-token", help="print or rotate the web UI token")
    web_token.add_argument("--rotate", action="store_true", help="generate a new token")
    web_token.set_defaults(func=cmd_web_token)

    from .web.auth import API_SCOPES

    api_key = sub.add_parser("api-key", help="manage REST API keys")
    key_sub = api_key.add_subparsers(dest="action", required=True)
    create = key_sub.add_parser("create", help="create a key (secret shown once)")
    create.add_argument("--name", required=True)
    create.add_argument("--scope", action="append", choices=API_SCOPES,
                        help="repeatable; defaults to read")
    create.add_argument("--expires-days", type=float, default=None)
    create.add_argument("--rate-limit", type=int, default=None,
                        help="requests per minute; defaults to web.api_rate_limit")
    create.set_defaults(func=cmd_api_key_create)
    key_sub.add_parser("list", help="list keys").set_defaults(
        func=cmd_api_key_list)
    revoke = key_sub.add_parser("revoke", help="revoke a key")
    revoke.add_argument("id")
    revoke.set_defaults(func=cmd_api_key_revoke)
    rotate = key_sub.add_parser("rotate", help="replace a key secret")
    rotate.add_argument("id")
    rotate.set_defaults(func=cmd_api_key_rotate)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except config_mod.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
