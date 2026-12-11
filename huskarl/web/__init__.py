"""Embedded web UI for huskarl.

The server runs inside the daemon (see ``Daemon.start_web``) and exposes a
token-authenticated JSON API plus the built SPA assets. GitHub admin work is
delegated to the ``gh`` CLI; huskarl never stores a GitHub token for it.
"""
