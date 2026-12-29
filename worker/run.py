"""The worker loop: claim a job, investigate, finish it; repeat until stopped.

What happens to a job:

    investigation produced a report (any stop but llm_error)  → done
    model API failed (llm_error) or the code raised           → queued again, later
        ... on the last allowed attempt                       → dead (dead-letter queue)
    worker died mid-job (lease expired)                       → claimed again by any worker

halted (REQUIRES_HUMAN) and budget_exhausted count as done: they are answers
("a human must look", "ran out of budget"), and retrying would repeat them.
Every attempt that produced a result is stored, failed ones included.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from prometheus_client import Counter, Histogram

from ingest.store import StoreUnavailable
from worker import trace_metrics
from worker.queue import ClaimedJob, JobQueue, Outcome

log = logging.getLogger("worker")

# Alert (as stored by ingest) in, InvestigationResult.to_dict() out.
Investigator = Callable[[dict[str, Any]], dict[str, Any]]

MAX_RETRY_DELAY_S = 3600

JOBS = Counter("worker_jobs_total", "Jobs finished by this worker, by outcome",
               ["outcome"])  # done | retry | dead | lost
JOB_SECONDS = Histogram("worker_job_seconds", "Wall time of one attempt",
                        buckets=(5, 15, 30, 60, 120, 300, 600, 900))


class Worker:
    def __init__(self, queue: JobQueue, investigate: Investigator, *, worker_id: str,
                 max_attempts: int = 3, retry_base_s: float = 30.0, lease_s: int = 900,
                 poll_interval_s: float = 2.0) -> None:
        self.queue, self.investigate, self.worker_id = queue, investigate, worker_id
        self.max_attempts, self.retry_base_s = max_attempts, retry_base_s
        self.lease_s, self.poll_interval_s = lease_s, poll_interval_s
        self.stopping = threading.Event()

    def process_one(self) -> bool:
        """Claim and handle one job. False if there was none to claim."""
        job = self.queue.claim(self.worker_id, self.lease_s)
        if job is None:
            return False
        log.info("job %s attempt %s: %s", job.id, job.attempt, _describe(job.alert))
        if job.attempt > self.max_attempts:
            # Only reachable through expired leases: the worker died on every attempt.
            self._finish(job, Outcome("dead", error="lease expired on every attempt"))
            return True

        started = time.monotonic()
        try:
            result = self.investigate(job.alert)
        except Exception as e:  # any bug or outage: the job must not be lost
            log.exception("job %s attempt %s raised", job.id, job.attempt)
            outcome = self._failure(job, f"{type(e).__name__}: {e}", None)
        else:
            try:
                trace_metrics.observe(result)
            except Exception:  # metrics must never lose a job
                log.exception("job %s: trace metrics failed", job.id)
            if result["stop"] == "llm_error":
                outcome = self._failure(job, result["report"]["summary"], result)
            else:
                outcome = Outcome("done", result)
        JOB_SECONDS.observe(time.monotonic() - started)
        self._finish(job, outcome)
        return True

    def run(self) -> None:
        """Loop until stop() is called; the job in hand is finished first."""
        while not self.stopping.is_set():
            try:
                busy = self.process_one()
            except StoreUnavailable as e:
                log.warning("queue unavailable: %s", e)
                busy = False
            except Exception:  # a dead thread would stop this worker silently
                log.exception("unexpected error in the worker loop")
                busy = False
            if not busy:
                self.stopping.wait(self.poll_interval_s)

    def stop(self) -> None:
        self.stopping.set()

    def _failure(self, job: ClaimedJob, error: str, result: dict[str, Any] | None) -> Outcome:
        if job.attempt >= self.max_attempts:
            return Outcome("dead", result, error)
        delay = min(MAX_RETRY_DELAY_S, self.retry_base_s * 2 ** (job.attempt - 1))
        return Outcome("queued", result, error, retry_in_s=delay)

    def _finish(self, job: ClaimedJob, outcome: Outcome) -> None:
        kept = self.queue.finish(job, outcome)
        label = {"done": "done", "queued": "retry", "dead": "dead"}[outcome.status] if kept else "lost"
        JOBS.labels(label).inc()
        stop = outcome.result["stop"] if outcome.result else None
        if not kept:
            log.warning("job %s attempt %s: lease lost, result dropped", job.id, job.attempt)
        elif outcome.status == "done":
            log.info("job %s done (stop=%s)", job.id, stop)
        elif outcome.status == "queued":
            log.warning("job %s attempt %s failed, retry in %.0fs: %s", job.id, job.attempt,
                        outcome.retry_in_s, outcome.error)
        else:
            log.error("job %s dead after %s attempts: %s", job.id, job.attempt, outcome.error)


def _describe(alert: dict[str, Any]) -> str:
    labels = alert.get("labels", {})
    where = "/".join(v for v in (labels.get("namespace"), labels.get("pod") or labels.get("service")) if v)
    return f"{labels.get('alertname', '?')} {where}".strip()
