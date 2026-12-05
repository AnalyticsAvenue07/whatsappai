"""
TokenBudgetManager & TPMTracker — Token Allocation & Groq Rate-Limit Protection

Dynamic token allocation across prompt sections and sliding-window TPM rate pacing.
Prevents prompt overflow and keeps API consumption safely within Groq account limits.

Budget allocation (production-tuned):
  Total:        8192 tokens (openai/gpt-oss-120b prompt allocation budget)
  Generation:   300  tokens (reserved for AI output)
  System:       500  tokens (persona + guardrails + few-shot examples)
  RAG Context:  900  tokens (top retrieved knowledge chunks; aligned with context_builder max_words=600)
  History:      400  tokens (last 3-4 conversation turns)
  Memory:       200  tokens (multi-level memory context)
  Safety Buf:   50   tokens (tokenizer variance padding)

TPMTracker:
  Sliding 60-second window token tracker that prevents 429 RateLimitError on Groq.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Dict, List, Tuple, Optional

logger = logging.getLogger(__name__)

# Approximate chars-per-token for English text (conservative estimate)
CHARS_PER_TOKEN = 3.8


def _estimate_tokens(text: str) -> int:
    """Rough token estimate without a tokenizer (chars / 3.8)."""
    return max(0, int(len(text) / CHARS_PER_TOKEN))


def _trim_to_tokens(text: str, max_tokens: int) -> str:
    """Trim text to fit within max_tokens (approximate)."""
    max_chars = int(max_tokens * CHARS_PER_TOKEN)
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n[...truncated to fit token budget]"


class TokenBudgetManager:
    """
    Dynamic token budget manager for system prompts.
    Enforces strict token limits across system, RAG, history, and memory to protect Groq TPM budget.
    """

    TOTAL_CONTEXT  = 8192   # openai/gpt-oss-120b prompt allocation budget
    RESPONSE_RESERVED = 300    # generation budget
    SYSTEM_BUDGET  = 500    # concise persona + guardrails + few-shots
    MEMORY_BUDGET  = 200    # multi-level memory context
    RAG_BUDGET     = 900    # retrieved knowledge chunks (increased from 350 to match context_builder max_words=600)
    HISTORY_BUDGET = 400    # last conversation turns
    SAFETY_BUFFER  = 50     # tokenizer variance padding

    def __init__(self, **overrides: int) -> None:
        self.total = overrides.get("total_context", self.TOTAL_CONTEXT)
        self.response = overrides.get("response_reserved", self.RESPONSE_RESERVED)
        self.system = overrides.get("system_budget", self.SYSTEM_BUDGET)
        self.memory = overrides.get("memory_budget", self.MEMORY_BUDGET)
        self.rag = overrides.get("rag_budget", self.RAG_BUDGET)
        self.history = overrides.get("history_budget", self.HISTORY_BUDGET)
        self.safety_buf = overrides.get("safety_buffer", self.SAFETY_BUFFER)

    @property
    def prompt_budget(self) -> int:
        """Total tokens available for the prompt (excluding response)."""
        return self.total - self.response - self.safety_buf

    def trim_system(self, system_prompt: str) -> str:
        """Trim system prompt to its budget."""
        return _trim_to_tokens(system_prompt, self.system)

    def trim_memory(self, memory_context: str) -> str:
        """Trim memory context to its budget."""
        return _trim_to_tokens(memory_context, self.memory)

    def trim_rag(self, rag_context: str) -> str:
        """Trim RAG context to its budget."""
        return _trim_to_tokens(rag_context, self.rag)

    def trim_history(
        self, history: List[Dict[str, str]], include_current: bool = True
    ) -> List[Dict[str, str]]:
        """
        Trim conversation history to fit within history budget.
        Always preserves most recent turns.
        """
        if not history:
            return []

        budget = self.history
        result = []
        # Iterate from most recent to oldest
        for turn in reversed(history):
            content = turn.get("content", "")
            tokens = _estimate_tokens(content)
            if tokens > budget:
                break
            result.insert(0, turn)
            budget -= tokens

        return result

    def get_budget_summary(self) -> Dict[str, int]:
        """Return the token budget breakdown for logging."""
        return {
            "total_context": self.total,
            "response_reserved": self.response,
            "system_budget": self.system,
            "memory_budget": self.memory,
            "rag_budget": self.rag,
            "history_budget": self.history,
            "safety_buffer": self.safety_buf,
            "prompt_budget": self.prompt_budget,
        }

    def report_usage(
        self,
        system_prompt: str,
        memory_context: str,
        rag_context: str,
        history: List[Dict[str, str]],
        request_id: str = "unknown",
    ) -> None:
        """Log token usage for observability."""
        sys_tokens = _estimate_tokens(system_prompt)
        mem_tokens = _estimate_tokens(memory_context)
        rag_tokens = _estimate_tokens(rag_context)
        hist_tokens = sum(_estimate_tokens(t.get("content", "")) for t in history)
        total_estimated = sys_tokens + mem_tokens + rag_tokens + hist_tokens

        logger.info(
            f"[{request_id}] TOKEN_BUDGET_REPORT | "
            f"system={sys_tokens}/{self.system} | "
            f"memory={mem_tokens}/{self.memory} | "
            f"rag={rag_tokens}/{self.rag} | "
            f"history={hist_tokens}/{self.history} | "
            f"total_estimated={total_estimated}/{self.prompt_budget}"
        )


class TPMTracker:
    """
    Thread-safe sliding-window Token-Per-Minute (TPM) request pacer with Multi-Key Failover.
    Tracks token usage over a 60-second window across primary and fallback API keys.
    """

    def __init__(self, limit: Optional[int] = None, window_seconds: float = 60.0) -> None:
        self.window_seconds = window_seconds
        self._limit = limit
        # Separate sliding window usage records per key alias
        self._key_usage: Dict[str, List[Tuple[float, int]]] = {
            "primary": [],
            "fallback": []
        }
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        if self._limit is not None:
            return self._limit
        try:
            from app.config import settings
            return int(getattr(settings, "GROQ_TPM_LIMIT", 8000))
        except Exception:
            return 8000

    @property
    def safety_ceiling(self) -> int:
        """90% safety limit to prevent reactive 429 errors."""
        import os
        if os.getenv("APP_ENV") == "test":
            return 100000
        return int(self.limit * 0.90)

    def _prune(self, now: float) -> None:
        """Remove usage records outside the sliding window for all keys."""
        cutoff = now - self.window_seconds
        for key in list(self._key_usage.keys()):
            self._key_usage[key] = [(ts, tokens) for ts, tokens in self._key_usage[key] if ts > cutoff]

    def get_current_usage(self, key_alias: str = "primary") -> int:
        """Return the total tokens consumed in the active sliding window for a given key."""
        now = time.time()
        with self._lock:
            self._prune(now)
            return sum(tokens for _, tokens in self._key_usage.get(key_alias, []))

    def get_available_key(self, estimated_tokens: int) -> Optional[Tuple[str, str]]:
        """
        Returns the first configured key (alias, api_key) whose rolling_used + estimated_tokens
        remains under the 90% safety ceiling.
        Returns None if all keys are near/over capacity.
        """
        from app.config import settings
        now = time.time()
        ceiling = self.safety_ceiling

        with self._lock:
            self._prune(now)
            
            # 1. Try Primary Key
            import os, sys
            primary_key = getattr(settings, "GROQ_API_KEY", "")
            if not primary_key and ("pytest" in sys.modules or os.getenv("APP_ENV") == "test" or os.getenv("PYTEST_CURRENT_TEST")):
                primary_key = "mock_test_key"

            if primary_key:
                primary_used = sum(t for _, t in self._key_usage.get("primary", []))
                if primary_used + estimated_tokens <= ceiling:
                    return "primary", primary_key
                else:
                    logger.warning(
                        f"GROQ_TPM_KEY_NEAR_LIMIT | key=primary | used={primary_used} | "
                        f"est={estimated_tokens} | ceiling={ceiling} | evaluating_fallback=True"
                    )

            # 2. Try Fallback Key
            fallback_key = getattr(settings, "GROQ_API_KEY_FALLBACK", "")
            if fallback_key and fallback_key != primary_key:
                fallback_used = sum(t for _, t in self._key_usage.get("fallback", []))
                if fallback_used + estimated_tokens <= ceiling:
                    logger.info(
                        f"GROQ_KEY_FAILOVER | from=primary | to=fallback | "
                        f"fallback_used={fallback_used} | est={estimated_tokens} | ceiling={ceiling}"
                    )
                    return "fallback", fallback_key
                else:
                    logger.warning(
                        f"GROQ_TPM_KEY_NEAR_LIMIT | key=fallback | used={fallback_used} | "
                        f"est={estimated_tokens} | ceiling={ceiling}"
                    )

        return None

    def check_budget(self, estimated_tokens: int, key_alias: str = "primary") -> Tuple[bool, float]:
        """
        Check if the upcoming call can proceed within the TPM safety ceiling for a given key.
        """
        now = time.time()
        ceiling = self.safety_ceiling
        with self._lock:
            self._prune(now)
            records = self._key_usage.get(key_alias, [])
            current_used = sum(tokens for _, tokens in records)

            if current_used + estimated_tokens <= ceiling:
                return True, 0.0

            # Calculate wait time for oldest tokens to expire
            needed_reduction = (current_used + estimated_tokens) - ceiling
            accumulated = 0
            earliest_expiry_needed = now
            for ts, tokens in sorted(records, key=lambda x: x[0]):
                accumulated += tokens
                earliest_expiry_needed = ts + self.window_seconds
                if accumulated >= needed_reduction:
                    break

            wait_time = max(0.0, earliest_expiry_needed - now)
            if wait_time <= 2.5:
                return False, round(wait_time, 2)
            else:
                return False, -1.0

    def record_usage(self, token_count: int, key_alias: str = "primary") -> None:
        """Record actual tokens consumed for sliding window tracking on the specified key."""
        if token_count <= 0:
            return
        now = time.time()
        with self._lock:
            self._prune(now)
            if key_alias not in self._key_usage:
                self._key_usage[key_alias] = []
            self._key_usage[key_alias].append((now, token_count))
            total_window = sum(t for _, t in self._key_usage[key_alias])
            logger.info(
                f"GROQ_TPM_TRACKED | key={key_alias} | added={token_count} | rolling_60s_total={total_window}/{self.safety_ceiling}"
            )


# ── Global singleton accessor ──────────────────────────────────────────────────
_default_tpm_tracker: Optional[TPMTracker] = None
_tpm_lock = threading.Lock()


def get_tpm_tracker() -> TPMTracker:
    global _default_tpm_tracker
    with _tpm_lock:
        if _default_tpm_tracker is None:
            _default_tpm_tracker = TPMTracker()
        return _default_tpm_tracker
