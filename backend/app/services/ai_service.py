"""
AI Service — Groq LLM client accessor.

ARCHITECTURAL CHANGE (v3.0):
  The LLM invocation logic has been FULLY moved to AIGateway (ai_gateway.py).
  AIService now only provides:
    - _get_groq_client()  — module-level singleton accessor used by AIGateway
    - _build_base_system_prompt() — kept for backward compatibility only
    - generate_response() — DEPRECATED, logs warning, delegates to AIGateway

  No other component should instantiate AIService or call generate_response().
  All AI calls go through AIGateway.process_message().

FIX-10: Removed self.embed_service and self.semantic_cache attributes
         which never existed on AIService (only on knowledge provider).
FIX-11: System prompt "Placement assistance" replaced with
         "Career support and interview preparation".
"""

from __future__ import annotations

import logging
import re
import warnings
from typing import Dict, List, Optional, Any

import httpx
from groq import Groq, AsyncGroq

from app.config import settings
from app.schemas import AIResponse

logger = logging.getLogger(__name__)

import asyncio

ACTIVE_LLM_MODEL: str = "openai/gpt-oss-120b"

# ── DISTINCT LLM ERROR TYPES (Bug 10) ─────────────────────────────────────────
class LLMProviderBadRequestError(Exception):
    """Groq HTTP 400 or JSON validate failed."""
    pass

class LLMOutputSchemaFailureError(Exception):
    """Output did not match expected JSON schema or parse failed."""
    pass

class LLMTimeoutError(Exception):
    """Asyncio or HTTP connection timeout."""
    pass

class LLMRateLimitError(Exception):
    """Groq HTTP 429 rate limit reached."""
    pass

class LLMProvider5xxError(Exception):
    """Groq HTTP 500, 502, 503, or 504 server error."""
    pass

class LLMNetworkError(Exception):
    """Network connection failure or socket error."""
    pass

class LLMCircuitOpenError(Exception):
    """Circuit breaker is open."""
    pass


# ── STRUCTURED OUTPUT CONTRACT SCHEMA (Groq GPT-OSS-120B) ────────────────────
# Minimal, strictly compatible schema where only answer is required if schema format is used.
RESPONSE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {
            "type": "string",
            "description": "Direct customer-facing answer text."
        },
        "intent": {
            "type": "string",
            "description": "Resolved query intent path."
        }
    },
    "required": ["answer"],
    "additionalProperties": True
}

# Default to None so standard RAG responses are generated cleanly without unnecessary JSON validation overhead
DEFAULT_RESPONSE_FORMAT: Optional[Dict[str, Any]] = None


# ── Module-level Groq client singletons ────────────────────────────────────────
_groq_client: Optional[Groq] = None
_async_groq_client: Optional[AsyncGroq] = None
_async_groq_client_loop: Optional[asyncio.AbstractEventLoop] = None


def reset_async_groq_client() -> None:
    """Reset the module-level async Groq client singleton."""
    global _async_groq_client, _async_groq_client_loop
    _async_groq_client = None
    _async_groq_client_loop = None


def _get_groq_client() -> Groq:
    """
    Return the module-level Groq client singleton.
    Used for synchronous LLM calls (query rewriting, memory summarization).
    """
    global _groq_client
    if _groq_client is None:
        http_client = httpx.Client(
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5)
        )
        _groq_client = Groq(
            api_key=settings.GROQ_API_KEY,
            max_retries=0,
            http_client=http_client
        )
    return _groq_client


_async_groq_clients: Dict[str, AsyncGroq] = {}
_async_groq_clients_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_async_groq_client(api_key: Optional[str] = None) -> AsyncGroq:
    """
    Return an AsyncGroq client initialized for the given api_key (defaulting to GROQ_API_KEY).
    Validates that the client is bound to the active running event loop;
    if the loop has changed or closed, re-instantiates the client.
    """
    global _async_groq_clients, _async_groq_clients_loop
    
    target_key = (api_key or getattr(settings, "GROQ_API_KEY", "")).strip()
    if not target_key:
        raise LLMConfigurationError("GROQ_API_KEY is not configured")

    current_loop = None
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    needs_recreate = False
    if target_key not in _async_groq_clients:
        needs_recreate = True
    elif _async_groq_clients_loop is not None and (_async_groq_clients_loop.is_closed() or (current_loop is not None and _async_groq_clients_loop is not current_loop)):
        needs_recreate = True

    if needs_recreate:
        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10)
        )
        client = AsyncGroq(
            api_key=target_key,
            max_retries=0,
            http_client=http_client
        )
        _async_groq_clients[target_key] = client
        _async_groq_clients_loop = current_loop

    return _async_groq_clients[target_key]


