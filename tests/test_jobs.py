"""Background job registry: progress, results, errors, cancellation."""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huskarl.web.jobs import JobRegistry


def test_job_runs_reports_progress_and_result():
    registry = JobRegistry(max_workers=1)
    try:
        def work(progress, cancelled):
            progress("step one")
            return {"ok": True}

        job = registry.submit("demo", work)
        snap = registry.wait(job.id, timeout=5)
        assert snap["status"] == "ok"
        assert snap["progress"] == ["step one"]
        assert snap["result"] == {"ok": True}
        assert registry.get(job.id)["status"] == "ok"
    finally:
        registry.shutdown()


def test_job_error_is_captured():
    registry = JobRegistry(max_workers=1)
    try:
        def boom(progress, cancelled):
            raise RuntimeError("kaput")

        job = registry.submit("demo", boom)
        snap = registry.wait(job.id, timeout=5)
        assert snap["status"] == "error"
        assert "kaput" in snap["error"]
    finally:
        registry.shutdown()


def test_job_cancel_sets_cancelled_status():
    registry = JobRegistry(max_workers=1)
    try:
        def slow(progress, cancelled):
            for _ in range(300):
                if cancelled():
                    raise RuntimeError("cancelled")
                time.sleep(0.01)
            return {"ok": True}

        job = registry.submit("demo", slow)
        assert registry.cancel(job.id) is True
        snap = registry.wait(job.id, timeout=10)
        assert snap["status"] == "cancelled"
        assert registry.cancel(job.id) is False
    finally:
        registry.shutdown()


def test_unknown_job_lookup():
    registry = JobRegistry(max_workers=1)
    try:
        assert registry.get("nope") is None
        assert registry.cancel("nope") is False
    finally:
        registry.shutdown()


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {name}: {exc}")
            except Exception as exc:
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"\n{'FAILED' if failed else 'ALL PASS'} ({failed} failures)")
    raise SystemExit(1 if failed else 0)
