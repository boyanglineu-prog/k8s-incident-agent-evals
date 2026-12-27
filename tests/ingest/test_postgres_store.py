"""PostgresJobStore against a real database.

Skipped unless INGEST_TEST_DATABASE_URL points at a throwaway database:
the tests drop and recreate the investigation_jobs table.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import psycopg
import pytest

from ingest.alerts import Alert
from ingest.store import NewJob, PostgresJobStore, StoreUnavailable

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")


def alert(fp="f1") -> Alert:
    return Alert(
        fingerprint=fp,
        alertname="KubePodCrashLooping",
        status="firing",
        labels={"alertname": "KubePodCrashLooping", "namespace": "default"},
        annotations={},
        starts_at=datetime(2026, 12, 24, 10, tzinfo=UTC),
    )


@pytest.fixture
def pg():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS investigation_results, investigation_jobs")
    store = PostgresJobStore(DSN, max_size=10)
    store.open()
    store.init_schema()
    yield store
    store.close()


def test_enqueue_and_dedupe(pg):
    first = pg.enqueue(NewJob("k1", alert(), "alertmanager"))
    again = pg.enqueue(NewJob("k1", alert(), "alertmanager"))
    other = pg.enqueue(NewJob("k2", alert("f2"), "alertmanager"))
    assert first.created and not again.created and other.created
    assert again.job_id == first.job_id
    assert pg.queued_count() == 2


def test_stored_alert_is_the_normalized_json(pg):
    pg.enqueue(NewJob("k1", alert(), "manual"))
    with psycopg.connect(DSN) as conn:
        source, doc, status = conn.execute("SELECT source, alert, status FROM investigation_jobs").fetchone()
    assert (source, status) == ("manual", "queued")
    assert Alert.model_validate(doc) == alert()


def test_concurrent_enqueue_of_same_key_makes_one_row(pg):
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda _: pg.enqueue(NewJob("same", alert(), "alertmanager")), range(16)))
    assert sum(r.created for r in results) == 1
    assert len({r.job_id for r in results}) == 1
    assert pg.queued_count() == 1


def test_init_schema_is_idempotent(pg):
    pg.enqueue(NewJob("k1", alert(), "alertmanager"))
    pg.init_schema()
    assert pg.queued_count() == 1


def test_unreachable_database_raises_store_unavailable():
    store = PostgresJobStore("postgresql://nobody@127.0.0.1:1/none", min_size=0)
    store._pool.timeout = 1
    store.open(timeout=1)
    with pytest.raises(StoreUnavailable):
        store.ping()
    store.close()