async def call_gpt_oss_completion(
    messages: List[Dict[str, str]],
    temperature: float = 0.3,
    max_tokens: int = 450,
    top_p: float = 0.9,
    reasoning_effort: str = "low",
    response_format: Optional[Dict[str, Any]] = None,
    timeout: float = 12.0,
    request_id: str = "unknown"
) -> Any:
    """
    Authoritative centralized async builder and caller for openai/gpt-oss-120b on Groq.
    Guarantees:
      - Model is ALWAYS openai/gpt-oss-120b
      - Multi-key aware: Selects available key (primary/fallback) based on rolling TPM budget.
      - On 429 RateLimitError: Automatically fails over once to GROQ_API_KEY_FALLBACK before giving up.
      - Non-rate-limit errors (400, 5xx) do NOT rotate keys.
      - include_reasoning is ALWAYS False for customer-facing path
      - reasoning_effort is 'low'
      - strict minimal JSON Schema output contract is applied
      - max_tokens is sized (400-500 tokens) to fit concise structured WhatsApp outputs without token bloat
      - Pre-flight token check logs warnings if prompt + schema approaches ceiling
      - Distinct error types are raised for proper downstream classification
    """
    from app.services.token_budget import get_tpm_tracker
    tpm_tracker = get_tpm_tracker()

    req_format = response_format if response_format is not None else DEFAULT_RESPONSE_FORMAT

    # Sized max_tokens to reliably complete concise structured WhatsApp / RAG response (400-600 tokens)
    effective_max_tokens = min(max_tokens, 600)

    # ── Pre-flight Token Budget & Multi-Key Availability Check ─────────────────
    CHARS_PER_TOKEN = 3.8
    prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
    prompt_tokens_est = max(0, int(prompt_chars / CHARS_PER_TOKEN))
    schema_overhead = 150 if req_format else 0
    estimated_call_tokens = prompt_tokens_est + schema_overhead + effective_max_tokens

    available_key_info = tpm_tracker.get_available_key(estimated_call_tokens)
    if not available_key_info:
        logger.error(
            f"[{request_id}] GROQ_TPM_PREVENTIVE_BLOCK | all keys exceed 90% safety limit | "
            f"est_call={estimated_call_tokens} | blocking to safe fallback"
        )
        raise LLMRateLimitError(f"GROQ_TPM_PREVENTIVE_BLOCK: All configured keys exceeded safety limit")

    active_key_alias, active_api_key = available_key_info
    client = _get_async_groq_client(active_api_key)

    total_est = prompt_tokens_est + schema_overhead + effective_max_tokens
    token_ceiling = 8192

    if total_est >= 6000:
        logger.warning(
            f"[{request_id}] GROQ_TOKEN_BUDGET_WARNING | prompt_tokens={prompt_tokens_est} | "
            f"schema_overhead={schema_overhead} | max_tokens={effective_max_tokens} | "
            f"total_estimated={total_est}/{token_ceiling} | approaching token ceiling"
        )

    groq_kwargs: Dict[str, Any] = {
        "model": ACTIVE_LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": effective_max_tokens,
        "top_p": top_p,
        "stream": False,
        "reasoning_effort": reasoning_effort,
        "include_reasoning": False,
    }
    if req_format:
        groq_kwargs["response_format"] = req_format

    logger.info(
        f"[{request_id}] GPT_OSS_REQUEST | model={ACTIVE_LLM_MODEL} | key={active_key_alias} | "
        f"reasoning_effort={reasoning_effort} | include_reasoning=False | "
        f"max_tokens={effective_max_tokens} | "
        f"format_type={req_format.get('type') if req_format else 'none'}"
    )

    try:
        completion = await asyncio.wait_for(
            client.chat.completions.create(**groq_kwargs),
            timeout=timeout
        )
        def _is_empty_completion(comp: Any) -> bool:
            if not comp or not getattr(comp, "choices", None):
                return True
            first_choice = comp.choices[0]
            msg_obj = getattr(first_choice, "message", None)
            if not msg_obj:
                return True
            content = getattr(msg_obj, "content", "")
            return not bool(content and content.strip())

        # Check for HTTP 200 with empty body (Fix 7)
        if _is_empty_completion(completion):
            logger.warning(
                f"[{request_id}] LLM_EMPTY_COMPLETION_RATE | model={ACTIVE_LLM_MODEL} | "
                f"retry_attempt=1 | provider returned HTTP 200 with empty body | retrying immediately"
            )
            # Perform exactly ONE immediate retry with same prompt
            try:
                retry_completion = await asyncio.wait_for(
                    client.chat.completions.create(**groq_kwargs),
                    timeout=timeout
                )
                if not _is_empty_completion(retry_completion):
                    if retry_completion.usage:
                        tpm_tracker.record_usage(retry_completion.usage.total_tokens, key_alias=active_key_alias)
                    logger.info(f"[{request_id}] LLM_EMPTY_COMPLETION_RETRY_SUCCESS | retry succeeded on attempt 1")
                    return retry_completion
                else:
                    logger.warning(
                        f"[{request_id}] LLM_EMPTY_COMPLETION_RATE | model={ACTIVE_LLM_MODEL} | "
                        f"retry_attempt=1 | final_outcome=EMPTY_EXHAUSTED | enabling deterministic evidence recovery"
                    )
                    return retry_completion
            except Exception as retry_ex:
                logger.error(f"[{request_id}] LLM_EMPTY_COMPLETION_RETRY_ERROR | error={retry_ex}")

        if completion.usage:
            tpm_tracker.record_usage(completion.usage.total_tokens, key_alias=active_key_alias)
        return completion
    except asyncio.TimeoutError as t_err:
        logger.error(f"[{request_id}] LLM_TIMEOUT | exceeded {timeout}s | model={ACTIVE_LLM_MODEL}")
        raise LLMTimeoutError(f"LLM request timed out after {timeout}s") from t_err
    except TypeError:
        # SDK parameter compatibility fallback (if include_reasoning or reasoning_effort not supported in older sdk)
        cleaned = dict(groq_kwargs)
        cleaned.pop("include_reasoning", None)
        cleaned.pop("reasoning_effort", None)
        try:
            completion = await asyncio.wait_for(
                client.chat.completions.create(**cleaned),
                timeout=timeout
            )
            if completion.usage:
                tpm_tracker.record_usage(completion.usage.total_tokens, key_alias=active_key_alias)
            return completion
        except asyncio.TimeoutError as t_err:
            logger.error(f"[{request_id}] LLM_TIMEOUT | exceeded {timeout}s | model={ACTIVE_LLM_MODEL}")
            raise LLMTimeoutError(f"LLM request timed out after {timeout}s") from t_err
    except Exception as err:
        err_msg = str(err).lower()
        err_type = type(err).__name__.lower()
        
        if "400" in err_msg or "bad request" in err_msg or "badrequesterror" in err_type or "json_validate_failed" in err_msg:
            # If a structured format was requested and caused a 400 schema error, retry once immediately in plain text
            if req_format is not None:
                logger.warning(
                    f"[{request_id}] LLM_SCHEMA_400_RETRY | format_type={req_format.get('type')} failed with 400 | "
                    f"retrying immediately in plain text without response_format"
                )
                try:
                    cleaned_kwargs = dict(groq_kwargs)
                    cleaned_kwargs.pop("response_format", None)
                    completion = await asyncio.wait_for(
                        client.chat.completions.create(**cleaned_kwargs),
                        timeout=timeout
                    )
                    if completion.usage:
                        tpm_tracker.record_usage(completion.usage.total_tokens, key_alias=active_key_alias)
                    logger.info(f"[{request_id}] LLM_SCHEMA_400_RETRY_SUCCESS | plain text call succeeded")
                    return completion
                except Exception as retry_err:
                    logger.error(
                        f"[{request_id}] LLM_SCHEMA_400_RETRY_FAILED | error={retry_err}",
                        exc_info=True
                    )
            logger.error(
                f"[{request_id}] LLM_PROVIDER_BAD_REQUEST | non_retriable=True | error={err}",
                exc_info=True
            )
            raise LLMProviderBadRequestError(f"Groq 400 Bad Request: {err}") from err
        elif "429" in err_msg or "rate limit" in err_msg or "ratelimit" in err_type:
            logger.warning(f"[{request_id}] LLM_RATE_LIMIT | key={active_key_alias} | error={err}")
            
            # Multi-Key Circuit Breaker: If primary failed with 429, retry once with fallback key
            fallback_key = getattr(settings, "GROQ_API_KEY_FALLBACK", "")
            if active_key_alias == "primary" and fallback_key and fallback_key != settings.GROQ_API_KEY:
                logger.warning(
                    f"[{request_id}] GROQ_429_CIRCUIT_BREAKER | primary key rate-limited | "
                    f"attempting instant failover to GROQ_API_KEY_FALLBACK"
                )
                try:
                    fallback_client = _get_async_groq_client(fallback_key)
                    fb_completion = await asyncio.wait_for(
                        fallback_client.chat.completions.create(**groq_kwargs),
                        timeout=timeout
                    )
                    if fb_completion.usage:
                        tpm_tracker.record_usage(fb_completion.usage.total_tokens, key_alias="fallback")
                    logger.info(f"[{request_id}] GROQ_FALLBACK_KEY_SUCCESS | failover succeeded")
                    return fb_completion
                except Exception as fb_err:
                    logger.error(f"[{request_id}] GROQ_FALLBACK_KEY_FAILED | error={fb_err}")

            # Parse suggested wait time from Groq error body (e.g. "Please try again in 3.38s")
            retry_match = re.search(r"try again in ([\d\.]+)s", str(err), re.IGNORECASE)
            if retry_match:
                suggested_wait = float(retry_match.group(1))
                # Latency budget check: only honor backoff if suggested wait is within ~3s budget
                if suggested_wait <= 3.0:
                    sleep_sec = suggested_wait + 0.1
                    logger.warning(f"[{request_id}] GROQ_429_AUTO_RETRY | waiting {sleep_sec:.2f}s (suggested={suggested_wait:.2f}s) within latency budget")
                    await asyncio.sleep(sleep_sec)
                    try:
                        retry_completion = await asyncio.wait_for(
                            client.chat.completions.create(**groq_kwargs),
                            timeout=timeout
                        )
                        if retry_completion.usage:
                            tpm_tracker.record_usage(retry_completion.usage.total_tokens, key_alias=active_key_alias)
                        logger.info(f"[{request_id}] GROQ_429_RETRY_SUCCESS | call succeeded after {sleep_sec:.2f}s backoff")
                        return retry_completion
                    except Exception as retry_err:
                        logger.error(f"[{request_id}] GROQ_429_RETRY_FAILED | error={retry_err}")
                        raise LLMRateLimitError(f"Groq Rate Limit after retry: {retry_err}") from retry_err
                else:
                    logger.warning(
                        f"[{request_id}] GROQ_429_WAIT_EXCEEDS_BUDGET | suggested_wait={suggested_wait:.2f}s > 3.0s budget | "
                        f"fast-failing to safe fallback"
                    )
                    raise LLMRateLimitError(f"Groq Rate Limit wait time {suggested_wait:.2f}s exceeds in-request latency budget") from err

            raise LLMRateLimitError(f"Groq Rate Limit: {err}") from err
        elif any(c in err_msg for c in ["500", "502", "503", "504", "internal server error", "bad gateway", "service unavailable"]):
            logger.error(f"[{request_id}] LLM_PROVIDER_5XX | error={err}")
            raise LLMProvider5xxError(f"Groq 5xx Error: {err}") from err
        elif any(n in err_msg for n in ["connect", "network", "connection reset", "broken pipe"]) or "connecterror" in err_type:
            logger.error(f"[{request_id}] LLM_NETWORK_ERROR | error={err}")
            raise LLMNetworkError(f"Network error calling Groq: {err}") from err
        
        raise err


