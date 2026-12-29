"""Typed tool errors (docs/design.md §4, "Error contract").

Every failure a tool can have is one of three kinds, and the kind alone decides
what happens next:

    TRANSIENT       timeout, throttling, connection reset, 5xx.
                    The same call may succeed later: retry with backoff,
                    within the run's budget (the retry loop is Stage 4).
    PERMANENT       no such object, metric doesn't exist, bad query.
                    The same call will fail again: never retry. Shown to the
                    model so it can reason around it ("the pod is gone" is
                    itself evidence).
    REQUIRES_HUMAN  credentials rejected, permission denied, ambiguous target.
                    Nothing the agent can do fixes it: halt the run and surface.

The classifiers below map raw failures (Kubernetes API status codes,
Prometheus API error types, network exceptions) to a kind, so tools never
decide ad hoc.
"""

from __future__ import annotations

from enum import StrEnum


class ErrorKind(StrEnum):
    TRANSIENT = "TRANSIENT"
    PERMANENT = "PERMANENT"
    REQUIRES_HUMAN = "REQUIRES_HUMAN"


class ToolError(Exception):
    """A classified tool failure. Tools raise this; the registry records it."""

    def __init__(self, kind: ErrorKind, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        # Seconds the server asked us to wait (HTTP Retry-After), TRANSIENT only.
        self.retry_after = retry_after

    def __repr__(self) -> str:
        return f"ToolError({self.kind}, {self.message!r})"


def transient(message: str, *, retry_after: float | None = None) -> ToolError:
    return ToolError(ErrorKind.TRANSIENT, message, retry_after=retry_after)


def permanent(message: str) -> ToolError:
    return ToolError(ErrorKind.PERMANENT, message)


def requires_human(message: str) -> ToolError:
    return ToolError(ErrorKind.REQUIRES_HUMAN, message)


# HTTP statuses that mean "try again later". Everything else in 4xx is a
# problem with the request itself, and repeating it changes nothing.
_TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}
# Credentials rejected (401) or permission denied (403). The schemas only
# allow objects the agent's RBAC can read, so a 403 means the deployment is
# wrong (RBAC changed, token for another identity), not that the model asked
# for something it shouldn't: a human has to fix it.
_HUMAN_STATUS = {401, 403}


def from_http_status(status: int, message: str, *, retry_after: float | None = None) -> ToolError:
    """Classify a failed HTTP response, e.g. from the Kubernetes API."""
    text = f"HTTP {status}: {message}"
    if status in _HUMAN_STATUS:
        return requires_human(text)
    if status in _TRANSIENT_STATUS:
        return transient(text, retry_after=retry_after)
    # 400, 404, 405, 409, 410, 413, 422 and any other status
    return permanent(text)


# Prometheus HTTP API "errorType" values
# (https://prometheus.io/docs/prometheus/latest/querying/api/#format-overview).
_PROM_TRANSIENT = {"timeout", "canceled", "unavailable", "internal"}
_PROM_PERMANENT = {"bad_data", "execution", "not_found", "not_acceptable"}


def from_prometheus(error_type: str, message: str, *, status: int | None = None) -> ToolError:
    """Classify a Prometheus API error by its errorType, falling back to HTTP status."""
    text = f"prometheus {error_type}: {message}"
    if error_type in _PROM_TRANSIENT:
        return transient(text)
    if error_type in _PROM_PERMANENT:
        return permanent(text)
    if status is not None:
        return from_http_status(status, text)
    return permanent(text)


def from_network(exc: BaseException) -> ToolError:
    """Connection refused/reset, DNS failure, read timeout: the request never got an answer."""
    return transient(f"network error: {type(exc).__name__}: {exc}")
