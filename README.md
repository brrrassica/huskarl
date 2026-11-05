# huskarl — GitHub Actions runner capacity governor

Keeps opencode-sam's 18 self-hosted GitHub Actions runners from sitting idle
in RAM 24/7 while still serving bursts.

## Why

18 always-on runner listeners cost ~2.3 GB RSS and ~80 MB swap while doing
nothing. huskarl keeps one warm runner per scope and starts extra replicas only
while a scope actually has queued or running work.

## Policy

| Rule | Default |
|---|---|
| Runners kept warm per idle scope | 1 (`idle_per_scope`) |
| Runners allowed per active scope | 3 (`warm_per_active_scope`) |
| Global cap on running listeners | 12 (`global_max_busy`) |
| Scale-up blocked below | 4096 MiB MemAvailable |
| Quiet time before draining | 120 s |

Invariants worth knowing:

- **A busy runner is never stopped.** Busy means a `Runner.Worker` child exists
  under the unit's `MainPID`, so detection needs no job hooks. If every
  candidate is busy the drain defers to the next pass.
- **A failed poll never shrinks a scope.** Unknown state holds current capacity,
  because mistaking an API error for "queue empty" would drain mid-work.
- **Memory pressure blocks scale-ups but still permits draining.** Stopping an
  idle listener is always safe; starting one is what needs headroom.
- **Only redundant replicas stop.** Primaries (no `-N` suffix) survive.
- **Idle floors are never trimmed.** The global cap is applied to burst
  capacity above the floors. Floors are what make a runner appear instantly
  when work lands; trimming them starves every scope at once.
- **The cap must exceed the total of all floors.** `idle_per_scope x scopes`
  must stay below `global_max_busy` or no scope could ever scale up. huskarl
  refuses to start in that state — it is a silent, healthy-looking failure.

## Install

```bash
sudo install -d -m 0700 /etc/huskarl /var/lib/huskarl
sudo cp huskarl.example.toml /etc/huskarl/huskarl.toml
sudo vim /etc/huskarl/huskarl.toml          # set watch_repos for your org scope

# Token: prefer a file over an env var so `gh auth switch` cannot break it.
gh auth token --user brrrassica | sudo tee /etc/huskarl/token >/dev/null
sudo chmod 600 /etc/huskarl/token

sudo cp systemd/huskarl.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now huskarl

# Stop the runner units from autostarting at boot; huskarl owns their lifecycle.
sudo systemctl disable 'actions.runner.*'
```

## Usage

```bash
huskarl validate          # config + unit inventory check
huskarl status            # snapshot: up / busy / queued per scope
sudo huskarl once --dry-run   # show the plan, change nothing
sudo huskarl once             # apply one reconcile pass
journalctl -u huskarl -f
```

`huskarl` is importable directly (`python3 -m huskarl ...`) but is not on
`PATH`; use the module form or add a symlink.

## API budget

Each poll costs `2 x len(watch_repos)` requests per scope, every
`poll_interval` seconds. At the shipped defaults (8 watched repos, 20 s) that is
~2880 requests/hour against the 5000/hour authenticated limit. Adding repos to
an org scope raises this linearly — check the arithmetic before growing the
list, or raise `poll_interval`. huskarl warns at 15% remaining budget.

## Tests

```bash
python3 tests/test_planner.py     # no deps, no root, no network
```

The planner is a pure function, so every policy rule above is asserted without
touching systemd.

## Scope mapping

Scopes are explicit in config rather than parsed from unit names. The unit-name
token (`acabtech-ESP32_SNMPv3`, `brrrassica-openrator`, ...) is a lossy encoding
of the repo (underscores, dashes, owner case), and a wrong guess would point a
scope at the wrong repo's queue. Listing units explicitly makes a typo a
startup warning instead of a silent misroute.

`attic/` holds the superseded first-draft modules (hook-based busy detection,
YAML config); they are not imported.
