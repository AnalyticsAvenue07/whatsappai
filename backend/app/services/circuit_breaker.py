"""
CircuitBreaker — CB-1, CB-2, CB-3

Resilience wrappers for all external dependencies.

States:
  CLOSED   — normal operation, requests pass through
  OPEN     — dependency is failing, requests fail fast
  HALF_OPEN — testing if dependency has recovered

Circuit Breakers implemented:
  CB-1: GroqCircuitBreaker — Groq LLM API
  CB-2: FAISSCircuitBreaker — FAISS vector search
  CB-3: BridgeCircuitBreaker — WhatsApp Bridge HTTP

Each breaker:
  - Counts consecutive failures
  - Opens after FAILURE_THRESHOLD failures
  - Waits RECOVERY_TIMEOUT_SECONDS before probing
  - Exposes state, failure count, and last error for /health endpoint
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from enum import Enum
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)


class BreakerState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


def _is_transient_failure(exc: Exception) -> bool:
    """
    Check if an exception is a transient provider failure that should trip the breaker (Bug 11).
    Deterministic 400 Bad Request, schema validation, permanent SMTP errors (auth, bad recipient),
    and config errors are NOT transient.
    Only 429, 5xx, timeouts, network disconnects, and connection resets trip the breaker.
    """
    err_str = str(exc).lower()
    err_type = type(exc).__name__.lower()
    
    # 1. 429 Rate Limit, timeouts, connection errors, and 5xx are ALWAYS transient
    if (
        "429" in err_str
        or "ratelimit" in err_type
        or "rate_limit" in err_str
        or "rate limit" in err_str
        or "timeout" in err_type
        or "timeout" in err_str
        or "connection" in err_type
        or "network" in err_type
        or "broken pipe" in err_str
        or any(code in err_str for code in ["500", "502", "503", "504"])
    ):
        return True

    # 2. Non-transient 400 bad request / validation / schema errors (using exact word boundary for 400)
    if (
        "bad request" in err_str
        or "badrequest" in err_type
        or "llmproviderbadrequest" in err_type
        or "llmoutputschemafailure" in err_type
        or "json_validate_failed" in err_str
        or "permanentsmtperror" in err_type
        or "smtprecipientrefused" in err_type
        or "smtpauthenticationerror" in err_type
        or "535" in err_str
        or "550" in err_str
        or "554" in err_str
        or "invalid_email" in err_str
        or bool(re.search(r"\b400\b", err_str))
    ):
        return False
    
    return True


class CircuitBreaker:
    """
    Generic circuit breaker with configurable thresholds and recovery timeout.
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 30.0,
        success_threshold: int = 2,    # successes in HALF_OPEN before CLOSED
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout_seconds
        self.success_threshold = success_threshold

        self._state = BreakerState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time: Optional[float] = None
        self._last_error: Optional[str] = None
        self._total_calls = 0
        self._total_failures = 0
        self._total_successes = 0

    @property
    def state(self) -> BreakerState:
        if self._state == BreakerState.OPEN:
            # Check if recovery timeout has elapsed
            if (self._last_failure_time and
                    time.time() - self._last_failure_time >= self.recovery_timeout):
                logger.info(
                    f"[CIRCUIT_BREAKER] | name={self.name} | "
                    f"transition=OPEN→HALF_OPEN"
                )
                self._state = BreakerState.HALF_OPEN
                self._success_count = 0
        return self._state

    def is_open(self) -> bool:
        return self.state == BreakerState.OPEN

    def record_success(self) -> None:
        self._total_successes += 1
        if self._state == BreakerState.HALF_OPEN:
            self._success_count += 1
            if self._success_count >= self.success_threshold:
                logger.info(
                    f"[CIRCUIT_BREAKER] | name={self.name} | "
                    f"transition=HALF_OPEN→CLOSED | reason=consecutive_successes"
                )
                self._state = BreakerState.CLOSED
                self._failure_count = 0
                self._success_count = 0
        elif self._state == BreakerState.CLOSED:
            # In CLOSED, reset failure count on success
            self._failure_count = max(0, self._failure_count - 1)

    def record_failure(self, error: Optional[str] = None) -> None:
        self._total_failures += 1
        self._failure_count += 1
        self._last_failure_time = time.time()
        self._last_error = error
        self._success_count = 0

        if self._failure_count >= self.failure_threshold:
            if self._state != BreakerState.OPEN:
                logger.error(
                    f"[CIRCUIT_BREAKER] | name={self.name} | "
                    f"transition={self._state}→OPEN | "
                    f"failures={self._failure_count} | error={error!r}"
                )
                self._state = BreakerState.OPEN

    def get_status(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state.value,
            "failure_count": self._failure_count,
            "total_calls": self._total_calls,
            "total_failures": self._total_failures,
            "total_successes": self._total_successes,
            "last_error": self._last_error,
            "recovery_timeout_seconds": self.recovery_timeout,
        }

    async def call_async(
        self,
        fn: Callable,
        *args,
        fallback_fn: Optional[Callable] = None,
        **kwargs
    ) -> Any:
        """
        Execute an async function through the circuit breaker.
        Deterministic 400 errors do NOT trip the breaker.
        """
        self._total_calls += 1

        if self.is_open():
            logger.warning(
                f"[CIRCUIT_BREAKER_OPEN] | name={self.name} | "
                f"action=fast_fail | fallback={'yes' if fallback_fn else 'no'}"
            )
            if fallback_fn:
                return await fallback_fn(*args, **kwargs)
            raise CircuitBreakerOpenError(f"Circuit breaker {self.name!r} is OPEN")

        try:
            result = await fn(*args, **kwargs)
            self.record_success()
            return result
        except CircuitBreakerOpenError:
            raise
        except Exception as e:
            err_type = type(e).__name__
            err_module = getattr(type(e), "__module__", "")
            full_err_cls = f"{err_module}.{err_type}" if err_module else err_type
            
            is_transient = _is_transient_failure(e)
            if is_transient:
                self.record_failure(f"{full_err_cls}: {e}")
                logger.error(
                    f"[CIRCUIT_BREAKER_FAILURE] | name={self.name} | "
                    f"state_after={self._state} | exception_type={full_err_cls} | transient=True | error={e}",
                    exc_info=True
                )
            else:
                logger.warning(
                    f"[CIRCUIT_BREAKER_NON_TRANSIENT_SKIP] | name={self.name} | "
                    f"state_remains={self._state} | exception_type={full_err_cls} | transient=False | error={e}"
                )
            
            if fallback_fn:
                logger.info(f"[CIRCUIT_BREAKER_FALLBACK] | name={self.name}")
                return await fallback_fn(*args, **kwargs)
            raise

    def call_sync(
        self,
        fn: Callable,
        *args,
        fallback_fn: Optional[Callable] = None,
        **kwargs
    ) -> Any:
        """Execute a sync function through the circuit breaker."""
        self._total_calls += 1

        if self.is_open():
            if fallback_fn:
                return fallback_fn(*args, **kwargs)
            raise CircuitBreakerOpenError(f"Circuit breaker {self.name!r} is OPEN")

        try:
            result = fn(*args, **kwargs)
            self.record_success()
            return result
        except CircuitBreakerOpenError:
            raise
        except Exception as e:
            err_type = type(e).__name__
            err_module = getattr(type(e), "__module__", "")
            full_err_cls = f"{err_module}.{err_type}" if err_module else err_type
            
            is_transient = _is_transient_failure(e)
            if is_transient:
                self.record_failure(f"{full_err_cls}: {e}")
                logger.error(
                    f"[CIRCUIT_BREAKER_FAILURE] | name={self.name} | "
                    f"state_after={self._state} | exception_type={full_err_cls} | transient=True | error={e}",
                    exc_info=True
                )
            else:
                logger.warning(
                    f"[CIRCUIT_BREAKER_NON_TRANSIENT_SKIP] | name={self.name} | "
                    f"state_remains={self._state} | exception_type={full_err_cls} | transient=False | error={e}"
                )
            
            if fallback_fn:
                return fallback_fn(*args, **kwargs)
            raise


