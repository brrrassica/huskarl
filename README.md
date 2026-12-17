# huskarl

**huskarl** is a GitHub Actions self-hosted runner capacity governor for Linux hosts using systemd. It keeps a small number of runner listeners warm and scales extra replicas up or down based on queued and in-progress GitHub Actions work, without interrupting busy runners.

It was built for fleets of repo- and org-scoped runners where keeping every listener alive all the time wastes memory, but cold-starting everything on demand would add latency.

## Highlights

- **Scope-aware scaling** — each configured scope (repo or org) has its own runner inventory and target capacity.
- **Warm idle floor** — keep a configurable number of runners ready per idle scope for fast pickup.
- **Burst capacity** — allow more runners per active scope while work is queued or running.
- **Global cap** — limit total running listeners across the fleet.
- **Memory guard** — block scale-ups when available memory is low, while still allowing safe drains.
- **Thermal telemetry** — CPU package, disk and (when present) RAM temperatures from lm-sensors appear in the Overview hover tooltips.
- **Safe by default**
  - busy runners are never stopped,
  - failed polls never shrink capacity,
  - only redundant replicas are drained,
  - idle floors are preserved,
  - startup refuses unsafe floor/cap configurations.
- **Zero runtime dependencies** — uses the Python standard library only (Python 3.11+).
- **Pure planner tests** — core policy logic is testable without systemd, root, or network access.

## How it works

huskarl polls the GitHub API for queued and running workflow runs in each configured scope, inspects local runner unit state via systemd, and computes a reconcile plan:

- if a scope is idle, keep `idle_per_scope` runners warm;
- if a scope is active, target up to `warm_per_active_scope` runners (subject to the global cap and memory guard);
- stop only idle, redundant replicas after a quiet drain grace period.

Busy detection is based on whether a `Runner.Worker` child exists under the runner unit's main process, so it does not depend on job hooks.

## Requirements

- Linux with `systemd`
- Python 3.11 or newer
- Root privileges to manage runner units and inspect process state
- GitHub Actions self-hosted runner systemd units already installed/configured
- A GitHub token with access to read workflow run state for the watched repos/orgs

## Repository layout

```text
.
├── huskarl/               # application package (web UI under huskarl/web/)
├── web/                   # SPA source (Vite + React + TypeScript)
├── systemd/huskarl.service
├── tests/
├── huskarl.example.toml
├── CONTRIBUTING.md
├── LICENSE
└── README.md
```

## Installation

### 1. Get the code

```bash
git clone https://github.com/brrrassica/huskarl.git
cd huskarl
```

You can run from source with `python3 -m huskarl ...`, or install it as a package:

```bash
python3 -m pip install .
```

### 2. Create config and state locations

```bash
sudo install -d -m 0700 /etc/huskarl /var/lib/huskarl
sudo cp huskarl.example.toml /etc/huskarl/huskarl.toml
sudo $EDITOR /etc/huskarl/huskarl.toml
```

Configure:

- global policy values (`poll_interval`, `idle_per_scope`, `warm_per_active_scope`, `global_max_busy`, etc.),
- each `[[scope]]` with explicit `runner_units`,
- `repo` for repo scopes and/or `watch_repos` for org scopes.

> **Important:** scopes are explicit in config. Do not infer scope ownership from unit names; mismatches can route work incorrectly.

### 3. Provide a GitHub token

Prefer a token file over an environment variable so local auth changes do not break the daemon:

```bash
gh auth token --user <github-user> | sudo tee /etc/huskarl/token >/dev/null
sudo chmod 600 /etc/huskarl/token
```

Make sure the token can read the workflow/run data needed for your watched repos or organizations.

### 4. Install the systemd unit

A sample unit is provided at [`systemd/huskarl.service`](systemd/huskarl.service). Copy and adjust it for your environment (paths, working directory, `PYTHONPATH` / installed command):

```bash
sudo cp systemd/huskarl.service /etc/systemd/system/huskarl.service
sudo systemctl daemon-reload
sudo systemctl enable --now huskarl
```

If huskarl should own runner lifecycle, disable autostart for runner units:

```bash
sudo systemctl disable 'actions.runner.*'
```

## Usage

```bash
huskarl validate              # config + unit inventory check
huskarl status                # snapshot: up / busy / queued per scope
sudo huskarl once --dry-run   # compute and show a plan without applying it
sudo huskarl once             # apply one reconcile pass
sudo huskarl run              # run the daemon loop (normally via systemd)
```

When running from source without installing:

```bash
python3 -m huskarl validate -c /path/to/huskarl.toml
```

View logs with:

```bash
journalctl -u huskarl -f
```

### Web UI

The daemon can serve an embedded web UI/API on port 6767 (configure `[web]`, or pass `--web`):

```bash
sudo huskarl run --web       # or set [web] enabled = true
sudo huskarl web-token       # print the operator token
sudo huskarl web-token --rotate
```

It binds to `127.0.0.1` by default; add `"lan"`, `"tailscale"` or an explicit address to `web.bind` to reach it remotely (for example `bind = ["127.0.0.1", "lan", "tailscale"]`; `"lan"` resolves to the primary LAN IPv4 at start time). Token auth is required. The server runs inside the root daemon, so treat the token like a root password, and prefer a Tailscale-only bind or TLS on an untrusted LAN.

The dashboard is read-only until you use its controls: unit start/stop/enable/disable, scope pause/unpause/pin/unpin/drain, and config reload. The web layer never touches systemd itself; it queues commands that the daemon executes between reconcile passes, and every action is written to the audit log.

