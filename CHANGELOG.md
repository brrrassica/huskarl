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
- systemd unit and example configuration.

[0.1.0]: https://github.com/brrrassica/huskarl/releases/tag/v0.1.0
