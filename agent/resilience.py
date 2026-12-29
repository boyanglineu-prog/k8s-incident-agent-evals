"""Stage 4: what the agent does when its tools or its model fail.

- Retrier (one per investigation): retries TRANSIENT errors with exponential
  backoff and jitter, within a per-run retry budget and the run's deadline.
  PERMANENT and REQUIRES_HUMAN are never retried (docs/design.md §4: retrying a
  PERMANENT error is the most common agent failure mode). A server-requested
  wait (Retry-After) longer than the backoff cap is not waited out: the error
  goes back to the caller instead of stalling the run.
- CircuitBreaker (one per process, shared by all investigations): after
  `threshold` consecutive failed model calls it opens, and model calls fail
  fast for `cooldown_s`, so a down API costs each job one quick failure (the
  worker requeues it) instead of minutes of retries. Then one trial call is
  let through (half-open); its result closes or reopens the breaker.
- PacedLLM + DailyQuota: for rate-limited keys (free-tier Gemini). A minimum
  gap between calls, and a daily call cap per key kept on disk, so a long
  harness or judge run stops cleanly instead of burning the day's quota on 429s.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

from agent.errors import ErrorKind, ToolError
from agent.llm import Completion, LLMClient, LLMError, Message

T = TypeVar("T")


class CircuitOpen(LLMError):
    """The breaker is open: fail fast, don't retry inside the run."""

    def __init__(self, retry_after: float):
        super().__init__(ErrorKind.TRANSIENT, f"model API circuit open after repeated failures; "
                                              f"retry in {retry_after:.0f}s", retry_after=retry_after)


class Retrier:
    def __init__(self, *, tool_retries: int = 0, llm_retries: int = 0, budget: int = 0,
                 base_s: float = 0.5, max_s: float = 8.0, deadline: float | None = None,
                 sleep: Callable[[float], None] = time.sleep, rng: Callable[[], float] = random.random,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.tool_retries, self.llm_retries = tool_retries, llm_retries
        self.budget, self.base_s, self.max_s, self.deadline = budget, base_s, max_s, deadline
        self._sleep, self._rng, self._clock = sleep, rng, clock
        self.used = 0  # retries spent in this run (tools + model)
        self._lock = threading.Lock()

    def tool(self, fn: Callable[[], T]) -> tuple[T, int]:
        return self._run(fn, self.tool_retries)

    def model(self, fn: Callable[[], T]) -> tuple[T, int]:
        return self._run(fn, self.llm_retries)

    def _run(self, fn: Callable[[], T], retries: int) -> tuple[T, int]:
        """(value, tries). On final failure the error is raised with `.tries` set."""
        tries = 0
        while True:
            tries += 1
            try:
                return fn(), tries
            except ToolError as e:
                delay = self._delay(e, tries, retries)
                if delay is None:
                    e.tries = tries  # type: ignore[attr-defined]
                    raise
                self._sleep(delay)

    def _delay(self, e: ToolError, tries: int, retries: int) -> float | None:
        if e.kind is ErrorKind.REQUIRES_HUMAN or isinstance(e, CircuitOpen) or tries > retries:
            return None
        if e.retry_after is not None:
            if e.retry_after > self.max_s:
                return None
            delay = e.retry_after
        else:  # exponential backoff with jitter in [50%, 100%]
            delay = min(self.max_s, self.base_s * 2 ** (tries - 1)) * (0.5 + 0.5 * self._rng())
        if self.deadline is not None and self._clock() + delay >= self.deadline:
            return None
        with self._lock:
            if self.used >= self.budget:
                return None
            self.used += 1
        return delay


class CircuitBreaker:
    def __init__(self, threshold: int = 5, cooldown_s: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold, self.cooldown_s, self._clock = threshold, cooldown_s, clock
        self._failures = 0
        self._opened_at: float | None = None
        self._trial_running = False
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state()

    def _state(self) -> str:
        if self._opened_at is None:
            return "closed"
        return "open" if self._clock() - self._opened_at < self.cooldown_s else "half_open"

    def before(self) -> None:
        with self._lock:
            state = self._state()
            if state == "closed":
                return
            if state == "half_open" and not self._trial_running:
                self._trial_running = True  # this call is the trial
                return
            assert self._opened_at is not None
            raise CircuitOpen(max(1.0, self.cooldown_s - (self._clock() - self._opened_at)))

    def success(self) -> None:
        with self._lock:
            self._failures, self._opened_at, self._trial_running = 0, None, False

    def failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._trial_running or self._failures >= self.threshold:
                self._opened_at = self._clock()
            self._trial_running = False


class BreakerLLM:
    """An LLMClient guarded by a CircuitBreaker. Only TRANSIENT failures
    (throttling, outages, timeouts) count: a 400 is the request's fault."""

    def __init__(self, inner: LLMClient, breaker: CircuitBreaker) -> None:
        self.inner, self.breaker = inner, breaker
        self.model = inner.model

    def complete(self, messages: Sequence[Message], tools: Sequence[dict[str, Any]], *,
                 max_tokens: int) -> Completion:
        self.breaker.before()
        try:
            completion = self.inner.complete(messages, tools, max_tokens=max_tokens)
        except LLMError as e:
            if e.kind is ErrorKind.TRANSIENT:
                self.breaker.failure()
            else:
                self.breaker.success()  # the API answered; it is up
            raise
        self.breaker.success()
        return completion


class QuotaExhausted(RuntimeError):
    """The daily call budget for a key is spent. Not an LLMError: nothing
    should retry it, and a harness run should stop rather than continue."""


class DailyQuota:
    """A per-key call counter for today, kept on disk so separate runs share it.
    `label` names the key (e.g. "key1"), never the key itself."""

    def __init__(self, path: Path, label: str, limit: int) -> None:
        self.path, self.label, self.limit = path, label, limit
        self._lock = threading.Lock()

    def take(self) -> int:
        """Count one call; returns calls used today, raises when over the limit."""
        with self._lock:
            today = time.strftime("%Y-%m-%d")
            data = json.loads(self.path.read_text()) if self.path.exists() else {}
            used = data.get(today, {}).get(self.label, 0)
            if used >= self.limit:
                raise QuotaExhausted(f"daily budget for {self.label} spent ({used}/{self.limit} calls today)")
            data = {today: {**data.get(today, {}), self.label: used + 1}}  # keep only today
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data))
            return used + 1


class PacedLLM:
    """Spends a rate-limited key deliberately: at least `min_interval_s`
    between calls (all threads), and at most the DailyQuota per day."""

    def __init__(self, inner: LLMClient, *, min_interval_s: float = 4.0, quota: DailyQuota | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self.inner, self.min_interval_s, self.quota = inner, min_interval_s, quota
        self.model = inner.model
        self._sleep, self._clock = sleep, clock
        self._next = 0.0
        self._lock = threading.Lock()
        self.calls = 0

    def complete(self, messages: Sequence[Message], tools: Sequence[dict[str, Any]], *,
                 max_tokens: int) -> Completion:
        with self._lock:
            if self.quota is not None:
                self.quota.take()
            wait = self._next - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._next = self._clock() + self.min_interval_s
            self.calls += 1
        return self.inner.complete(messages, tools, max_tokens=max_tokens)