Runner lifecycle is managed from the same UI: **create** (register with GitHub, install and configure the runner, write the systemd unit, add it to the scope), **activate/deactivate** (enable/start, or stop/disable while staying registered), and **discard permanently** (deregister, remove the unit and runner files, drop it from the config). Installed units that are no longer in any scope appear as orphans: adopt one into the scope matching its GitHub target, or discard it. Create/discard require an admin-scoped `gh` login for the account named in `[web] gh_account`, a pinned `runner_version`, and root access to the runner directories.

The UI also has a raw TOML **config editor** (validated with `config.load` before the live file is replaced, keeping a `.bak`; a successful save also reloads the daemon config), a live-tailing **logs** view (`journalctl -u huskarl`, with a pause toggle), an **audit** view over recent authenticated actions, and an **Access** view for API-key lifecycle, the listening address/port, and connected browser sessions (revocable individually). Bind/port changes take effect after a restart.

### API keys for automation and LLMs

The operator token is a single all-powerful credential. For scripts or an LLM, create scoped API keys instead:

```bash
sudo huskarl api-key create --name agent --scope read --scope control
sudo huskarl api-key list
sudo huskarl api-key rotate <id>
sudo huskarl api-key revoke <id>
```

The secret (`hk_<id>_<secret>`) is printed once and only its hash is stored in `web.api_key_file` (0600). Send it as a bearer token:

```bash
curl -H "Authorization: Bearer hk_..." http://127.0.0.1:6767/api/status
```

| Scope | Allows |
| --- | --- |
| `read` | Status, plan, runners, jobs/operations, budget, audit, logs, OpenAPI, capabilities |
| `control` | Read plus unit/scope controls, runner create/activate/deactivate, job/operation cancel, budget refresh |
| `admin` | Everything, including runner discard (and its preview), config/setup writes, reloads, and API key management |

Keys are rate-limited per minute (`web.api_rate_limit`, overridable per key) and every mutation is audited with the key identity. `GET /api/openapi.json` describes the API and `GET /api/capabilities` reports scopes, limits and features. Mutating requests may send an `Idempotency-Key` header to make retries safe, are capped by `web.api_max_concurrent`, and `?dry_run=1` previews control and runner lifecycle actions without submitting them. Long-running work is pollable through both `/api/jobs/{id}` and the uniform `/api/operations/{id}` resource. `/api/v1/...` is an alias for `/api/...`. The operator token still works as an `admin` bearer credential for backwards compatibility. The Access view exposes the key lifecycle in the browser, along with the listening address/port and connected sessions (`GET /api/clients`), where an admin can revoke another session. The OpenAPI document gives every operation a stable id and describes the shared mutation parameters (`dry_run`, `Idempotency-Key`) and the discard confirmation inputs, so tool catalogs can be generated from it directly.

Discarding a runner is two-phase: `POST /api/runners/{unit}/discard/preview` returns a short-lived (120 s), one-time `confirmation_token`, which must be supplied as `?confirmation_token=...` (or `X-Confirmation-Token`) together with `?confirm=<runner name>` on the `DELETE`.

To serve HTTPS directly, set both `web.tls_cert_file` and `web.tls_key_file` (otherwise terminate TLS at a reverse proxy).

## Configuration notes

| Setting | Default (example) | Purpose |
| --- | ---: | --- |
| `poll_interval` | `20` | Seconds between GitHub API polls (also paces runner disk scans) |
| `idle_per_scope` | `1` | Runners kept warm per idle scope |
| `warm_per_active_scope` | `3` | Target runners per active scope |
| `global_max_busy` | `12` | Hard ceiling on running listeners fleet-wide |
| `mem_guard_mib` | `4096` | Minimum MemAvailable required to scale up |
| `drain_grace_seconds` | `120` | Quiet time before draining idle replicas |
| `start_timeout_seconds` | `90` | Max wait for a runner to start |
| `state_file` | `/var/lib/huskarl/state.json` | Runtime state snapshot path |

### Invariants worth knowing

- **Busy runners are never stopped.** If every candidate is busy, draining is deferred.
- **Failed polls never shrink a scope.** Unknown state preserves current capacity.
- **Memory pressure blocks scale-ups only.** Draining idle listeners remains allowed.
- **Drains stop highest replica numbers first.** Primaries (no `-N` suffix) survive unless a scope drains fully to floor 0 (`idle_per_scope: 0`).
- **Idle floors are never trimmed.** The global cap applies to burst capacity above floors.
- **Cap must exceed total floors.** `idle_per_scope × number_of_scopes` must be below `global_max_busy`, or huskarl refuses to start.

## API budget

Each GitHub poll costs `2 × len(watch_repos)` requests per scope, and polls run once per `poll_interval` seconds. With the shipped example (8 watched repos, 20 s) that is ~2,880 requests/hour against GitHub's 5,000/hour authenticated limit; the production example uses a longer interval to stay well inside it. Adding watched repos increases usage linearly, so raise `poll_interval` or trim the watch list if you approach the limit. Meanwhile the web UI and systemd state refresh every 5 seconds, and huskarl warns when the remaining budget gets low.

## Testing

```bash
for f in tests/test_*.py; do python3 "$f" || exit 1; done
```

The planner is a pure function, so policy rules are exercised without touching systemd. The web UI is a Vite SPA; rebuild its static assets with `cd web && npm install && npm run build` (Node is only needed for that build, not at runtime).

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for development and contribution guidelines.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
