"""Worker settings, read from WORKER_* environment variables.

The agent itself is configured separately by AGENT_* (agent/config.py).
"""

import os
import socket

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WORKER_", extra="ignore")

    database_url: SecretStr | None = None
    worker_id: str = Field(default_factory=_default_worker_id)

    # Jobs run at once in this process (threads). Scale further with replicas.
    concurrency: int = Field(1, ge=1, le=8)
    # How long an idle worker waits before looking for a job again.
    poll_interval_s: float = Field(2.0, gt=0)

    # A job is tried this many times, then moved to the dead-letter queue.
    max_attempts: int = Field(3, ge=1, le=10)
    # Retry delay: retry_base_s * 2^(attempt-1), at most an hour.
    retry_base_s: float = Field(30.0, ge=0)
    # How long a claimed job stays reserved. Must be longer than any
    # investigation: a job whose lease expires is claimed again by another
    # worker. (Stage 4's wall-time cap must stay below this.)
    lease_s: int = Field(900, ge=30)

    # Run only the fixed spine, no model. For running the pipeline before a
    # model is chosen; must be set explicitly, never a silent fallback.
    spine_only: bool = False

    # Prometheus metrics on this port; 0 turns them off.
    metrics_port: int = Field(9100, ge=0, le=65535)
