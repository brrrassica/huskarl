"""Minimal logging helper writing to stderr (captured by journald)."""

from __future__ import annotations

import sys
import time

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
_threshold = 20


def set_level(name: str) -> None:
    global _threshold
    _threshold = _LEVELS.get(name.lower(), 20)


def _emit(level: str, msg: str) -> None:
    if _LEVELS[level] < _threshold:
        return
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    print(f"{ts} {level.upper():5s} {msg}", file=sys.stderr, flush=True)


def debug(msg: str) -> None:
    _emit("debug", msg)


def info(msg: str) -> None:
    _emit("info", msg)


def warn(msg: str) -> None:
    _emit("warn", msg)


def error(msg: str) -> None:
    _emit("error", msg)
