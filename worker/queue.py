"""The job queue, seen from a worker: claim a job, then finish it.

Claiming is one statement: pick the oldest claimable row with FOR UPDATE SKIP
LOCKED (concurrent workers skip rows another worker is claiming, so no job is
taken twice) and mark it running under a lease. A row is claimable when it is
queued and due, or running with an expired lease (its worker died).

Finishing is fenced: it only applies if this worker still holds the job (same
worker_id and attempt, still running). If the lease expired and another worker
took the job, the late result is dropped instead of overwriting theirs.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from ingest.store import StoreUnavailable

FinalStatus = Literal["done", "queued", "dead"]


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    alert: dict[str, Any]  # as stored by ingest (ingest.alerts.Alert, JSON)
    attempt: int  # 1 on the first try
    worker_id: str


@dataclass(frozen=True)
class Outcome:
    status: FinalStatus
    result: dict[str, Any] | None = None  # InvestigationResult.to_dict(), if the run produced one
    error: str | None = None
    retry_in_s: float = 0.0  # for status "queued"


class JobQueue(Protocol):
    def claim(self, worker_id: str, lease_s: int) -> ClaimedJob | None: ...
    def finish(self, job: ClaimedJob, outcome: Outcome) -> bool: ...


_CLAIM = """
WITH next AS (
    SELECT id FROM investigation_jobs
    WHERE (status = 'queued' AND run_after <= now())
       OR (status = 'running' AND lease_until < now())
    ORDER BY created_at, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE investigation_jobs j
SET status = 'running', attempts = j.attempts + 1, worker_id = %(worker)s,
    lease_until = now() + make_interval(secs => %(lease)s), updated_at = now()
FROM next WHERE j.id = next.id
RETURNING j.id, j.alert, j.attempts
"""

_FINISH = """
UPDATE investigation_jobs
SET status = %(status)s, last_error = %(error)s, worker_id = NULL, lease_until = NULL,
    run_after = now() + make_interval(secs => %(retry)s), updated_at = now()
WHERE id = %(id)s AND worker_id = %(worker)s AND attempts = %(attempt)s AND status = 'running'
"""

_RESULT = """
INSERT INTO investigation_results (job_id, attempt, stop, report, result)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (job_id, attempt) DO NOTHING
"""


class PostgresJobQueue:
    def __init__(self, dsn: str, max_size: int = 4) -> None:
        self._pool = ConnectionPool(dsn, min_size=1, max_size=max_size, open=False, timeout=5)

    def open(self, timeout: float = 10) -> None:
        self._pool.open(wait=True, timeout=timeout)

    def close(self) -> None:
        self._pool.close()

    def claim(self, worker_id: str, lease_s: int) -> ClaimedJob | None:
        with self._conn() as conn:
            row = conn.execute(_CLAIM, {"worker": worker_id, "lease": lease_s}).fetchone()
        if row is None:
            return None
        return ClaimedJob(id=row[0], alert=row[1], attempt=row[2], worker_id=worker_id)

    def finish(self, job: ClaimedJob, outcome: Outcome) -> bool:
        with self._conn() as conn, conn.transaction():
            cur = conn.execute(_FINISH, {
                "status": outcome.status, "error": outcome.error, "retry": outcome.retry_in_s,
                "id": job.id, "worker": job.worker_id, "attempt": job.attempt,
            })
            if cur.rowcount == 0:
                return False  # lease lost: another worker owns this job now
            if outcome.result is not None:
                r = outcome.result
                conn.execute(_RESULT, (job.id, job.attempt, r["stop"], Jsonb(r["report"]), Jsonb(r)))
        return True

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        try:
            with self._pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError) as e:
            raise StoreUnavailable(str(e)) from e


@dataclass
class _Row:
    id: int
    alert: dict[str, Any]
    status: str = "queued"
    attempts: int = 0
    run_after: datetime = field(default_factory=lambda: datetime.now(UTC))
    worker_id: str | None = None
    lease_until: datetime | None = None
    last_error: str | None = None


class InMemoryJobQueue:
    """Same semantics as PostgresJobQueue, for tests. `now` can be moved."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.rows: dict[int, _Row] = {}
        self.results: dict[tuple[int, int], dict[str, Any]] = {}
        self.offset = timedelta()

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def add(self, alert: dict[str, Any]) -> int:
        with self._lock:
            job_id = next(self._ids)
            self.rows[job_id] = _Row(job_id, alert)
            return job_id

    def claim(self, worker_id: str, lease_s: int) -> ClaimedJob | None:
        with self._lock:
            now = self.now()
            for r in sorted(self.rows.values(), key=lambda r: r.id):
                due = r.status == "queued" and r.run_after <= now
                expired = r.status == "running" and r.lease_until is not None and r.lease_until < now
                if due or expired:
                    r.status, r.attempts, r.worker_id = "running", r.attempts + 1, worker_id
                    r.lease_until = now + timedelta(seconds=lease_s)
                    return ClaimedJob(r.id, r.alert, r.attempts, worker_id)
            return None

    def finish(self, job: ClaimedJob, outcome: Outcome) -> bool:
        with self._lock:
            r = self.rows[job.id]
            if (r.status, r.worker_id, r.attempts) != ("running", job.worker_id, job.attempt):
                return False
            r.status, r.last_error, r.worker_id, r.lease_until = outcome.status, outcome.error, None, None
            r.run_after = self.now() + timedelta(seconds=outcome.retry_in_s)
            if outcome.result is not None:
                self.results.setdefault((job.id, job.attempt), outcome.result)
            return True