class CircuitBreakerOpenError(Exception):
    """Raised when a circuit breaker is open and no fallback is available."""
    pass


# ─── Named circuit breaker instances ─────────────────────────────────────────

class _CircuitBreakerRegistry:
    """Module-level registry of all circuit breakers."""

    def __init__(self) -> None:
        # CB-1: Groq LLM — opens after 3 failures, recovers in 30s
        self.groq = CircuitBreaker(
            name="groq_llm",
            failure_threshold=3,
            recovery_timeout_seconds=30.0,
        )

        # CB-2: FAISS vector search — opens after 5 failures, recovers in 15s
        self.faiss = CircuitBreaker(
            name="faiss_search",
            failure_threshold=5,
            recovery_timeout_seconds=15.0,
        )

        # CB-3: WhatsApp Bridge HTTP — opens after 3 failures, recovers in 20s
        self.bridge = CircuitBreaker(
            name="whatsapp_bridge",
            failure_threshold=3,
            recovery_timeout_seconds=20.0,
        )

        # CB-4: SMTP Email Service — opens after 3 failures, recovers in 120s
        self.smtp = CircuitBreaker(
            name="smtp_gmail",
            failure_threshold=3,
            recovery_timeout_seconds=120.0,
            success_threshold=2,
        )

    def get_all_status(self) -> Dict[str, Any]:
        """Return health status for all circuit breakers."""
        return {
            "groq_llm": self.groq.get_status(),
            "faiss_search": self.faiss.get_status(),
            "whatsapp_bridge": self.bridge.get_status(),
            "smtp_gmail": self.smtp.get_status(),
        }


_registry: Optional[_CircuitBreakerRegistry] = None


def get_circuit_breakers() -> _CircuitBreakerRegistry:
    global _registry
    if _registry is None:
        _registry = _CircuitBreakerRegistry()
    return _registry
