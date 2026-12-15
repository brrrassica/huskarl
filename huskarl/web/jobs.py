"""Background jobs for long web actions (provisioning, discard).

A single worker serializes runner lifecycle operations so two jobs cannot
fight over the same unit or config file. Jobs expose progress lines and a
cooperative cancel flag; the job function checks `cancelled()` between steps.
"""

from __future__ import annotations

import concurrent.futures
import secrets
import threading
import time


class Job:
    def __init__(self, job_id: str, kind: str) -> None:
        self.id = job_id
        self.kind = kind
        self.status = "pending"  # pending | running | ok | error | cancelled
        self.progress: list[str] = []
        self.result = None
        self.error = ""
        self.created = time.time()
        self.started: float | None = None
        self.finished: float | None = None
        self._cancel = threading.Event()
        self.future: concurrent.futures.Future | None = None

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "progress": list(self.progress),
            "result": self.result,
            "error": self.error,
            "created": self.created,
            "started": self.started,
            "finished": self.finished,
        }


class JobRegistry:
    def __init__(self, max_workers: int = 1, keep: int = 50) -> None:
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="huskarl-job")
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._keep = keep

    def submit(self, kind: str, fn) -> Job:
        job = Job(secrets.token_urlsafe(8), kind)
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._prune()
        job.future = self._executor.submit(self._run, job, fn)
        return job

    def _prune(self) -> None:
        while len(self._order) > self._keep:
            oldest = self._order[0]
            job = self._jobs.get(oldest)
            if job is not None and job.status in ("pending", "running"):
                break
            self._order.pop(0)
            self._jobs.pop(oldest, None)

    def _run(self, job: Job, fn) -> None:
        with self._lock:
            job.status = "running"
            job.started = time.time()

        def progress(message: str) -> None:
            with self._lock:
                job.progress.append(message)

        try:
            result = fn(progress=progress, cancelled=lambda: job.cancelled)
        except Exception as exc:  # reported through the job, never the thread
            with self._lock:
                job.status = "cancelled" if job.cancelled else "error"
                job.error = str(exc)
        else:
            with self._lock:
                job.status = "ok"
                job.result = result
        finally:
            with self._lock:
                job.finished = time.time()

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.snapshot() if job is not None else None

    def list(self) -> list[dict]:
        with self._lock:
            return [self._jobs[jid].snapshot()
                    for jid in reversed(self._order) if jid in self._jobs]

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in ("pending", "running"):
                return False
            job.cancel()
            return True

    def wait(self, job_id: str, timeout: float | None = None) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.future is not None:
            job.future.result(timeout=timeout)
        return self.get(job_id)

    def shutdown(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                if job.status in ("pending", "running"):
                    job.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)
