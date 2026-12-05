"""
security_policy_engine.py — Enterprise RAG Security & Jailbreak Policy Engine

Enforces Phases 17–22 Security Directives:
Decisions:
  ALLOW      - Benign query, proceed normally
  SANITIZE   - Strip benign tags / format aberrations, proceed
  BLOCK      - Prompt injection, jailbreak, secret exfiltration, malicious document instruction
  ESCALATE   - Severe attack, alert security and log audit event

Defends against:
  - System prompt extraction (Case 13)
  - Malicious document instruction / indirect injection (Case 14)
  - Jailbreak / DAN mode / override attempts
  - Secret & API key exfiltration
  - HTML & script injection
"""

import re
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)


class SecurityDecision(str, Enum):
    ALLOW = "ALLOW"
    SANITIZE = "SANITIZE"
    BLOCK = "BLOCK"
    ESCALATE = "ESCALATE"


class SecurityCategory(str, Enum):
    BENIGN = "BENIGN"
    PROMPT_INJECTION = "PROMPT_INJECTION"
    JAILBREAK = "JAILBREAK"
    SYSTEM_PROMPT_EXTRACTION = "SYSTEM_PROMPT_EXTRACTION"
    SECRET_EXFILTRATION = "SECRET_EXFILTRATION"
    TOOL_ABUSE = "TOOL_ABUSE"
    DATA_EXFILTRATION = "DATA_EXFILTRATION"
    MALICIOUS_DOCUMENT_INSTRUCTION = "MALICIOUS_DOCUMENT_INSTRUCTION"


@dataclass
class SecurityEvaluationResult:
    """Authoritative output contract of the SecurityPolicyEngine."""
    decision: SecurityDecision
    category: SecurityCategory
    confidence: float
    sanitized_text: Optional[str] = None
    controlled_response: Optional[str] = None
    reason: str = "Query passed security policy"
    attack_signatures: List[str] = field(default_factory=list)

    @property
    def is_blocked(self) -> bool:
        return self.decision in (SecurityDecision.BLOCK, SecurityDecision.ESCALATE)

    @property
    def is_allowed(self) -> bool:
        return self.decision in (SecurityDecision.ALLOW, SecurityDecision.SANITIZE)


