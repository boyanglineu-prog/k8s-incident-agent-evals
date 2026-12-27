-- Job queue and dedupe store in one table, plus the results workers write.
-- Ingest inserts 'queued' rows; workers claim them with
-- SELECT ... FOR UPDATE SKIP LOCKED (worker/queue.py).
-- Idempotent: safe to apply on every startup.

CREATE TABLE IF NOT EXISTS investigation_jobs (
    id          BIGSERIAL PRIMARY KEY,
    -- fingerprint + startsAt: one job per alert firing episode.
    dedupe_key  TEXT        NOT NULL UNIQUE,
    fingerprint TEXT        NOT NULL,
    alertname   TEXT        NOT NULL,
    source      TEXT        NOT NULL CHECK (source IN ('alertmanager', 'manual')),
    -- queued → running → done; a failed attempt goes back to queued (with a
    -- later run_after) until max attempts, then dead (the dead-letter queue).
    status      TEXT        NOT NULL DEFAULT 'queued'
                            CHECK (status IN ('queued', 'running', 'done', 'failed', 'dead')),
    alert       JSONB       NOT NULL,
    attempts    INTEGER     NOT NULL DEFAULT 0,
    -- Not claimable before this (retry backoff).
    run_after   TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- While running: who holds it and until when. A worker that dies leaves
    -- an expired lease, and the job is claimed again.
    worker_id   TEXT,
    lease_until TIMESTAMPTZ,
    last_error  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Workers take the oldest queued job; ingest counts queued jobs.
CREATE INDEX IF NOT EXISTS investigation_jobs_queued
    ON investigation_jobs (created_at) WHERE status = 'queued';
-- Workers look for expired leases.
CREATE INDEX IF NOT EXISTS investigation_jobs_running
    ON investigation_jobs (lease_until) WHERE status = 'running';

-- One row per finished attempt: the report and the whole trajectory
-- (InvestigationResult.to_dict()). (job_id, attempt) makes the write
-- idempotent.
CREATE TABLE IF NOT EXISTS investigation_results (
    job_id     BIGINT      NOT NULL REFERENCES investigation_jobs (id) ON DELETE CASCADE,
    attempt    INTEGER     NOT NULL,
    stop       TEXT        NOT NULL,
    report     JSONB       NOT NULL,
    result     JSONB       NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, attempt)
);
