# Changelog

All notable changes to huskarl are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.8] - 2026-12-17

### Added

- Overview metric tooltips now include lm-sensors temperatures when the host
  exposes them. CPU usage shows one average package temperature per physical
  CPU (per-core values are ignored), disk available shows the hottest zone for
  each disk, and memory available shows each RAM module that reports a
  temperature. Hosts without matching hwmon sensors keep their existing
  tooltips unchanged.

## [0.1.7] - 2026-12-16

### Fixed

- The web server now retries binding `tailscale` and `lan` addresses in the
  background when they are not available yet at start-up (for example when
  the host boots before Tailscale comes up). Previously those addresses were
  skipped with a warning and the UI stayed unreachable on them until the
  service was restarted manually.

## [0.1.6] - 2026-12-15

### Fixed

- The provisioning PATH drop-in is now written to the correct
  `<unit>.service.d` directory; it previously doubled the `.service` suffix
  (`<unit>.service.service.d`), so systemd ignored it. The runner's `.path`
  file still carried the fix, which is why job behaviour was unaffected.

## [0.1.5] - 2026-12-15

### Fixed

- Runner provisioning now also writes the runner's own `.path` file (not just
  a systemd `PATH` drop-in) when adding the runner user's `~/.cargo/bin`, since
  `runsvc.sh` overwrites `PATH` from `.path` at start-up when that file exists.
  Without this, jobs needing a user-installed Rust toolchain (e.g.
  `espup install`) still failed with "Rust is not installed".

## [0.1.4] - 2026-12-15

### Added

- Provisioned runners can be registered with extra GitHub labels via the
  `POST /api/runners` `labels` field, so repo workflows pinned to
  `[self-hosted, <org-label>, <scope>]` pick them up instead of
  GitHub-hosted runners.

### Fixed

- Runner provisioning no longer runs `config.sh` as root (it refuses to run
  with sudo); when the daemon runs as root it now drops to the configured
  runner user in-process via a `preexec` setuid hook. Note: the shipped unit
  now sets `NoNewPrivileges=no` and `RestrictSUIDSGID=no` — under
  `NoNewPrivileges=yes` the daemon's setuid(2) fails with EPERM even for
  root holding `cap_setuid`, and `RestrictSUIDSGID=yes` seccomp-blocks the
  setuid/setgid/setgroups syscalls outright (breaking `runuser`/`sudo` too).
- The Jobs view shows when each job was requested, started and finished, plus
  its duration, and jobs now expose a `started` timestamp in the API.
- Provisioning adds a systemd drop-in to each runner unit that puts the runner
  user's `~/.cargo/bin` on `PATH`, so jobs relying on a user-installed Rust
  toolchain (e.g. `espup install`) find `rustup`/`cargo`.

## [0.1.3] - 2026-12-14

Bug, UX, interface and documentation fixes found in self-review, plus the
Access and Audit views and orphan runner management.

### Added

- Access view for the complete API-key lifecycle (create, rotate, revoke, with
  scopes, expiry, rate limit and last use), listening address/port editing, and
  connected browser sessions with per-session revocation.
- Audit view backed by `GET /api/audit`.
- Adopt and discard actions for orphaned runner units, and an `unpin` scope
  action that clears a pin without resuming a paused scope.
- The last reconcile plan is shown on the Overview instead of living only in
  a tooltip.
- The served version is shown next to the Huskarl title in the sidebar.

### Changed

- Action failures stay visible until dismissed instead of disappearing on the
  next 5-second refresh.
- The logs view live-tails the journal, with a pause toggle.
- The Access view distinguishes errors from confirmations and shows when each
  API key was created.
- `huskarl api-key list` shows expiry, per-key rate limit and readable
  timestamps.
- The OpenAPI document has stable operation ids and documents `dry_run`,
  `Idempotency-Key`, and the discard `confirm`/confirmation-token parameters.

### Fixed

- Rotating an expired API key is refused instead of returning another
  unusable secret.
- Creating an API key with an expiry in the past (or a non-finite
  `expires_at`/`expires_days`) is rejected instead of storing an unusable key.
- The session cookie is marked `Secure` when the daemon serves HTTPS directly.
- `huskarl api-key create --rate-limit 0` is rejected instead of silently
  falling back to the default.
- `HEAD` requests are routed like `GET` (without a body) instead of returning
  405 on read endpoints.
- An installed runner unit can no longer be adopted into a scope with a
  different GitHub target, or into a scope when another scope already owns it.
