"""Settings, read from INGEST_* environment variables."""

from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CsvList = Annotated[list[str], NoDecode]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INGEST_", extra="ignore")

    database_url: SecretStr | None = None
    # Shared bearer token; Alertmanager sends it via http_config.authorization.
    token: SecretStr | None = None
    # Must be set explicitly to run without a token (local dev only).
    auth_disabled: bool = False

    host: str = "0.0.0.0"
    port: int = 8080

    max_body_bytes: int = Field(1_048_576, gt=0)
    max_alerts_per_request: int = Field(200, gt=0)
    # Backpressure: above this many queued jobs, new alerts get 503 and
    # Alertmanager retries later.
    max_queued_jobs: int = Field(500, gt=0)

    # The agent's own namespace: it must never investigate itself.
    ignore_namespaces: CsvList = ["incident-agent"]
    # Watchdog is always firing by design; InfoInhibitor is a helper alert.
    ignore_alertnames: CsvList = ["Watchdog", "InfoInhibitor"]
    # Alerts whose severity label is not listed are filtered. Empty = no filter.
    allowed_severities: CsvList = ["warning", "critical"]

    @field_validator("ignore_namespaces", "ignore_alertnames", "allowed_severities", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [part.strip() for part in v.split(",") if part.strip()]
        return v

    @model_validator(mode="after")
    def _auth_configured(self) -> "Settings":
        if self.auth_disabled:
            return self
        if self.token is None:
            raise ValueError("set INGEST_TOKEN, or INGEST_AUTH_DISABLED=true for local dev")
        if len(self.token.get_secret_value()) < 16:
            raise ValueError("INGEST_TOKEN must be at least 16 characters")
        return self
