"""Alert models: the Alertmanager webhook payload, and the normalized Alert
that becomes a job."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Status = Literal["firing", "resolved"]


class AlertmanagerAlert(BaseModel):
    # Inbound: ignore fields Alertmanager may add; we only read these.
    model_config = ConfigDict(extra="ignore")

    status: Status
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: datetime
    generatorURL: str = ""
    fingerprint: str = Field(min_length=1, max_length=64)


class AlertmanagerWebhook(BaseModel):
    """Alertmanager webhook payload, version 4."""

    model_config = ConfigDict(extra="ignore")

    version: Literal["4"]
    groupKey: str = ""
    truncatedAlerts: int = 0
    status: Status
    receiver: str = ""
    alerts: list[AlertmanagerAlert]


class ManualAlert(BaseModel):
    """Body of POST /investigate: an alert given by hand (replay, demo)."""

    model_config = ConfigDict(extra="forbid")

    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: datetime | None = None

    @field_validator("labels")
    @classmethod
    def _has_alertname(cls, v: dict[str, str]) -> dict[str, str]:
        if not v.get("alertname"):
            raise ValueError("labels.alertname is required")
        return v


class Alert(BaseModel):
    """One alert, normalized. This is what a worker receives."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fingerprint: str
    alertname: str
    status: Status
    labels: dict[str, str]
    annotations: dict[str, str]
    starts_at: datetime
    generator_url: str = ""

    @property
    def namespace(self) -> str:
        return self.labels.get("namespace", "")

    @property
    def severity(self) -> str:
        return self.labels.get("severity", "")

    @property
    def dedupe_key(self) -> str:
        """Same alert, same firing episode. Alertmanager resends keep both
        values; a new episode after a resolve gets a new startsAt."""
        return f"{self.fingerprint}:{self.starts_at.isoformat()}"

    @classmethod
    def from_alertmanager(cls, a: AlertmanagerAlert) -> "Alert":
        return cls(
            fingerprint=a.fingerprint,
            alertname=a.labels.get("alertname", ""),
            status=a.status,
            labels=a.labels,
            annotations=a.annotations,
            starts_at=_utc(a.startsAt),
            generator_url=a.generatorURL,
        )

    @classmethod
    def from_manual(cls, m: ManualAlert, now: datetime | None = None) -> "Alert":
        return cls(
            fingerprint=label_fingerprint(m.labels),
            alertname=m.labels["alertname"],
            status="firing",
            labels=m.labels,
            annotations=m.annotations,
            starts_at=_utc(m.startsAt or now or datetime.now(UTC)),
        )


def label_fingerprint(labels: dict[str, str]) -> str:
    """Stable 16-hex-char id for a label set (same length as Alertmanager's)."""
    blob = json.dumps(sorted(labels.items()), separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
