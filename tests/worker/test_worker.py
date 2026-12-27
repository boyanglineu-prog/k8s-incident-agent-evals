"""Worker semantics against the in-memory queue (same rules as Postgres)."""

import threading
from datetime import UTC, datetime, timedelta

import pytest

from ingest.alerts import Alert
from worker.investigator import agent_alert
from worker.queue import InMemoryJobQueue, Outcome
from worker.run import Worker

ALERT = {"labels": {"alertname": "KubePodCrashLooping", "namespace": "inference", "pod": "web-1"}}


def result(stop="report", summary="memory limit too low"):
    return {"stop": stop, "report": {"status": "root_cause_found", "summary": summary, "hypotheses": []}}


def worker(q, investigate, **kw):
    kw = {"worker_id": "w1", "max_attempts": 3, "retry_base_s": 30, "lease_s": 900, "poll_interval_s": 0.01} | kw
    return Worker(q, investigate, **kw)


def test_report_marks_job_done_and_stores_result():
    q = InMemoryJobQueue()
    job = q.add(ALERT)
    assert worker(q, lambda a: result()).process_one()
    assert q.rows[job].status == "done" and q.rows[job].lease_until is None
    assert q.results[(job, 1)]["stop"] == "report"
    assert not worker(q, lambda a: result()).process_one()  # nothing left


@pytest.mark.parametrize("stop", ["halted", "budget_exhausted", "spine_only"])
def test_partial_answers_are_done_not_retried(stop):
    q = InMemoryJobQueue()
    job = q.add(ALERT)
    worker(q, lambda a: result(stop)).process_one()
    assert q.rows[job].status == "done"


def test_model_failure_retries_with_backoff_then_dead_letters():
    q = InMemoryJobQueue()
    job = q.add(ALERT)
    w = worker(q, lambda a: result("llm_error", "model call failed (TRANSIENT): 503"))

    w.process_one()
    row = q.rows[job]
    assert row.status == "queued" and "503" in row.last_error
    assert row.run_after - q.now() == pytest.approx(timedelta(seconds=30), abs=timedelta(seconds=1))
    assert not w.process_one()  # not due yet

    q.offset += timedelta(seconds=31)
    w.process_one()
    assert q.rows[job].run_after - q.now() == pytest.approx(timedelta(seconds=60), abs=timedelta(seconds=1))

    q.offset += timedelta(seconds=61)
    w.process_one()
    assert q.rows[job].status == "dead" and q.rows[job].attempts == 3
    assert set(q.results) == {(job, 1), (job, 2), (job, 3)}  # every attempt kept


def test_exception_never_loses_the_job():
    q = InMemoryJobQueue()
    job = q.add(ALERT)

    def boom(alert):
        raise ConnectionError("cluster unreachable")

    worker(q, boom, max_attempts=1).process_one()
    assert q.rows[job].status == "dead" and "ConnectionError" in q.rows[job].last_error
    assert q.results == {}


def test_crashed_worker_lease_expires_and_another_worker_takes_over():
    q = InMemoryJobQueue()
    job = q.add(ALERT)
    stale = q.claim("w1", lease_s=900)  # w1 claims, then "dies"

    q.offset += timedelta(seconds=901)
    assert worker(q, lambda a: result(), worker_id="w2").process_one()
    assert q.rows[job].status == "done" and (job, 2) in q.results

    # w1 wakes up late: its result is dropped, w2's stands
    assert not q.finish(stale, Outcome("done", result("report", "late")))
    assert (job, 1) not in q.results


def test_job_that_kills_every_worker_ends_dead_without_running():
    q = InMemoryJobQueue()
    job = q.add(ALERT)
    for _ in range(3):
        q.claim("crashing", lease_s=900)
        q.offset += timedelta(seconds=901)
    calls = []
    worker(q, lambda a: calls.append(a) or result()).process_one()
    assert calls == [] and q.rows[job].status == "dead" and "lease expired" in q.rows[job].last_error


def test_threads_never_take_the_same_job():
    q = InMemoryJobQueue()
    jobs = [q.add({"labels": {"alertname": f"A{i}"}}) for i in range(40)]
    seen, lock = [], threading.Lock()

    def investigate(alert):
        with lock:
            seen.append(alert["labels"]["alertname"])
        return result()

    workers = [worker(q, investigate, worker_id=f"w{i}") for i in range(4)]
    threads = [threading.Thread(target=w.run) for w in workers]
    for t in threads:
        t.start()
    deadline = datetime.now(UTC) + timedelta(seconds=5)
    while any(q.rows[j].status != "done" for j in jobs) and datetime.now(UTC) < deadline:
        threading.Event().wait(0.01)
    for w in workers:
        w.stop()
    for t in threads:
        t.join(timeout=2)
    assert sorted(seen) == sorted(f"A{i}" for i in range(40))  # each exactly once
    assert not any(t.is_alive() for t in threads)


def test_stored_alert_becomes_alertmanager_shape():
    stored = Alert(fingerprint="abc", alertname="KubePodNotReady", status="firing",
                   labels={"alertname": "KubePodNotReady", "namespace": "inference", "pod": "p"},
                   annotations={"summary": "s"}, starts_at=datetime(2026, 12, 26, 10, tzinfo=UTC),
                   generator_url="http://prom").model_dump(mode="json")
    a = agent_alert(stored)
    assert a["labels"]["pod"] == "p" and a["startsAt"] == "2026-12-26T10:00:00Z"
    assert a["status"] == "firing" and a["generatorURL"] == "http://prom"
