# Contributing

Thanks for your interest in improving huskarl.

## Development setup

huskarl uses only the Python standard library at runtime (Python 3.11+). Clone the repository and run it directly from source:

```bash
git clone https://github.com/brrrassica/huskarl.git
cd huskarl
python3 -m huskarl --help
```

## Tests

The planner is implemented as a pure function and is covered by dependency-free unit tests. Every test module is standalone runnable:

```bash
for f in tests/test_*.py; do python3 "$f" || exit 1; done
```

The web UI is a Vite SPA under `web/`; rebuild its static assets with `cd web && npm install && npm run build`. Please run both before submitting changes.

## Guidelines

- Keep changes consistent with the existing code style and structure.
- Prefer small, focused patches that are easy to review.
- When changing scheduling or safety behavior, add or update planner tests to cover the new case.
- Avoid introducing runtime dependencies unless they are clearly justified.

## Reporting issues

When reporting a bug, include:

- your `huskarl.toml` shape (redact secrets and private details),
- relevant `huskarl status` / `journalctl -u huskarl` output,
- the expected behavior and what happened instead,
- steps to reproduce, if possible.
