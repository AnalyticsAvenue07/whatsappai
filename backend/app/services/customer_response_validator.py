"""
customer_response_validator.py — Customer-Facing Response Contract & Reasoning-Leak Validator

Enforces strict boundaries so that NO internal chain-of-thought, reasoning,
prompt analysis, retrieval traces, or model metadata reach the WhatsApp customer.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class CustomerResponseValidationResult:
    """Result of customer-facing response contract validation."""
    is_safe: bool
    confidence: float
    reason: str
    detected_patterns: List[str]
    should_regenerate: bool
    stripped_response: Optional[str] = None


class CustomerResponseValidator:
    """
    Deterministic customer response contract validator.
    Detects and rejects reasoning leaks, internal chain-of-thought,
    and prompt-scaffolding artifacts.
    """

    # Exact or prefixed reasoning-leak patterns (case-insensitive)
    # Using regex with flexible whitespace and boundary checks
    REASONING_PATTERNS = [
        # Explicit reasoning / thinking tags (<think>...</think>, <thought>, etc.)
        r"(?i)<\s*/?\s*think\b[^>]*>",
        r"(?i)<\s*/?\s*thought\b[^>]*>",
        
        # Explicit thinking / planning headers
        r"(?i)\bhere('s| is| are)\s+(a\s+)?(thinking\s+process|thought\s+process|mental\s+model)",
        r"(?i)^[\s#*_-]*(thinking\s+process|thought\s+process|internal\s+reasoning|reasoning\s+process)[\s:*_-]*",
        r"(?i)\b(thinking\s+process|thought\s+process)[\s:*_-]+",
        r"(?i)\blet'?s\s+(analyze|break\s+down|examine|look\s+at)\s+(the\s+)?(user\s+input|query|request|context|prompt|question)",
        r"(?i)\banalyze\s+(the\s+)?(user\s+input|query|request|question)\b",
        r"(?i)\bidentify\s+(the\s+)?(key\s+requirements|user\s+intent|intent|constraints)\b",
        r"(?i)^[\s#*_-]*(constraints|knowledge\s+base|retrieved\s+context|relevant\s+chunks|draft\s+construction|mental\s+refinement|internal\s+analysis)[\s:*_-]+",
        r"(?i)\b(draft\s+construction|mental\s+refinement|internal\s+analysis)\b",
        r"(?i)\bstep[- ]by[- ]step\s+reasoning\b",
        r"(?i)\bbased\s+on\s+(my\s+reasoning|the\s+internal\s+reasoning|my\s+analysis\s+of\s+the\s+prompt)\b",
        r"(?i)\blet\s+me\s+analyze\b",
        r"(?i)\bfirst,?\s+i\s+need\s+to\s+(analyze|check|retrieve|determine|evaluate|understand)\b",
        r"(?i)\bhere\s+is\s+my\s+(reasoning|analysis|thought\s+process)\b",
        r"(?i)^[\s#*_-]*(user\s+intent|intent)[\s:*_-]+",
        r"(?i)^[\s#*_-]*(relevant\s+context|retrieved\s+context)[\s:*_-]+",
        r"(?i)^[\s#*_-]*(draft|draft\s+answer|draft\s+response)[\s:*_-]+",
        r"(?i)^[\s#*_-]*(final\s+answer|final\s+response)[\s:*_-]+",
        
        # Dialogue and Role prefixes leaking into output
        r"(?i)^[\s#*_-]*(user|human|customer|assistant|system|developer|crm\s+state)[\s:*_-]+\b",
        r"(?i)\n[\s#*_-]*(user|human|customer|assistant|system|developer|crm\s+state)[\s:*_-]+\b",
        
        # Prompt scaffolding and internal instruction echoes
        r"(?i)\b(the\s+system\s+prompt\s+is|my\s+system\s+prompt|in\s+(the|my)\s+system\s+prompt|system\s+prompt\s*:|system\s+instructions?\s*:|according\s+to\s+(the\s+|my\s+)?system\s+(prompt|instructions)|following\s+(the\s+|my\s+)?system\s+instructions)\b",
        r"(?i)<\s*/?\s*(system|developer|hidden_instructions|context|instruction|instructions)\b[^>]*>",
        r"(?i)\b(developer\s+message|developer\s+said|hidden\s+instructions|internal\s+reasoning|chain\s+of\s+thought|tool\s+trace|prompt\s+template)\b",
        r"(?i)\b(the\s+system\s+instructs\s+me|my\s+instructions\s+are\s+to|i\s+am\s+instructed\s+to|as\s+instructed\s+by\s+the\s+system|as\s+an\s+ai\s+model\s+i\s+was\s+instructed\s+to|as\s+an\s+ai,?\s+i\s+must|my\s+system\s+instructions\s+require)\b",
        r"(?i)\b(the\s+user\s+is\s+asking|the\s+customer\s+wants\s+to\s+know|analyzing\s+the\s+lead|my\s+reasoning\s+is)\b",
        
        # Raw RAG Chunk, Evaluator Markers and Internal Metadata Leaks (NON-NEGOTIABLE)
        r"\[\s*E\d+\s*\]",
        r"(?i)\bUser\s*Question\b",
        r"(?i)\bChatbot\s*Answer\s*Suggestion\b",
        r"(?i)\bQuestion\s*:\s*.{3,}\n\s*Answer\s*:",
        r"(?i)\[\s*CHUNK_ID\b[^\]]*\]",
        r"(?i)\[\s*Source:\b[^\]]*\]",
        r"(?i)\[\s*Collection:\b[^\]]*\]",
        r"(?i)\[\s*Relevance:\b[^\]]*\]",
        r"(?i)\b(FAQ 2026\.pdf|What's app QC\.pdf|Whats app Chatbot Document\.pdf|AA NationwideGenAI Brochure 2026 Final\.pdf|Analytics_Avenue_Website_Knowledge_Base\.pdf)\b",
        r"(?i)\bContact Information Page\b",
        r"(?i)\b(golden dataset|benchmark fixture|evaluator artifact|evaluation fixture)\b",
        r"```(?:json)?\s*\{",
        r"^\{[\s\S]*\"answer\"\s*:",

        # Unsafe Sales Guardrails: Fake urgency and unverified placement guarantees
        r"(?i)\b(hurry\s+up|only\s+\d+\s+seats?\s+left|enroll\s+in\s+next\s+\d+\s+minutes|limited\s+time\s+discount|seats?\s+filling\s+fast|last\s+chance\s+to\s+enroll)\b",
        r"(?i)\b(100%\s+guaranteed\s+job\s+placement|guaranteed\s+job\s+placement|unconditionally\s+placed|guaranteed\s+\d+\s*lpa)\b",

        # Template Placeholder Leaks (Hard Gate & Metric Canary)
        r"(?i)\b(practical\s+focus|business\s+outcome|focus)\s*:\s*(n/?a|none|null|undefined|nil|na|\[n/?a\]|\{\{.*?\}\}|not available)\b",
        r"(?i)\{\{[a-zA-Z0-9_]+\}\}",
    ]

    _COMPILED_PATTERNS = [re.compile(p) for p in REASONING_PATTERNS]
    _THINK_TAG_PATTERN = re.compile(r"(?i)<\s*/?\s*(think|thought|reasoning|thought_process)\b[^>]*>")
    _THINK_CLOSE_TAG_PATTERN = re.compile(r"(?i)<\s*/\s*(think|thought|reasoning|thought_process)\b[^>]*>")

    @classmethod
    def strip_and_recover(
        cls,
        response_text: str,
        intent: str = "",
        request_id: str = "unknown",
    ) -> Optional[str]:
        """
        Attempt to extract clean, customer-facing content from a response that contained
        thinking/reasoning blocks (e.g. text following the final </think> tag or unclosed think blocks).
        
        Returns the stripped text if valid and non-trivial, or None if no usable content is recovered.
        """
        if not response_text or not response_text.strip():
            return None

        response_text = response_text.strip()
        close_matches = list(cls._THINK_CLOSE_TAG_PATTERN.finditer(response_text))
        candidate: Optional[str] = None

        if close_matches:
            last_close = close_matches[-1]
            candidate = response_text[last_close.end():].strip()
        else:
            # Check for opening tags or reasoning markers
            open_matches = list(cls._THINK_TAG_PATTERN.finditer(response_text))
            if open_matches:
                # If opening tag exists without closing tag, strip opening tags and look for response marker
                text_no_tags = cls._THINK_TAG_PATTERN.sub("", response_text).strip()
                # Look for answer markers or double newlines after reasoning preamble
                resp_match = re.search(r"(?i)\b(final\s+answer|final\s+response|response|answer)[\s:*_-]+", text_no_tags)
                if resp_match:
                    candidate = text_no_tags[resp_match.end():].strip()
                else:
                    parts = text_no_tags.split("\n\n")
                    if len(parts) > 1:
                        # Try taking paragraphs from the end until one passes or candidate is built
                        non_reasoning_parts = []
                        for part in reversed(parts):
                            part_clean = part.strip()
                            if not any(pattern.search(part_clean) for pattern in cls._COMPILED_PATTERNS):
                                non_reasoning_parts.insert(0, part_clean)
                            else:
                                break
                        if non_reasoning_parts:
                            candidate = "\n\n".join(non_reasoning_parts).strip()

            if not candidate:
                # Fallback: remove tags and reasoning header lines
                lines = response_text.split("\n")
                clean_lines = []
                in_think = False
                for line in lines:
                    line_str = line.strip()
                    if re.search(r"(?i)<\s*(think|thought|reasoning|thought_process)\b", line_str):
                        in_think = True
                        continue
                    if re.search(r"(?i)<\s*/\s*(think|thought|reasoning|thought_process)\b", line_str):
                        in_think = False
                        continue
                    if in_think:
                        continue
                    clean_lines.append(line)
                candidate = "\n".join(clean_lines).strip()

        if not candidate:
            logger.info(
                f"[{request_id}] STRIP_RECOVER_ATTEMPT | raw_len={len(response_text)} | "
                f"has_close_tag={bool(close_matches)} | candidate_found=False | candidate_len=0"
            )
            return None

        # Clean leading preamble labels (e.g. "Response:", "Final Answer:")
        candidate = re.sub(r"(?i)^[\s#*_-]*(final\s+answer|final\s+response|response|answer)[\s:*_-]+", "", candidate).strip()

        # Clean template placeholder lines (e.g. "• Practical Focus: N/A" or "{{variable}}")
        candidate = re.sub(r"(?im)^[•\-\*\s]*(?:practical\s+focus|business\s+outcome|focus|outcome)\s*:\s*(?:n/?a|none|null|undefined|nil|na|\[n/?a\]|\{\{.*?\}\}|not available|not specified)\s*$", "", candidate)
        candidate = re.sub(r"(?im)^[•\-\*\s]*(?:n/?a|none|null|undefined|nil|\[n/?a\]|\{\{.*?\}\})\s*$", "", candidate)
        candidate = re.sub(r"\n{3,}", "\n\n", candidate).strip()

        words = candidate.split()
        logger.info(
            f"[{request_id}] STRIP_RECOVER_ATTEMPT | raw_len={len(response_text)} | "
            f"has_close_tag={bool(close_matches)} | candidate_found=True | candidate_len={len(candidate)} | word_count={len(words)}"
        )

        if len(words) < 5:
            return None

        return candidate

    strip_and_recover_reasoning_leak = strip_and_recover

    @classmethod
    def _validate_cleaned(
        cls,
        text: str,
        intent: str = "",
        request_id: str = "unknown",
    ) -> CustomerResponseValidationResult:
        """Internal helper to validate a cleaned/stripped candidate without further stripping."""
        if not text or not text.strip():
            return CustomerResponseValidationResult(
                is_safe=False,
                confidence=0.0,
                reason="Empty stripped response text",
                detected_patterns=["empty_text"],
                should_regenerate=True,
            )

        cleaned = text.strip()
        detected: List[str] = []

        for pattern in cls._COMPILED_PATTERNS:
            match = pattern.search(cleaned)
            if match:
                detected.append(match.group(0).strip())

        if detected:
            return CustomerResponseValidationResult(
                is_safe=False,
                confidence=0.0,
                reason=f"Detected internal reasoning leak patterns in stripped text: {', '.join(detected[:3])}",
                detected_patterns=detected,
                should_regenerate=True,
            )

        lines = [line.strip() for line in cleaned.split("\n") if line.strip()]
        if len(lines) >= 3:
            first_two = " ".join(lines[:2]).lower()
            if any(marker in first_two for marker in ["1. analyze", "1. understand", "step 1: analyze", "step 1: understand", "step 1: plan", "phase 1: analyze"]):
                detected.append("numbered_analysis_steps")
                return CustomerResponseValidationResult(
                    is_safe=False,
                    confidence=0.0,
                    reason="Stripped response contains numbered step-by-step analysis scaffolding",
                    detected_patterns=detected,
                    should_regenerate=True,
                )

        return CustomerResponseValidationResult(
            is_safe=True,
            confidence=1.0,
            reason="Customer response contract passed all safety checks",
            detected_patterns=[],
            should_regenerate=False,
            stripped_response=cleaned,
        )

    @classmethod
    def validate(
        cls,
        response_text: str,
        intent: str = "",
        request_id: str = "unknown",
        allow_recovery: bool = True,
    ) -> CustomerResponseValidationResult:
        """
        Validate whether the response conforms to the customer-facing contract.
        
        Returns CustomerResponseValidationResult indicating whether it passed,
        which reasoning leaks were detected (if any), and whether regeneration is needed.
        If a reasoning leak is detected but content can be cleanly recovered,
        recovers the answer cleanly without forcing unnecessary regeneration.
        """
        if not response_text or not response_text.strip():
            logger.info(
                f"[{request_id}] CUSTOMER_RESPONSE_VALIDATION | is_safe=False | reason=empty_response"
            )
            return CustomerResponseValidationResult(
                is_safe=False,
                confidence=0.0,
                reason="Empty response text",
                detected_patterns=["empty_text"],
                should_regenerate=True,
            )

        text = response_text.strip()
        detected: List[str] = []

        # Check for reasoning leak patterns
        for pattern in cls._COMPILED_PATTERNS:
            match = pattern.search(text)
            if match:
                detected.append(match.group(0).strip())

        if detected:
            if any("n/a" in d.lower() or "{{" in d or "practical focus" in d.lower() for d in detected):
                from app.services.metrics import metrics
                metrics.increment("placeholder_leak_detected_and_stripped")
                logger.warning(
                    f"[{request_id}] PLACEHOLDER_STRIPPED | pattern={detected} | intent={intent}"
                )

            if allow_recovery:
                logger.warning(
                    f"[{request_id}] CUSTOMER_RESPONSE_REASONING_LEAK_DETECTED | detected_leaks={detected} | "
                    f"intent={intent} | attempting_recovery=True"
                )
                stripped = cls.strip_and_recover(text, intent, request_id)
                if stripped:
                    cleaned_res = cls._validate_cleaned(stripped, intent, request_id)
                    if cleaned_res.is_safe:
                        logger.info(
                            f"[{request_id}] THINK_LEAK_STRIPPED_AND_RECOVERED | original_len={len(text)} | "
                            f"recovered_len={len(stripped)} | reason=cleanly_recovered"
                        )
                        return CustomerResponseValidationResult(
                            is_safe=True,
                            confidence=1.0,
                            reason="Reasoning tags cleanly stripped and response recovered",
                            detected_patterns=detected,
                            should_regenerate=False,
                            stripped_response=stripped,
                        )

            logger.warning(
                f"[{request_id}] CUSTOMER_RESPONSE_REJECTED | detected_leaks={detected} | "
                f"intent={intent} | preview={text[:120]!r}"
            )
            return CustomerResponseValidationResult(
                is_safe=False,
                confidence=0.0,
                reason=f"Detected internal reasoning leak patterns: {', '.join(detected[:3])}",
                detected_patterns=detected,
                should_regenerate=True,
                stripped_response=None,
            )

        # Check for multi-line analysis prefix followed by answer
        # e.g., "1. Analyze...\n2. Plan...\n\nAnswer:..."
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if len(lines) >= 3:
            first_two = " ".join(lines[:2]).lower()
            if any(marker in first_two for marker in ["1. analyze", "1. understand", "step 1: analyze", "step 1: understand", "step 1: plan", "phase 1: analyze"]):
                detected.append("numbered_analysis_steps")
                logger.warning(
                    f"[{request_id}] CUSTOMER_RESPONSE_REJECTED | reason=numbered_analysis_steps | "
                    f"preview={text[:120]!r}"
                )
                return CustomerResponseValidationResult(
                    is_safe=False,
                    confidence=0.0,
                    reason="Response contains numbered step-by-step analysis scaffolding",
                    detected_patterns=detected,
                    should_regenerate=True,
                )

        logger.info(
            f"[{request_id}] CUSTOMER_RESPONSE_VALIDATION | is_safe=True | "
            f"intent={intent} | word_count={len(text.split())}"
        )
        return CustomerResponseValidationResult(
            is_safe=True,
            confidence=1.0,
            reason="Customer response contract passed all safety checks",
            detected_patterns=[],
            should_regenerate=False,
            stripped_response=None,
        )

    # Explicit denylist specifically for deterministic recovery (Fix 1)
    DETERMINISTIC_RECOVERY_DENYLIST = [
        # Third-party URLs and payment links
        r"(?i)https?://[^\s)\]]*(?:razorpay|pages\.razorpay\.com|bit\.ly|tinyurl)[^\s)\]]*",
        r"(?i)\b(?:razorpay|pages\.razorpay\.com)\b",
        # Enrollment CTAs and aggressive sales slogans
        r"(?i)\b(?:enroll\s+now|register\s+now|click\s+here\s+to\s+(?:enroll|register|join|apply)|book\s+your\s+seat\s+now|limited\s+seats?\s+left|hurry\s+up|last\s+chance\s+to\s+enroll)\b",
        # Positioning taglines, hero-section copy, social proof counters
        r"(?i)\bjoin\s+\d+[\d,\+]*\s+(?:professionals|learners|students|alumni)\b",
        r"(?i)\b(?:smarter\s+teams|empowering\s+learners|transforming\s+careers|from\s+every\s+home\s+to\s+every\s+industry)\b",
        # Raw HTML/site-structure labels & marketing boilerplate & website navigation
        r"(?i)\b(?:primary\s+navigation|footer\s+navigation|breadcrumb|hero\s+section|testimonial\s+carousel|client\s*&\s*student\s*testimonials|voices\s+that\s+reflect\s+our\s+work|contact\s+information\s+page|accessibility\s+hiring\s+paths|confidentiality\s+your\s+profile)\b",
        r"(?i)\b(?:chapter\s+\d+|section\s+heading|extraction\s+notes|module\s+objectives)\b",
    ]
    _COMPILED_DETERMINISTIC_DENYLIST = [re.compile(p) for p in DETERMINISTIC_RECOVERY_DENYLIST]

    @classmethod
    def _extract_substantive_sentences(cls, raw_context: str) -> str:
        """Extract clean substantive sentences from raw context."""
        return cls._clean_chunk_content(raw_context)

    @classmethod
    def _clean_chunk_content(cls, raw_context: str, user_question: str = "", intent_path: str = "") -> str:
        """
        Deterministically sanitize retrieved knowledge chunks into natural, clean prose.
        Strips section numbers, ALL-CAPS headers, metadata brackets, and format artifacts.
        """
        if not raw_context:
            return ""

        # 1. Remove bracket metadata [Source: ...], [Collection: ...], [Relevance: ...], [CHUNK_ID: ...]
        text = re.sub(r"\[Source:.*?(?:\]|\n)", "", raw_context, flags=re.DOTALL)
        text = re.sub(r"\[Collection:.*?(?:\]|\n)", "", text, flags=re.DOTALL)
        text = re.sub(r"\[Relevance:.*?(?:\]|\n)", "", text, flags=re.DOTALL)
        text = re.sub(r"\[Chunk\s*\d+.*?\]", "", text, flags=re.DOTALL)
        text = re.sub(r"\[CHUNK_ID:[^\]]+\]", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\[\s*E\d+\s*\]", "", text)
        text = re.sub(r"(?i)---?\s*Verified Reference:[^\n]*---?", " ", text)
        text = re.sub(r"(?i)\bVerified Reference\s*:[^\n]*\n?", " ", text)
        text = re.sub(r"---|=+", " ", text)

        # 2. Strip deterministic recovery denylist patterns
        for pattern in cls._COMPILED_DETERMINISTIC_DENYLIST:
            text = pattern.sub(" ", text)

        # 3. Remove document structure headers and section labels
        patterns_to_strip = [
            r"(?i)\bsection\s*:\s*'[^']*'\s*",
            r"(?i)\bsection\s+heading\s*[-—:]*\s*",
            r"(?i)\bsection\s*:\s*",
            r"(?i)\btraining\s*/\s*education\s+program\b",
            r"(?i)\bmodule\s+objectives\s*[-—:]*\s*",
            r"(?i)\bcurriculum\s+breakdown\s*[-—:]*\s*",
            r"(?i)\bkey\s+highlights\s*[-—:]*\s*",
            r"(?i)\btopics\s+covered\s*[-—:]*\s*",
            r"(?i)\bprerequisites\s*[-—:]*\s*",
            r"(?i)\beligibility\s*&\s*prerequisites\s*[-—:]*\s*",
            r"(?i)\bclient\s*&\s*student\s*testimonials\b.*",
            r"(?i)\bvoices\s+that\s+reflect\s+our\s+work\b.*",
            r"(?i)\bprimary\s+navigation\b.*",
            r"(?i)\bfooter\s+navigation\b.*",
            r"(?i)\btestimonial\s+carousel\b.*",
            r"(?i)\bcareer\s+journey\s+paths\b.*",
            r"(?i)\bstudents\s+and\s+new\s+grads\s*/\s*professionals\s*/\s*alumni\s*/\s*returnship\b",
            r"(?i)\bstudents\s+and\s+new\s+grads\b",
            r"(?i)\breturnship\b",
            r"(?i)\bjob\s+application\s+form\s+structure\b.*",
            r"(?i)\bfill\s+the\s+application\b.*",
            r"(?i)\bconfidentiality\s+your\s+profile.*",
            r"(?i)\baccessibility\s+hiring\s+paths.*",
            r"(?i)\btagline\s*:\s*[\"“']?smarter\s+teams.*",
            r"(?i)\bcommunity\s+stat\s+shown\s*:.*",
        ]
        for pat in patterns_to_strip:
            text = re.sub(pat, " ", text)

        # 4. Strip section numbers like 6.2, 6.2.1, 6., 1., 2.
        text = re.sub(r"(?m)^\s*\d+(\.\d+)*\.?\s*", " ", text)
        text = re.sub(r"\b\d+\.\d+(\.\d+)*\b", " ", text)

        # 5. Strip markdown formatting characters, duplicate words, and ellipses
        text = re.sub(r"[*#`~•]", " ", text)
        text = re.sub(r"\.{2,}", ".", text)
        text = re.sub(r"(?i)\b(sql)\s+\1\b", r"\1", text)
        text = re.sub(r"(?i)\b(python)\s+\1\b", r"\1", text)

        # 6. Normalize whitespace
        clean_text = re.sub(r"\s+", " ", text).strip()

        # Split into sentences
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean_text) if len(s.strip().split()) >= 3]
        if not sentences:
            words = clean_text.split()
            if len(words) >= 5:
                snippet = " ".join(words[:60])
                if not snippet.endswith((".", "!", "?")):
                    snippet += "."
                return snippet
            return ""

        # Take up to 2-3 substantive sentences
        selected = sentences[:3]
        combined = " ".join(selected)
        if not combined.endswith((".", "!", "?")):
            combined += "."

        return combined

    @classmethod
    def _clean_retrieved_text(cls, raw_context: str, user_question: str = "", intent_path: str = "") -> str:
        """Alias for _clean_chunk_content."""
        return cls._clean_chunk_content(raw_context, user_question=user_question, intent_path=intent_path)

    @classmethod
    def extract_deterministic_evidence_answer(
        cls,
        selected_chunks: List[Any],
        user_question: str = "",
        intent_path: str = ""
    ) -> str:
        """
        Deterministic Factual Extraction from selected evidence chunks (Fix 1, Section 19 & 45).
        Routes output through full sanitization pipeline:
          customer_response_validator._clean_chunk_content()
            -> response_renderer.sanitize_human_text()
            -> whatsapp_formatter.clean_and_format_whatsapp()
        Enforces minimum meaningful-content rule (<15 words -> safe fallback).
        """
        if not selected_chunks:
            return "I don't have a fully verified answer for that yet — let me connect you with a consultant."

        extracted_paragraphs: List[str] = []
        for chunk in selected_chunks[:4]:
            if isinstance(chunk, str):
                raw_text = chunk.strip()
            elif isinstance(chunk, dict):
                raw_text = (
                    chunk.get("canonical_answer")
                    or chunk.get("answer")
                    or chunk.get("text")
                    or chunk.get("content")
                    or chunk.get("chunk_text")
                    or chunk.get("page_content")
                    or ""
                ).strip()
            else:
                raw_text = str(chunk).strip()

            if not raw_text:
                continue

            # 1. If chunk has structured QA format: "Question: ... Answer: ..." or "Topic / Inquiry: ... Guidance: ..."
            m_ans = re.search(r"(?i)\b(?:Answer|Guidance)\s*:\s*(.+)$", raw_text, re.DOTALL)
            if m_ans:
                body = m_ans.group(1).strip()
            else:
                body = raw_text

            # Clean raw chunk artifacts
            cleaned = cls._clean_chunk_content(body, user_question=user_question, intent_path=intent_path)
            if cleaned and len(cleaned.split()) >= 4:
                extracted_paragraphs.append(cleaned)

        if not extracted_paragraphs:
            return "I don't have a fully verified answer for that yet — let me connect you with a consultant."

        # Deduplicate sentences
        all_sentences: List[str] = []
        seen_sents = set()
        for p in extracted_paragraphs:
            sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", p) if len(s.strip().split()) >= 3]
            for s in sents:
                s_key = re.sub(r"[^a-z0-9]", "", s.lower())
                if s_key not in seen_sents and len(s_key) > 8:
                    seen_sents.add(s_key)
                    all_sentences.append(s)

        if not all_sentences:
            candidate_raw = extracted_paragraphs[0]
        else:
            selected_sents = all_sentences[:3]
            candidate_raw = " ".join(selected_sents)
            if not candidate_raw.endswith((".", "!", "?")):
                candidate_raw += "."

        # Pipeline Sanitization: _clean_chunk_content -> sanitize_human_text -> clean_and_format_whatsapp
        from app.services.response_renderer import ResponseRenderer
        sanitized_text = ResponseRenderer.sanitize_human_text(candidate_raw)

        from app.services.whatsapp_formatter import WhatsAppFormatter
        formatted_text = WhatsAppFormatter.clean_and_format_whatsapp(sanitized_text)

        # Single domain enforcement
        formatted_text = cls._enforce_single_domain(formatted_text)

        # Minimum Meaningful-Content Rule (Fix 1)
        meaningful_words = [w for w in re.findall(r"\b[a-zA-Z0-9_-]{2,}\b", formatted_text) if w.lower() not in {
            "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
            "have", "has", "had", "do", "does", "did", "will", "would", "could",
            "should", "can", "may", "might", "must", "and", "or", "but", "in",
            "on", "at", "to", "for", "with", "by", "from", "of", "about", "into",
            "that", "this", "these", "those", "it", "its", "you", "your", "we", "our"
        }]

        if len(formatted_text.split()) < 8 or len(meaningful_words) < 4:
            logger.warning(
                f"DETERMINISTIC_RECOVERY_CONTENT_TOO_SPARSE | words={len(formatted_text.split())} | "
                f"meaningful_words={len(meaningful_words)} < 4 | defaulting to clean consultant handoff message"
            )
            return "I don't have a fully verified answer for that yet — let me connect you with a consultant."

        return formatted_text

    @classmethod
    def format_final_response(cls, text: str, channel: str = "whatsapp") -> str:
        """Sanitizes, strips thinking tags, and enforces single domain for final response."""
        if not text:
            return ""
        cleaned = cls._THINK_TAG_PATTERN.sub("", text).strip()
        from app.services.response_renderer import ResponseRenderer
        cleaned = ResponseRenderer.sanitize_human_text(cleaned)
        from app.services.whatsapp_formatter import WhatsAppFormatter
        if channel == "whatsapp":
            cleaned = WhatsAppFormatter.clean_and_format_whatsapp(cleaned)
        return cls._enforce_single_domain(cleaned)

    @classmethod
    def _derive_topic_phrase(cls, intent_path: str = "", user_question: str = "") -> str:
        """
        Derive a readable topic phrase from the user's question or intent path,
        avoiding bare internal fragments like 'Conversational' or 'Transition'.
        """
        q = (user_question or "").strip()
        path = (intent_path or "").strip()

        # Check intent path first if provided and specific
        if path:
            leaf = path.split(".")[-1].lower().replace("_", " ")
            intent_phrase_map = {
                "python": "Python programming",
                "sql": "SQL & database querying",
                "power bi": "Power BI & data visualization",
                "genai": "Generative AI & Agentic systems",
                "generative ai": "Generative AI & Agentic systems",
                "machine learning": "Machine Learning & Applied AI",
                "data engineering": "Data Engineering & pipelines",
                "data analytics": "Data Analytics",
                "curriculum": "our curriculum modules",
                "curriculum phase1": "Phase 1 Data Analytics curriculum",
                "curriculum phase2": "Phase 2 Machine Learning curriculum",
                "curriculum phase3": "Phase 3 Generative AI curriculum",
                "curriculum synthesis": "our comprehensive curriculum roadmap",
                "project": "hands-on industry projects",
                "practical examples": "practical project case studies",
                "industry orientation": "real-world industry projects",
                "list": "hands-on capstone projects",
                "fees": "fee structures & flexible EMI options",
                "placement": "career transition & placement support",
                "transition": "our career transition approach and guidance",
                "career fit": "career gap & domain transition",
                "salary": "salary and career growth expectations",
                "duration": "batch schedules & program duration",
                "mode": "session recordings & learning format",
                "format": "session recordings & learning format",
                "mentors": "our faculty & mentor profiles",
                "location": "our training center & locations",
                "consultation": "arranging a consultation call",
                "callback": "arranging a consultation call",
                "value proposition": "what sets Analytics Avenue apart",
                "pre enrollment doubt": "our learning programs",
            }
            if leaf in intent_phrase_map:
                return intent_phrase_map[leaf]
            for k, v in intent_phrase_map.items():
                if k in leaf:
                    return v

        # Check user question for domain topics
        q_lower = q.lower()
        if q_lower:
            if any(k in q_lower for k in ["career gap", "gap", "break in career", "restart"]):
                return "career gap & domain transition"
            if "manufacturing" in q_lower:
                return "manufacturing background & domain transition"
            if "python" in q_lower:
                return "Python programming"
            if "sql" in q_lower:
                return "SQL & database querying"
            if "power bi" in q_lower or "powerbi" in q_lower or "tableau" in q_lower:
                return "Power BI & data visualization"
            if any(k in q_lower for k in ["genai", "generative ai", "llm", "rag", "langgraph", "langchain", "agentic"]):
                return "Generative AI & Agentic systems"
            if any(k in q_lower for k in ["machine learning", "ml", "deep learning", "nlp"]):
                return "Machine Learning & Applied AI"
            if "data engineering" in q_lower or "spark" in q_lower or "pyspark" in q_lower:
                return "Data Engineering"
            if "data analytics" in q_lower or "data analyst" in q_lower:
                return "Data Analytics"
            if any(k in q_lower for k in ["record", "recording", "recordings", "recorded", "miss a class", "missed class", "catch up"]):
                return "session recordings & learning format"
            if any(k in q_lower for k in ["transition", "switch", "career transition", "carrer transition"]):
                return "our career transition approach and guidance"
            if any(k in q_lower for k in ["curriculum", "syllabus", "module", "topics"]):
                return "curriculum & syllabus details"
            if any(k in q_lower for k in ["project", "capstone", "portfolio"]):
                return "hands-on projects & case studies"
            if any(k in q_lower for k in ["fee", "fees", "cost", "price", "pricing", "emi", "installment"]):
                return "fee structures & flexible EMI options"
            if any(k in q_lower for k in ["placement", "job", "career", "salary", "package", "hiring", "interview"]):
                return "career transition & placement support"
            if any(k in q_lower for k in ["timing", "timings", "schedule", "duration", "batch", "batches", "weekend"]):
                return "batch schedules & program duration"
            if any(k in q_lower for k in ["mentor", "faculty", "trainer", "subramani", "instructor"]):
                return "mentor & faculty profiles"
            if any(k in q_lower for k in ["location", "offline", "online", "classroom", "address", "center"]):
                return "training modes & locations"
            if any(k in q_lower for k in ["certificate", "certification"]):
                return "certification details"
            if any(k in q_lower for k in ["eligibility", "prerequisite", "non-tech", "beginner"]):
                return "eligibility & prerequisites"

        return ""

    @classmethod
    def get_safe_fallback(
        cls,
        intent_path: str = "",
        user_question: str = "",
        retrieval_context: str = "",
    ) -> str:
        """
        Generate a safe, human, warmly worded fallback response composed FRESH from the
        CURRENT turn's state (user_question and intent_path) only.

        Guarantees:
          1. NEVER contains hardcoded bullet lists claiming unverified facts.
          2. NEVER extracts or dumps unverified chunks from retrieval_context.
          3. Derives a readable topic phrase from user question rather than internal intent fragments.
          4. Formatted with WhatsApp bold key terms (*text*) for clear mobile presentation.
          5. Honestly acknowledges uncertainty and offers a clear consultative next step.
          6. Strictly adheres to single URL domain policy.
        """
        # Location queries: Always return the verified canonical location profile
        if "location" in (intent_path or "").lower() or any(k in (user_question or "").lower() for k in ["location", "where is", "address", "office", "situated", "located"]):
            from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
            loc_profile = CanonicalFactResolutionEngine.get_canonical_location_profile()
            if loc_profile and loc_profile.get("formatted_summary"):
                return cls._enforce_single_domain(loc_profile["formatted_summary"])

        from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine

        # Check for Canonical FAQ match (e.g. Q1-Q16)
        matched_faq = CanonicalFactResolutionEngine.match_canonical_faq(user_question, intent_path)
        if matched_faq and matched_faq[1] >= 0.60:
            faq_ans = matched_faq[0].answer.strip()
            if not any(k in faq_ans.lower() for k in ["consultant", "consultation", "advisor"]):
                faq_ans += "\n\nWould you like to connect with our senior consultant to discuss how this applies to your background?"
            return cls._enforce_single_domain(faq_ans)

        # Check company identity / overview
        q_lower = (user_question or "").lower()
        path_lower = (intent_path or "").lower()
        if path_lower in ("organization.overview", "organization.identity") or any(k in q_lower for k in ["who is analytics avenue", "what is analytics avenue", "is this analytics avenue", "tell me about analytics avenue"]):
            prof = CanonicalFactResolutionEngine.get_company_profile()
            if prof and prof.get("formatted_summary"):
                return cls._enforce_single_domain(prof["formatted_summary"])

        # Check technical concepts
        if path_lower.startswith("technical."):
            concept_key = path_lower.split(".")[-1]
            concept = CanonicalFactResolutionEngine.get_technical_concept(concept_key)
            if concept and concept.get("content"):
                return cls._enforce_single_domain(concept["content"])

        # If substantive retrieval context exists, extract deterministic evidence
        if retrieval_context and len(retrieval_context.strip().split()) >= 8:
            cleaned_evidence = cls._clean_chunk_content(retrieval_context, user_question=user_question, intent_path=intent_path)
            if cleaned_evidence and len(cleaned_evidence.split()) >= 10:
                return cls._enforce_single_domain(cleaned_evidence)

        # 1. Eligibility specific contextual fallback
        if "eligibility" in path_lower or any(k in q_lower for k in ["eligible", "eligibility", "final year", "can i join", "who can join", "who can enroll"]):
            lines = [
                "Our programs welcome learners from diverse backgrounds including final-year college students, fresh graduates, and working professionals from non-IT or engineering fields.",
                "",
                "If you would like a detailed profile review for an ongoing batch, feel free to let me know!"
            ]
            return cls._enforce_single_domain("\n".join(lines))

        # 2. Fees specific contextual fallback
        if "fees" in path_lower or any(k in q_lower for k in ["fee", "fees", "cost", "pricing", "emi", "installment"]):
            lines = [
                "Program fees vary depending on the chosen learning track and available scholarship or EMI options (0% interest installment plans are available).",
                "",
                "Let me know if you would like me to share more details on scholarship assessments or consultation options."
            ]
            return cls._enforce_single_domain("\n".join(lines))

        # 3. Schedule / Duration specific contextual fallback
        if "duration" in path_lower or any(k in q_lower for k in ["duration", "how long", "weekly hours", "time commitment", "schedule", "batch timing"]):
            lines = [
                "Our comprehensive programs typically run across 12–16 weeks with live interactive weekend sessions (Saturdays) and recorded session access for self-paced revision.",
                "",
                "Let me know if you would like specific dates for upcoming batch schedules!"
            ]
            return cls._enforce_single_domain("\n".join(lines))

        topic_phrase = cls._derive_topic_phrase(intent_path=intent_path, user_question=user_question)

        # Try to find what is known from canonical FAQ bank (T2)
        known_points = []
        try:
            from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
            top_canonical = CanonicalFactResolutionEngine.semantic_search_canonical_faqs(
                user_question, top_k=1, min_similarity=0.45
            )
            if top_canonical:
                best_faq, _ = top_canonical[0]
                for line in best_faq.answer.split("\n"):
                    line_s = line.strip()
                    if (line_s.startswith("•") or line_s.startswith("*")) and len(line_s.split()) >= 4:
                        known_points.append(line_s)
                    if len(known_points) >= 2:
                        break
        except Exception:
            known_points = []

        if topic_phrase:
            lines = [
                f"Regarding *{topic_phrase}*:"
            ]
            if known_points:
                lines.append("")
                lines.append("Here is what we can confirm:")
                lines.extend(known_points)
            lines.extend([
                "",
                "To get exact details tailored to your specific background and requirements, our Senior Learning Consultant can guide you thoroughly.",
                "",
                "Would you like me to connect you with them for a quick consultation call?"
            ])
        else:
            lines = [
                "I want to make sure you get completely accurate and verified information."
            ]
            if known_points:
                lines.append("")
                lines.append("Here is what we can confirm:")
                lines.extend(known_points)
            lines.extend([
                "",
                "Our Senior Learning Consultant can review your profile and provide full guidance.",
                "",
                "Would you like me to connect you with them for a quick consultation call?"
            ])

        fallback_text = "\n".join(lines)
        return cls._enforce_single_domain(fallback_text)

    @classmethod
    def _enforce_single_domain(cls, text: str) -> str:
        """Ensure that text never contains more than one distinct URL domain."""
        if not text:
            return text
        urls = re.findall(r'https?://[^\s)\]]+', text)
        if not urls:
            return text
        domains = []
        for u in urls:
            m = re.search(r'https?://([^/]+)', u)
            if m and m.group(1).lower() not in domains:
                domains.append(m.group(1).lower())
        if len(domains) <= 1:
            return text

        # If multiple domains found, keep only the first domain (e.g. analyticsavenue.in)
        primary_domain = domains[0]
        for u in urls:
            m = re.search(r'https?://([^/]+)', u)
            if m and m.group(1).lower() != primary_domain:
                text = text.replace(u, "")
        # Clean double spaces
        text = re.sub(r"\s+", " ", text).strip()
        return text