- Orphaned runner units can be discarded even when they are no longer in the
  config, as long as a configured scope matches their GitHub target.
- Setup rejects an empty GitHub host instead of writing an unusable value.

## [0.1.2] - 2026-12-14

Automation-facing REST API: scoped API keys, a machine-readable contract,
and safer mutations for LLM-driven control.

### Added

- Scoped API keys (`read`, `control`, `admin`) in `web.api_key_file`, stored as
  SHA-256 hashes with per-key expiry, revocation, last-used tracking and
  request limits. Secrets are returned once.
- `huskarl api-key create|list|revoke|rotate` plus admin REST endpoints under
  `/api/keys`.
- OpenAPI 3.1 document at `/api/openapi.json` and capability discovery at
  `/api/capabilities`.
- `/api/v1/...` as a stable alias for the existing `/api/...` routes.
- `Idempotency-Key` support for mutation retries.
- `?dry_run=1` previews for control operations and runner lifecycle actions.
- Two-phase confirmation tokens for runner discard: a preview endpoint issues
  a short-lived, one-time token that the destructive request must present.
- Uniform `/api/operations` resources alongside `/api/jobs`, and a cap on
  concurrent mutating requests (`web.api_max_concurrent`).
- Optional native HTTPS via `web.tls_cert_file` and `web.tls_key_file`.
- Automation access audit entries carrying key identity and request ids, plus
  `X-Request-ID` correlation on responses.
- Strict `application/json` content-type enforcement for request bodies.

### Changed

- Configuration, setup, reload and runner-discard endpoints now require the
  `admin` scope.
- Bearer authentication accepts API keys; the operator token remains an
  `admin` credential for backwards compatibility.

### Fixed

- Idempotent mutation replays require the presented credential to still be
  valid, so a revoked API key cannot replay a cached success.

[0.1.2]: https://github.com/brrrassica/huskarl/releases/tag/v0.1.2

## [0.1.1] - 2026-12-13

Follow-up fixes after the first release.

### Changed

- Overview scope cards and runner rows now sort active entries first, with
  everything else alphabetical.
- Metric labels and hints wrap on narrow screens instead of being clipped to
  an ellipsis.
- The GitHub API budget tooltip reports that it is waiting for the first
  GitHub response until a rate limit is known.

### Fixed

- Reloading the configuration now resets the GitHub poll and runner disk-scan
  throttles, so a changed `poll_interval` or scope list takes effect on the
  next pass.
- Plan logging, GitHub budget checks, and state fsyncs follow the GitHub poll
  cadence instead of repeating on every 5-second UI tick.
- Saving state with no state file configured no longer writes a stray `.tmp`
  file next to the process working directory.
- The wheel ships the web UI brand images (`huskarl.png`, `favicon.png`), so an
  installed UI no longer shows a broken logo or favicon.
- Removed unused imports.

[0.1.1]: https://github.com/brrrassica/huskarl/releases/tag/v0.1.1

## [0.1.0] - 2026-12-12

First release.

### Added

- GitHub Actions self-hosted runner capacity governor with a pluggable planner.
- Embedded web UI (served on port 6767) with a token-authenticated API.
- Collapsible, categorized sidebar navigation and hash-routed views for
  Overview, Runners, Jobs, Configuration, Logs, and Settings.
- First-login onboarding wizard covering GitHub identity, runner defaults, and
  network binding; re-runnable from Settings.
- Runner lifecycle management from the web UI: create, activate, and discard,
  with confirm-by-name, a busy guard, and an audit log.
- Web configuration editor that preserves TOML comments and validates before
  writing, plus a live logs view.
- `web.bind` accepts explicit addresses and the `"lan"` and `"tailscale"`
  keywords, which resolve to the primary LAN IPv4 and Tailscale IPv4 at start.
- Two-speed daemon loop: GitHub is polled on the configured `poll_interval`
  while systemd state and the web UI refresh every 5 seconds.
- Overview cards explain what each number counts, with host CPU usage shown
  between the GitHub API budget and available memory.
- The GitHub API budget card can force a live rate-limit readout; the value is
  shown only after GitHub has answered.
- Branded web UI using the Huskarl logo as favicon and sidebar mark, with the
  app titled "Huskarl - Self Hosted GH Runner Manager".
- Overview adds a Disk available card for the filesystem holding `/home` (or
  `/` when `/home` is not separate), and the memory and disk tooltips report
  total capacity plus the share used by GitHub runner processes.
- systemd unit and example configuration.

[0.1.0]: https://github.com/brrrassica/huskarl/releases/tag/v0.1.0
