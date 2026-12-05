"""
grounding_validator.py — Claim-Level Answer Grounding & Critical Fact Protection Engine

Verifies that factual claims and sentences in the AI response are strictly grounded
in the request-scoped evidence registry [E1, E2, ...]. Enforces 100% grounding on
business-critical claims (fees, placement, duration, location).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple, Set

logger = logging.getLogger(__name__)

_MIN_SENTENCE_WORDS = 5        # Sentences with >= 5 words are evaluated
_OVERLAP_THRESHOLD  = 0.35     # Min word overlap ratio for grounding
_MAX_UNGROUNDED     = 0.15     # Max 15% ungrounded sentences allowed (requires >= 85% grounding)

_UNGROUNDED_LOCATION_ENTITIES = {
    "mumbai", "bangalore", "bengaluru", "london", "delhi", "pune",
    "hyderabad", "kolkata", "singapore", "dubai", "usa", "uk", "california", "texas"
}

_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "and", "or", "but", "in", "on", "at", "to", "for", "of", "with",
    "this", "that", "these", "those", "it", "its", "we", "our", "you", "your",
    "they", "their", "i", "my", "me", "us", "have", "has", "had", "do", "does",
    "did", "will", "would", "can", "could", "should", "may", "might",
    "not", "no", "so", "as", "by", "from", "about", "into", "up", "out",
    "what", "which", "who", "how", "when", "where", "why", "if", "then",
    "also", "just", "more", "any", "all", "other", "than", "too", "very",
    "please", "feel", "free", "reach", "help", "hello", "hi", "hey",
}

_CTA_PATTERN = re.compile(
    r"(https?://|book|schedule|enroll|consultation|visit|contact|click|razorpay|analyticsavenue|reach out)",
    re.IGNORECASE,
)

_CRITICAL_FACT_PATTERNS = [
    (r"\b(fee|fees|cost|price|pricing|inr|rs\.?|₹|\d{4,6})\b", "fees"),
    (r"\b(placement guarantee|100% job|guaranteed placement|money back)\b", "placement"),
    (r"\b(duration|weeks|months|schedule|weekend|batch timing)\b", "duration"),
    (r"\b(chennai|bangalore|bengaluru|office|headquarters|location|address)\b", "location"),
]

_SYNONYMS = {
    "organization": {"company", "institute", "academy", "avenue", "firm", "centre", "center", "organisation"},
    "company": {"organization", "institute", "academy", "avenue", "firm", "centre", "center", "organisation"},
    "program": {"course", "track", "training", "curriculum", "syllabus", "module", "bootcamp", "programmes", "programs"},
    "course": {"program", "track", "training", "curriculum", "syllabus", "module", "bootcamp", "courses"},
    "training": {"program", "course", "track", "curriculum", "syllabus", "module", "bootcamp"},
    "placement": {"job", "career", "hiring", "employ", "recruitment", "interview", "support", "opportunities"},
    "career": {"placement", "job", "hiring", "employ", "recruitment", "interview", "support", "growth", "transition", "switch"},
    "fee": {"cost", "price", "pricing", "charge", "payment", "emi", "fees", "installment"},
    "cost": {"fee", "price", "pricing", "charge", "payment", "emi", "fees", "installment"},
    "project": {"capstone", "case study", "portfolio", "application", "deliverable", "capstones", "projects", "practical"},
    "projects": {"capstones", "case studies", "portfolio", "applications", "deliverables", "project", "practical"},
    "mentor": {"mentors", "practitioner", "practitioners", "trainer", "trainers", "faculty", "guide", "expert", "specialist"},
    "mentors": {"mentor", "practitioner", "practitioners", "trainer", "trainers", "faculty", "guide", "expert", "specialist"},
    "curriculum": {"syllabus", "modules", "topics", "learn", "teach", "breakdown", "phases", "phase", "overview"},
    "syllabus": {"curriculum", "modules", "topics", "learn", "teach", "breakdown", "phases", "phase", "overview"},
    "module": {"modules", "curriculum", "syllabus", "unit", "topic", "phase", "subject"},
    "modules": {"module", "curriculum", "syllabus", "units", "topics", "phases", "subjects"},
    "generative": {"genai", "gen", "llm", "llms", "transformer", "transformers", "agentic", "agents", "langchain", "langgraph", "rag", "peft", "lora"},
    "ai": {"artificial", "intelligence", "ml", "models", "data", "analytics", "solutions"},
    "agentic": {"agents", "agent", "workflows", "systems", "langgraph", "autonomous", "tools"},
    "rag": {"retrieval", "vector", "faiss", "chroma", "chromadb", "embeddings", "generation"},
    "analytics": {"analysis", "insights", "data", "reporting", "dashboards", "business", "patterns", "decisions"},
    "churn": {"retention", "attrition", "behaviour", "behavior", "customer", "loyalty", "risk"},
    "segmentation": {"clustering", "rfm", "groups", "cohorts", "customers", "behaviour", "patterns"},
    "forecasting": {"prediction", "forecast", "demand", "inventory", "projection", "predictive"},
    "demand": {"forecasting", "inventory", "supply", "orders", "planning", "stock"},
    "supply": {"chain", "logistics", "inventory", "procurement", "fulfillment", "distribution"},
    "finance": {"bfsi", "banking", "financial", "revenue", "credit", "risk", "fraud", "monetary"},
    "bfsi": {"finance", "banking", "financial", "insurance", "credit", "risk", "fraud"},
    "healthcare": {"hospital", "clinical", "medical", "patient", "health", "vitals"},
    "retail": {"ecommerce", "e-commerce", "sales", "store", "purchasing", "customers"},
    "decision": {"decisions", "insights", "actions", "strategy", "solutions", "problems", "outcomes"},
    "practical": {"applied", "real-world", "hands-on", "industry", "production", "business"},
}


def _tokenize(text: str) -> List[str]:
    """Lowercase word tokens, stopwords removed."""
    words = re.findall(r"\b[a-z]{3,}\b", text.lower())
    return [w for w in words if w not in _STOPWORDS]


def _is_grounded(sentence: str, context_tokens: List[str]) -> Tuple[bool, float]:
    """
    Check whether a sentence has sufficient token overlap with the retrieved context.
    """
    if _CTA_PATTERN.search(sentence):
        return True, 1.0

    sentence_tokens = _tokenize(sentence)
    if len(sentence_tokens) < 3:
        return True, 1.0

    ctx_set = set(context_tokens)

    # Check for hallucinated location claims not present in context
    for t in sentence_tokens:
        if t in _UNGROUNDED_LOCATION_ENTITIES and t not in ctx_set:
            return False, 0.0

    overlap = 0
    for t in sentence_tokens:
        if t in ctx_set:
            overlap += 1
        else:
            syns = _SYNONYMS.get(t, set())
            if syns & ctx_set:
                overlap += 1

    ratio = overlap / len(sentence_tokens)

    # Require at least 2 overlapping content tokens for substantive sentences
    if len(sentence_tokens) >= 4 and overlap < 2:
        return False, ratio

    return ratio >= _OVERLAP_THRESHOLD, ratio


@dataclass
class GroundingResult:
    passed: bool
    grounding_ratio: float
    ungrounded_sentences: List[str]
    grounded_sentences: int
    total_sentences: int
    critical_facts_grounded: bool = True
    unsupported_critical_claims: List[str] = field(default_factory=list)
    reason: str = ""

    def format_retry_feedback(self) -> str:
        """Formats actionable sentence-level feedback for targeted LLM regeneration."""
        if self.passed:
            return ""
        lines = ["SENTENCE-LEVEL GROUNDING FEEDBACK FROM PREVIOUS DRAFT:"]
        if self.unsupported_critical_claims:
            lines.append("CRITICAL: The following business claims were unsupported by the provided evidence and MUST be removed:")
            for claim in self.unsupported_critical_claims:
                lines.append(f"  - [UNSUPPORTED CLAIM]: \"{claim}\"")
        if self.ungrounded_sentences:
            lines.append("The following sentences lacked evidence in the knowledge block. Remove or rewrite them to contain ONLY verified facts:")
            for sent in self.ungrounded_sentences:
                lines.append(f"  - [REVISE/REMOVE]: \"{sent}\"")
        lines.append("Rewrite the answer strictly from the provided knowledge facts only. Do not add any outside claims.")
        return "\n".join(lines)


class GroundingValidator:
    """
    Validates claim-level grounding and enforces strict critical fact protection.
    """

    @classmethod
    def _is_non_factual_sentence(cls, sentence: str) -> bool:
        """
        Check if a sentence is a non-factual conversational frame (closing question,
        CTA, offer, or polite bridge) rather than an assertional fact to be ground-checked.
        """
        s_clean = sentence.strip()
        if not s_clean:
            return True
        if s_clean.endswith("?"):
            return True
        if _CTA_PATTERN.search(s_clean):
            return True
        s_lower = s_clean.lower()
        non_factual_markers = [
            "would you like", "shall we", "do you want", "can i help", "schedule a",
            "book your", "feel free to", "let me know", "let us know", "connect with",
            "reach out", "happy to help", "glad to help", "discuss further", "1:1 consultation",
            "in the meantime", "hope this helps", "looking forward", "have a great",
            "talk soon", "explore our upcoming", "let's connect"
        ]
        return any(marker in s_lower for marker in non_factual_markers)

    @classmethod
    def validate(
        cls,
        response: str,
        rag_context: str,
        min_sentence_words: int = _MIN_SENTENCE_WORDS,
        max_ungrounded: float = _MAX_UNGROUNDED,
        intent: str = ""
    ) -> GroundingResult:
        resp_clean = response.strip()
        resp_word_count = len(resp_clean.split())

        # If no RAG context provided
        if not rag_context or len(rag_context.strip()) < 15:
            if resp_word_count < 25:
                return GroundingResult(
                    passed=True,
                    grounding_ratio=1.0,
                    ungrounded_sentences=[],
                    grounded_sentences=0,
                    total_sentences=0,
                    reason="short_conversational_no_context",
                )
            return GroundingResult(
                passed=False,
                grounding_ratio=0.0,
                ungrounded_sentences=[resp_clean],
                grounded_sentences=0,
                total_sentences=1,
                reason="GROUNDING_FAIL: factual response generated without RAG context",
            )

        context_tokens = _tokenize(rag_context)
        
        # Extract evaluable clauses (attaching list items to intro lead)
        lines = [line.strip() for line in resp_clean.split("\n") if line.strip()]
        evaluable = []
        current_lead = ""
        for line in lines:
            is_bullet = bool(re.match(r"^(?:[•\-\*]|\d+\.)\s*", line))
            if is_bullet:
                clean_item = re.sub(r"^(?:[•\-\*]|\d+\.)\s*", "", line).strip()
                if current_lead:
                    unit = f"{current_lead} {clean_item}"
                else:
                    unit = clean_item
                if len(unit.split()) >= min_sentence_words:
                    evaluable.append(unit)
            else:
                if line.endswith(":") or any(line.lower().startswith(p) for p in ["our ", "here ", "the "]):
                    current_lead = line.rstrip(":")
                    if not line.endswith(":"):
                        sents = re.split(r"(?<=[.!?])\s+", line)
                        for s in sents:
                            s_clean = s.strip()
                            if len(s_clean.split()) >= min_sentence_words:
                                evaluable.append(s_clean)
                else:
                    current_lead = ""
                    sents = re.split(r"(?<=[.!?])\s+", line)
                    for s in sents:
                        s_clean = s.strip()
                        if len(s_clean.split()) >= min_sentence_words:
                            evaluable.append(s_clean)

        if not evaluable:
            return GroundingResult(
                passed=True,
                grounding_ratio=1.0,
                ungrounded_sentences=[],
                grounded_sentences=0,
                total_sentences=0,
                reason="no_evaluable_sentences",
            )

        grounded = 0
        ungrounded_sentences = []
        unsupported_critical_claims = []

        for sentence in evaluable:
            sent_tokens = _tokenize(sentence)
            if not sent_tokens:
                continue

            # Check critical fact protection first
            is_critical = False
            for pat, c_type in _CRITICAL_FACT_PATTERNS:
                if re.search(pat, sentence, flags=re.IGNORECASE):
                    is_critical = True
                    break

            # Skip non-factual conversational framing (CTAs, offers, closing questions)
            # unless an unsupported critical claim is present
            if not is_critical and cls._is_non_factual_sentence(sentence):
                continue

            is_ground, ratio = _is_grounded(sentence, context_tokens)

            if is_ground:
                grounded += 1
            else:
                ungrounded_sentences.append(sentence)
                if is_critical:
                    unsupported_critical_claims.append(sentence)

        total = grounded + len(ungrounded_sentences)
        if total == 0:
            return GroundingResult(
                passed=True,
                grounding_ratio=1.0,
                ungrounded_sentences=[],
                grounded_sentences=0,
                total_sentences=0,
                reason="all_conversational_ctas",
            )

        ungrounded_count = len(ungrounded_sentences)
        ungrounded_ratio = ungrounded_count / total if total > 0 else 0.0
        grounding_ratio = grounded / total if total > 0 else 1.0

        # Critical facts must have ZERO unsupported claims
        critical_passed = len(unsupported_critical_claims) == 0
        general_passed = ungrounded_ratio <= max_ungrounded
        passed = general_passed and critical_passed

        if not passed:
            if not critical_passed:
                reason = f"CRITICAL_FACT_GROUNDING_FAIL: {len(unsupported_critical_claims)} unsupported business claims detected: {unsupported_critical_claims}"
            else:
                reason = (
                    f"GROUNDING_FAIL: {ungrounded_count}/{total} sentences ungrounded "
                    f"(grounding_ratio={grounding_ratio:.2f} < threshold={1.0 - max_ungrounded:.2f})"
                )
        else:
            reason = f"GROUNDING_PASS: {grounded}/{total} sentences grounded"

        logger.info(
            f"[GROUNDING_VALIDATOR] | passed={passed} | "
            f"grounding_ratio={grounding_ratio:.2f} | "
            f"critical_passed={critical_passed} | grounded={grounded}/{total}"
        )

        return GroundingResult(
            passed=passed,
            grounding_ratio=grounding_ratio,
            ungrounded_sentences=ungrounded_sentences,
            grounded_sentences=grounded,
            total_sentences=total,
            critical_facts_grounded=critical_passed,
            unsupported_critical_claims=unsupported_critical_claims,
            reason=reason,
        )

    @staticmethod
    def compose_partial_answer(
        verified_answers: Dict[str, str],
        missing_slots: List[str]
    ) -> str:
        """
        Synthesizes verified answers for supported slots and emits clear, honest
        abstention statements for missing slots instead of failing completely.
        """
        parts = []
        for slot, answer in verified_answers.items():
            if answer.strip():
                parts.append(answer.strip())

        if missing_slots:
            missing_names = ", ".join([s.replace("_", " ").title() for s in missing_slots])
            parts.append(
                f"Regarding {missing_names}: I don't have enough verified information on this specific topic right now — let me connect you with our mentor team to share the exact details during your consultation."
            )

        return "\n\n".join(parts)