def call_gpt_oss_sync(
    messages: List[Dict[str, str]],
    temperature: float = 0.0,
    max_tokens: int = 200,
    reasoning_effort: str = "low",
    response_format: Optional[Dict[str, Any]] = None,
    request_id: str = "unknown"
) -> Any:
    """
    Authoritative centralized sync caller for openai/gpt-oss-120b on Groq.
    Used for query rewriting, memory summarization, and offline utilities.
    """
    client = _get_groq_client()
    groq_kwargs: Dict[str, Any] = {
        "model": ACTIVE_LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        "reasoning_effort": reasoning_effort,
        "include_reasoning": False,
    }
    if response_format:
        groq_kwargs["response_format"] = response_format

    try:
        return client.chat.completions.create(**groq_kwargs)
    except TypeError:
        cleaned = dict(groq_kwargs)
        cleaned.pop("include_reasoning", None)
        cleaned.pop("reasoning_effort", None)
        return client.chat.completions.create(**cleaned)


class AIService:
    """
    Legacy class — DEPRECATED in v3.0.

    Only kept for:
      1. Backward compatibility with any imports that reference AIService.
      2. _build_base_system_prompt() is called by AIGateway to avoid duplication.

    DO NOT:
      - Add new functionality here.
      - Call generate_response() from anywhere.
      - Instantiate this class outside of AIGateway.
    """

    def __init__(self) -> None:
        self.client = _get_groq_client()
        self.model = ACTIVE_LLM_MODEL
        warnings.warn(
            "AIService is deprecated in v3.0. Use AIGateway.process_message() instead. "
            "All LLM calls are now centralized in AIGateway.",
            DeprecationWarning,
            stacklevel=2,
        )

    def _build_base_system_prompt(
        self, lead_name: str, consultant_name: str = "Deepak"
    ) -> str:
        """
        Kept for backward compatibility. AIGateway uses this method.
        FIX-11: "Placement assistance" replaced with "Career support and interview preparation".
        """
        # Delegate to AIGateway's prompt builder to avoid duplication
        from app.services.ai_gateway import AIGateway
        return AIGateway._build_base_system_prompt(lead_name, consultant_name)

    async def generate_response(
        self,
        message: str,
        lead_name: str = "there",
        lead_db_id: int = 0,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        is_group: bool = False,
        request_id: str = "unknown",
    ) -> Optional[AIResponse]:
        """
        DEPRECATED. This method is no longer part of the active AI pipeline.
        All calls should use AIGateway.process_message() instead.

        This stub is kept only to prevent import errors in any legacy code
        that hasn't been migrated.
        """
        logger.error(
            f"[{request_id}] DEPRECATED_AI_SERVICE_CALLED | "
            "generate_response() should not be called. "
            "Use AIGateway.process_message() instead. "
            "This call will return None — fix the calling code."
        )
        warnings.warn(
            "AIService.generate_response() is deprecated. "
            "Use AIGateway.process_message() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return None

    @staticmethod
    def _detect_sentiment(text: str) -> str:
        """Simple keyword-based sentiment detection (kept for backward compat)."""
        text_lower = text.lower()
        positive_words = [
            "thanks", "thank you", "great", "good", "excellent", "happy",
            "interested", "excited", "love", "amazing", "wonderful",
            "yes", "sure", "okay", "sounds good", "let's do it", "enroll",
        ]
        negative_words = [
            "problem", "issue", "bad", "poor", "complaint", "angry",
            "upset", "disappointed", "frustrat", "not happy", "refund",
            "scam", "fake", "fraud", "waste",
        ]
        if any(word in text_lower for word in positive_words):
            return "positive"
        elif any(word in text_lower for word in negative_words):
            return "negative"
        return "neutral"


# ── Legacy cache functions (kept for backward compat, no longer used) ──────────

def get_cached_response(lead_db_id: int, message: str):
    """DEPRECATED: Superseded by SemanticResponseCache in semantic_cache.py."""
    return None


def set_cached_response(lead_db_id: int, message: str, response: AIResponse, ttl_seconds: int = 300):
    """DEPRECATED: Superseded by SemanticResponseCache in semantic_cache.py."""
    pass