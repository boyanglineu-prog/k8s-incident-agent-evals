"""Job store: where queued investigations live.

PostgresJobStore is the real one. Dedupe is a UNIQUE constraint, so it holds
across any number of ingest replicas and survives restarts.
InMemoryJobStore is for tests.
"""

import itertools
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from typing import Literal, Protocol

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from ingest.alerts import Alert

Source = Literal["alertmanager", "manual"]


class StoreUnavailable(Exception):
    """The store cannot be reached. Callers answer 503 so the sender retries."""


@dataclass(frozen=True)
class NewJob:
    dedupe_key: str
    alert: Alert
    source: Source


@dataclass(frozen=True)
class EnqueueResult:
    job_id: int
    created: bool  # False: a job with this dedupe_key already existed


class JobStore(Protocol):
    def enqueue(self, job: NewJob) -> EnqueueResult: ...
    def queued_count(self) -> int: ...
    def ping(self) -> None: ...


class InMemoryJobStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._by_key: dict[str, int] = {}
        self.jobs: dict[int, NewJob] = {}
        self.available = True  # set False to simulate an outage

    def _check(self) -> None:
        if not self.available:
            raise StoreUnavailable("in-memory store marked unavailable")

    def enqueue(self, job: NewJob) -> EnqueueResult:
        with self._lock:
            self._check()
            if job.dedupe_key in self._by_key:
                return EnqueueResult(self._by_key[job.dedupe_key], created=False)
            job_id = next(self._ids)
            self._by_key[job.dedupe_key] = job_id
            self.jobs[job_id] = job
            return EnqueueResult(job_id, created=True)

    def queued_count(self) -> int:
        with self._lock:
            self._check()
            return len(self.jobs)

    def ping(self) -> None:
        self._check()


_INSERT = """
INSERT INTO investigation_jobs (dedupe_key, fingerprint, alertname, source, alert)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (dedupe_key) DO NOTHING
RETURNING id
"""


class PostgresJobStore:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 5) -> None:
        self._pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, open=False, timeout=5
        )

    def open(self, timeout: float = 10) -> None:
        self._pool.open(wait=True, timeout=timeout)

    def close(self) -> None:
        self._pool.close()

    def init_schema(self) -> None:
        sql = files("ingest").joinpath("schema.sql").read_text()
        with self._conn() as conn:
            # Serialize concurrent replicas: CREATE ... IF NOT EXISTS can race.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('incident_agent.schema'))"
            )
            conn.execute(sql)

    def enqueue(self, job: NewJob) -> EnqueueResult:
        a = job.alert
        params = (
            job.dedupe_key,
            a.fingerprint,
            a.alertname,
            job.source,
            Jsonb(a.model_dump(mode="json")),
        )
        with self._conn() as conn:
            row = conn.execute(_INSERT, params).fetchone()
            if row is not None:
                return EnqueueResult(row[0], created=True)
            # Conflict: the other row is committed by now (ON CONFLICT waits).
            row = conn.execute(
                "SELECT id FROM investigation_jobs WHERE dedupe_key = %s",
                (job.dedupe_key,),
            ).fetchone()
            return EnqueueResult(row[0], created=False)

    def queued_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT count(*) FROM investigation_jobs WHERE status = 'queued'"
            ).fetchone()
            return row[0]

    def ping(self) -> None:
        with self._conn() as conn:
            conn.execute("SELECT 1")

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        """A pooled connection; commits on success. Driver and pool failures
        surface as StoreUnavailable."""
        try:
            with self._pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError) as e:
            raise StoreUnavailable(str(e)) from e
