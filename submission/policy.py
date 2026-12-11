"""Reliability decisions used by the gateway's frozen policy hooks."""

from __future__ import annotations

import random
import threading
import time


CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",
    "max_attempts": 2,
    "request_timeout_s": 0.65,
    "max_inflight": 12,
    "tenant_rate_per_s": 9.0,
    "tenant_burst": 15,
    "breaker_failure_threshold": 3,
    "breaker_reset_s": 2.0,
}


def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Use full jitter, with any provider-supplied delay as a lower bound."""
    exponent = min(max(attempt - 1, 0), 2)
    jitter = rng.uniform(0.0, 0.05 * 2 ** exponent)
    return max(jitter, retry_after_s or 0.0)


def is_retryable(status: int) -> bool:
    """Retry transient upstream errors within the per-model attempt limit."""
    # The provider's 429 delay is at least one second, beyond the TTFT target.
    return status in (502, 503, 504)


class CircuitBreaker:
    """Track consecutive upstream failures and allow one recovery probe."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self._failures = 0
        self._retry_at = 0.0
        self._generation = 0
        self._admission = threading.local()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            self._admission.generation = None
            if self.state == "open" and now() >= self._retry_at:
                self.state = "half-open"
            elif self.state != "closed":
                return False
            self._admission.generation = self._generation
            return True

    def record(self, success: bool) -> None:
        with self._lock:
            # An attempt admitted before the breaker opened may finish late.
            if getattr(self._admission, "generation", None) != self._generation:
                return
            if success:
                self._failures = 0
                self.state = "closed"
                return

            self._failures += 1
            if self.state == "half-open" or self._failures >= self.failure_threshold:
                self.state = "open"
                self._retry_at = now() + self.reset_s
                self._generation += 1


class TokenBucket:
    """Per-tenant bucket with monotonic refill and atomic token debit."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self._tokens = float(burst)
        self._last_refill = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            current = now()
            self._tokens = min(self.burst, self._tokens + (current - self._last_refill) * self.rate_per_s)
            self._last_refill = current
            if self._tokens < 1.0:
                return False
            self._tokens -= 1.0
            return True


def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Reject excess work before it enters the provider's decode queue."""
    return inflight >= CONFIG["max_inflight"]


def now() -> float:
    return time.monotonic()
