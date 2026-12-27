"""PostgresJobQueue against a real database (jobs enqueued by ingest's store).

Skipped unless INGEST_TEST_DATABASE_URL points at a throwaway database:
the tests drop and recreate the tables.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import psycopg
import pytest

from ingest.alerts import Alert
from ingest.store import NewJob, PostgresJobStore
from worker.queue import Outcome, PostgresJobQueue
from worker.run import Worker

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")


def enqueue(store, n=1):
    for i in range(n):
        a = Alert(fingerprint=f"f{i}", alertname="KubePodCrashLooping", status="firing",
                  labels={"alertname": "KubePodCrashLooping", "namespace": "inference", "pod": f"p{i}"},
                  annotations={}, starts_at=datetime(2026, 12, 26, 10, tzinfo=UTC))
        store.enqueue(NewJob(a.dedupe_key, a, "alertmanager"))


def row(job_id):
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT status, attempts, worker_id, last_error, run_after > now() "
                            "FROM investigation_jobs WHERE id = %s", (job_id,)).fetchone()


def results(job_id):
    with psycopg.connect(DSN) as conn:
        return conn.execute("SELECT attempt, stop, report->>'summary' FROM investigation_results "
                            "WHERE job_id = %s ORDER BY attempt", (job_id,)).fetchall()


@pytest.fixture
def pg():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS investigation_results, investigation_jobs")
    store = PostgresJobStore(DSN)
    store.open()
    store.init_schema()
    queue = PostgresJobQueue(DSN, max_size=10)
    queue.open()
    yield store, queue
    queue.close()
    store.close()


def test_claim_finish_and_result(pg):
    store, q = pg
    enqueue(store)
    job = q.claim("w1", lease_s=60)
    assert job.attempt == 1 and job.alert["labels"]["pod"] == "p0"
    assert row(job.id)[:3] == ("running", 1, "w1")
    assert q.claim("w2", lease_s=60) is None  # running and leased: not claimable

    res = {"stop": "report", "report": {"summary": "ok"}}
    assert q.finish(job, Outcome("done", res))
    assert row(job.id)[:3] == ("done", 1, None) and results(job.id) == [(1, "report", "ok")]
    assert store.queued_count() == 0


def test_retry_is_not_claimable_until_due(pg):
    store, q = pg
    enqueue(store)
    job = q.claim("w1", lease_s=60)
    assert q.finish(job, Outcome("queued", error="503", retry_in_s=60))
    status, attempts, _, error, later = row(job.id)
    assert (status, attempts, error, later) == ("queued", 1, "503", True)
    assert q.claim("w1", lease_s=60) is None


def test_expired_lease_is_reclaimed_and_stale_finish_is_fenced(pg):
    store, q = pg
    enqueue(store)
    stale = q.claim("w1", lease_s=1)
    time.sleep(1.5)
    fresh = q.claim("w2", lease_s=60)
    assert (fresh.id, fresh.attempt) == (stale.id, 2)

    assert not q.finish(stale, Outcome("done", {"stop": "report", "report": {"summary": "late"}}))
    assert q.finish(fresh, Outcome("done", {"stop": "report", "report": {"summary": "w2"}}))
    assert results(fresh.id) == [(2, "report", "w2")]


def test_concurrent_claims_never_share_a_job(pg):
    store, q = pg
    enqueue(store, 30)

    def drain(i):
        got = []
        while (job := q.claim(f"w{i}", lease_s=60)) is not None:
            got.append(job.id)
        return got

    with ThreadPoolExecutor(8) as ex:
        claimed = [j for got in ex.map(drain, range(8)) for j in got]
    assert len(claimed) == 30 and len(set(claimed)) == 30


def test_worker_end_to_end_with_dead_letter(pg):
    store, q = pg
    enqueue(store)
    w = Worker(q, lambda a: {"stop": "llm_error", "report": {"summary": "429"}}, worker_id="w1",
               max_attempts=2, retry_base_s=0, lease_s=60, poll_interval_s=0.01)
    assert w.process_one() and w.process_one()
    assert row(1)[:2] == ("dead", 2) and [r[0] for r in results(1)] == [1, 2]
