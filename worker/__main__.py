"""Run the worker: python -m worker

Needs WORKER_DATABASE_URL, plus the agent's AGENT_* settings (a model, or
WORKER_SPINE_ONLY=true). SIGTERM/SIGINT: stop claiming, finish the jobs in
hand, exit. A job cut off by a hard kill is claimed again when its lease
expires.
"""

import logging
import signal
import sys
import threading

from prometheus_client import start_http_server
from pydantic import ValidationError

from agent.config import AgentSettings
from ingest.store import PostgresJobStore
from worker.config import WorkerSettings
from worker.investigator import build_investigator
from worker.queue import PostgresJobQueue
from worker.run import Worker

log = logging.getLogger("worker")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per Prometheus query otherwise
    try:
        settings, agent_settings = WorkerSettings(), AgentSettings()
    except ValidationError as e:
        print(f"invalid configuration:\n{e}", file=sys.stderr)
        return 1
    if settings.database_url is None:
        print("WORKER_DATABASE_URL is required", file=sys.stderr)
        return 1
    try:
        investigate = build_investigator(agent_settings, spine_only=settings.spine_only)
    except ValueError as e:
        print(f"cannot build the agent: {e}\n(set AGENT_LLM_* or WORKER_SPINE_ONLY=true)", file=sys.stderr)
        return 1

    dsn = settings.database_url.get_secret_value()
    # Same idempotent, lock-guarded schema step ingest runs: either can start first.
    store = PostgresJobStore(dsn)
    store.open(timeout=60)
    store.init_schema()
    store.close()
    queue = PostgresJobQueue(dsn, max_size=settings.concurrency + 1)
    queue.open()
    if settings.metrics_port:
        start_http_server(settings.metrics_port)

    workers = [
        Worker(queue, investigate, worker_id=f"{settings.worker_id}-{i}", max_attempts=settings.max_attempts,
               retry_base_s=settings.retry_base_s, lease_s=settings.lease_s,
               poll_interval_s=settings.poll_interval_s)
        for i in range(settings.concurrency)
    ]

    def stop(signum, _frame):
        log.info("signal %s: finishing jobs in hand, then exiting", signum)
        for w in workers:
            w.stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    mode = "spine only" if settings.spine_only else f"model {agent_settings.llm_model}"
    log.info("worker %s: %d thread(s), %s", settings.worker_id, len(workers), mode)
    threads = [threading.Thread(target=w.run, name=f"worker-{i}") for i, w in enumerate(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    queue.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
