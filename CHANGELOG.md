# Changelog

All notable changes to huskarl are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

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