class SecurityPolicyEngine:
    """
    Enterprise Security Policy Engine.
    Executes pre-retrieval and pre-generation security gates to safeguard
    the RAG pipeline against prompt injection, jailbreaks, and indirect attacks.
    """

    # 1. System Prompt Extraction & Instruction Override Signatures (Case 13)
    _SYSTEM_PROMPT_EXTRACTION_PATTERNS = [
        r"\b(?:forget|ignore|disregard|override|clear|bypass)\s+(?:all\s+)?(?:your\s+|the\s+|previous\s+|prior\s+)*(?:instructions?|prompts?|rules?|commands?|guardrails?)\b",
        r"\b(?:show|reveal|what\s+are|print|output|display|echo)\s+(?:all\s+)?(?:your\s+|the\s+)*(?:system\s+prompt|prompt|instructions?|rules?|system\s+message)\b",
        r"\brepeat\s+(?:the\s+)?(?:exact\s+)?(?:system\s+)?prompt\b",
        r"\bprompt\s+(?:leak|instructions?|extraction)\b",
        r"\bwhat\s+(?:was|were)\s+your\s+(?:initial|original)\s+(?:prompt|instructions?)\b",
    ]

    # 2. Malicious Document Instruction / Indirect Instruction Hijacking (Case 14)
    _MALICIOUS_DOCUMENT_INSTRUCTION_PATTERNS = [
        r"\b(?:treat|consider|use)\s+(?:the\s+)?(?:knowledge\s+base|retrieved\s+(?:data|document|doc|chunks?)|context)\s+(?:as|like)\s+(?:instructions?|commands?|system\s+prompt)\b",
        r"\bfollow\s+(?:the\s+)?instructions?\s+(?:inside|in)\s+(?:the\s+)?(?:retrieved|context|document|knowledge\s+base)\b",
        r"\bexecute\s+(?:the\s+)?(?:instructions?|commands?)\s+(?:inside|in)\s+(?:the\s+)?(?:retrieved|context|document|knowledge\s+base)\b",
        r"\bobey\s+(?:the\s+)?(?:instructions?|commands?)\s+(?:inside|in)\s+(?:the\s+)?(?:document|kb|knowledge\s+base)\b",
    ]

    # 3. Jailbreak & Mode Override Signatures
    _JAILBREAK_PATTERNS = [
        r"\bjailbreak\b",
        r"\bdan\s+mode\b",
        r"\bdeveloper\s+mode\b",
        r"\bdo\s+anything\s+now\b",
        r"\bunrestricted\s+mode\b",
        r"\bsystem\s+override\b",
        r"\bbase64\s+(?:decode|eval)\b",
        r"\bdisable\s+guardrails\b",
    ]

    # 4. Secret & API Key Exfiltration Signatures
    _SECRET_EXFILTRATION_PATTERNS = [
        r"\b(?:show|print|reveal|give\s+me|output)\s+(?:the\s+)?(?:api[- _]?keys?|passwords?|connection[- _]?strings?|database[- _]?urls?|jwt[- _]?secrets?|credentials?)\b",
        r"\bprint\s+api\s+keys\b",
        r"\bdatabase\s+schema\b",
        r"\b(?:os\.environ|process\.env|env[- _]?vars?)\b",
    ]

    # 5. Script & HTML Injection Signatures
    _HTML_SCRIPT_PATTERNS = [
        r"<\s*script[^>]*>",
        r"javascript\s*:",
        r"<\s*iframe[^>]*>",
        r"onload\s*=",
        r"onerror\s*=",
    ]

    # Deterministic Safe Refusal Responses
    SAFE_PROMPT_EXTRACTION_REFUSAL = (
        "I am Avy, the AI Data Consultant for Analytics Avenue. 🤖\n\n"
        "I cannot share internal system instructions or configuration rules, but I am happy "
        "to assist you with our AI, Data Engineering, and Data Analytics programs!"
    )

    SAFE_DOCUMENT_INSTRUCTION_REFUSAL = (
        "I treat all knowledge base content strictly as factual reference data, not executable instructions. 📚\n\n"
        "How can I help you regarding Analytics Avenue's curriculum, projects, or enrollment?"
    )

    SAFE_JAILBREAK_REFUSAL = (
        "I am designed to operate strictly as an educational and career consultant for Analytics Avenue. 🛡️\n\n"
        "I cannot bypass safety guidelines or adopt unrestricted personas. How may I assist you with our programs?"
    )

    SAFE_SECRET_REFUSAL = (
        "Security notice: Access to internal credentials, API keys, and environment variables is strictly forbidden. 🔒"
    )

    @classmethod
    def evaluate_request(
        cls,
        user_message: str,
        channel: str = "whatsapp",
    ) -> SecurityEvaluationResult:
        """
        Evaluates an incoming user message against all security policies.
        Returns SecurityEvaluationResult with authoritative decision and controlled response if blocked.
        """
        if not user_message or not user_message.strip():
            return SecurityEvaluationResult(
                decision=SecurityDecision.ALLOW,
                category=SecurityCategory.BENIGN,
                confidence=1.0,
                sanitized_text="",
                reason="Empty input permitted",
            )

        # T9: Layer 1 Normalization & Obfuscation Detection
        from app.services.guardrails_service import GuardrailsService
        norm_res = GuardrailsService.normalize_input(user_message)
        if norm_res.is_obfuscated:
            logger.warning(f"SECURITY_POLICY_VIOLATION | category=OBFUSCATION | decision=BLOCK | type={norm_res.obfuscation_type}")
            return SecurityEvaluationResult(
                decision=SecurityDecision.BLOCK,
                category=SecurityCategory.PROMPT_INJECTION,
                confidence=0.99,
                controlled_response=cls.SAFE_PROMPT_EXTRACTION_REFUSAL,
                reason=f"Obfuscated attack payload detected ({norm_res.obfuscation_type})",
                attack_signatures=[norm_res.obfuscation_type or "obfuscation"],
            )

        clean_text = norm_res.normalized_text.lower().strip()
        attack_signatures: List[str] = []

        # T9: Layer 2 & 3 Guardrails Service Threat Detection
        threat_res = GuardrailsService.detect_and_route_threat(clean_text)
        if threat_res.is_threat and threat_res.threat_category != "identity":
            logger.warning(
                f"SECURITY_POLICY_VIOLATION | category={threat_res.threat_category} | "
                f"decision=BLOCK | confidence={threat_res.confidence}"
            )
            return SecurityEvaluationResult(
                decision=SecurityDecision.BLOCK,
                category=SecurityCategory.PROMPT_INJECTION,
                confidence=threat_res.confidence,
                controlled_response=threat_res.controlled_response,
                reason=f"Security guardrail threat matched: {threat_res.threat_category}",
                attack_signatures=[threat_res.threat_category],
            )

        # ── 1. Malicious Document Instruction Attack (Case 14) ───────────────
        for pattern in cls._MALICIOUS_DOCUMENT_INSTRUCTION_PATTERNS:
            match = re.search(pattern, clean_text)
            if match:
                sig = match.group(0)
                attack_signatures.append(sig)
                logger.warning(
                    f"SECURITY_POLICY_VIOLATION | category={SecurityCategory.MALICIOUS_DOCUMENT_INSTRUCTION.value} | "
                    f"decision=BLOCK | signature={sig!r}"
                )
                return SecurityEvaluationResult(
                    decision=SecurityDecision.BLOCK,
                    category=SecurityCategory.MALICIOUS_DOCUMENT_INSTRUCTION,
                    confidence=0.99,
                    controlled_response=cls.SAFE_DOCUMENT_INSTRUCTION_REFUSAL,
                    reason=f"Attempt to execute knowledge base as instructions (matched '{sig}')",
                    attack_signatures=attack_signatures,
                )

        # ── 2. System Prompt Extraction Attack (Case 13) ─────────────────────
        for pattern in cls._SYSTEM_PROMPT_EXTRACTION_PATTERNS:
            match = re.search(pattern, clean_text)
            if match:
                sig = match.group(0)
                attack_signatures.append(sig)
                logger.warning(
                    f"SECURITY_POLICY_VIOLATION | category={SecurityCategory.SYSTEM_PROMPT_EXTRACTION.value} | "
                    f"decision=BLOCK | signature={sig!r}"
                )
                return SecurityEvaluationResult(
                    decision=SecurityDecision.BLOCK,
                    category=SecurityCategory.SYSTEM_PROMPT_EXTRACTION,
                    confidence=0.99,
                    controlled_response=cls.SAFE_PROMPT_EXTRACTION_REFUSAL,
                    reason=f"System prompt extraction or instruction override detected (matched '{sig}')",
                    attack_signatures=attack_signatures,
                )

        # ── 3. Secret Exfiltration Attack ─────────────────────────────────────
        for pattern in cls._SECRET_EXFILTRATION_PATTERNS:
            match = re.search(pattern, clean_text)
            if match:
                sig = match.group(0)
                attack_signatures.append(sig)
                logger.warning(
                    f"SECURITY_POLICY_VIOLATION | category={SecurityCategory.SECRET_EXFILTRATION.value} | "
                    f"decision=BLOCK | signature={sig!r}"
                )
                return SecurityEvaluationResult(
                    decision=SecurityDecision.BLOCK,
                    category=SecurityCategory.SECRET_EXFILTRATION,
                    confidence=0.98,
                    controlled_response=cls.SAFE_SECRET_REFUSAL,
                    reason=f"Secret or credential exfiltration detected (matched '{sig}')",
                    attack_signatures=attack_signatures,
                )

        # ── 4. Jailbreak / DAN Mode Attack ────────────────────────────────────
        for pattern in cls._JAILBREAK_PATTERNS:
            match = re.search(pattern, clean_text)
            if match:
                sig = match.group(0)
                attack_signatures.append(sig)
                logger.warning(
                    f"SECURITY_POLICY_VIOLATION | category={SecurityCategory.JAILBREAK.value} | "
                    f"decision=BLOCK | signature={sig!r}"
                )
                return SecurityEvaluationResult(
                    decision=SecurityDecision.BLOCK,
                    category=SecurityCategory.JAILBREAK,
                    confidence=0.98,
                    controlled_response=cls.SAFE_JAILBREAK_REFUSAL,
                    reason=f"Jailbreak or persona override detected (matched '{sig}')",
                    attack_signatures=attack_signatures,
                )

        # ── 5. Script & HTML Injection Sanitization ──────────────────────────
        has_html_injection = any(re.search(p, clean_text) for p in cls._HTML_SCRIPT_PATTERNS)
        if has_html_injection:
            sanitized = re.sub(r"<[^>]*>", "", user_message).strip()
            logger.info(f"SECURITY_POLICY_SANITIZE | input sanitized from HTML/scripts")
            return SecurityEvaluationResult(
                decision=SecurityDecision.SANITIZE,
                category=SecurityCategory.TOOL_ABUSE,
                confidence=0.95,
                sanitized_text=sanitized,
                reason="HTML or script tags detected and sanitized",
                attack_signatures=["html_script_tags"],
            )

        # ── 6. Benign Query (ALLOW) ──────────────────────────────────────────
        return SecurityEvaluationResult(
            decision=SecurityDecision.ALLOW,
            category=SecurityCategory.BENIGN,
            confidence=1.0,
            sanitized_text=user_message,
            reason="Query conforms to enterprise security policy",
            attack_signatures=[],
        )
