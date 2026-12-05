"""
faq_engine.py — Analytics Avenue Avy FAQ & Intent Engine

Rules Implemented
-----------------
  Rule 7  : Domain guardrails — detect off-topic questions and redirect.
  Rule 9  : Human handoff triggers — detect escalation-required topics.
  Rule 11 : Mode A (FAQ/deterministic) vs Mode B (LLM/conversational).
  Rule 12 : Token optimization — serve cached FAQ answers before calling LLM.

Architecture
------------
  FAQEngine.classify(message) → MatchResult

  MatchResult has four states:
    1. FAQ_HIT      — deterministic answer found, do NOT call LLM.
    2. HANDOFF      — escalate to human consultant, do NOT call LLM.
    3. OUT_OF_SCOPE — politely redirect, do NOT call LLM.
    4. LLM_NEEDED   — no match, proceed to LLM (Mode B — conversational).

Design
------
  Matching is keyword + pattern based (no embedding, no ML).
  Ordered from most-specific to least-specific to avoid false positives.
  All matching is case-insensitive, strip-normalized.

  Intent keywords from the Avy system prompt are mapped here:
    YES, SEND, RESERVE, BOOK, ENROLL, SCHOLARSHIP, CONSULT, DETAILS, HELP

Cost Impact
-----------
  Target: 70%+ reduction in Groq API calls.
  FAQ hits and handoffs are handled without any LLM invocation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple

from app.services.knowledge_base import get_knowledge_provider


# ─────────────────────────────────────────────────────────────────────────────
# Match result types
# ─────────────────────────────────────────────────────────────────────────────

class MatchMode(str, Enum):
    FAQ_HIT      = "FAQ_HIT"       # Return deterministic answer — no LLM
    HANDOFF      = "HANDOFF"       # Escalate to human consultant — no LLM
    OUT_OF_SCOPE = "OUT_OF_SCOPE"  # Politely redirect — no LLM
    LLM_NEEDED   = "LLM_NEEDED"   # No match — call Groq (Mode B)


@dataclass
class MatchResult:
    mode: MatchMode
    answer: Optional[str] = None     # Pre-built response (FAQ_HIT / HANDOFF / OUT_OF_SCOPE)
    intent_key: Optional[str] = None # For logging / stage tracking
    stage: Optional[str] = None      # Conversation stage to set in DB
    score: float = 0.0               # Match confidence 0.0–1.0
    is_exact: bool = False           # True only for unambiguous exact FAQ matches


# ─────────────────────────────────────────────────────────────────────────────
# Pattern definitions
# ─────────────────────────────────────────────────────────────────────────────

# HANDOFF triggers (Rule 9) — these MUST be checked before FAQ matching
# These require a live human consultant — do NOT call LLM
_HANDOFF_PATTERNS: List[Tuple[str, str]] = [
    # Discount negotiation — consultant handles (EMI/installment covered by canonical fee policy)
    (r"\b(discount|concession|bargain|fee reduction|price drop|negotiat(e|ion))\b", "discount"),
    # Corporate / enterprise training
    (r"\bcorporate\b|\benterprise\b|\bcompany training\b|\bteam training\b", "corporate"),
    # Partnership / affiliation
    (r"\bpartnership\b|\bcollaboration\b|\baffili(ate|ation)\b", "partnership"),
    # Complaint / fraud / scam
    (r"\bcomplaint\b|\bpoor service\b|\bdissatisfied\b|\bfraud\b|\bscam\b|\bfake\b", "complaint"),
    # Refund / cancellation
    (r"\brefund\b|\bmoney back\b|\bcancell?ation\b", "refund"),
    # Custom training
    (r"\bcustom (course|curriculum|program|training)\b|\btailored\b", "custom_training"),
    # Explicit human request
    (r"\bcall ?back\b|\bspeak to (someone|person|human|agent|counselor|counsellor)\b|\btalk to (a )?human\b", "callback"),
    # HELP keyword (Avy system prompt — routes to human)
    (r"^HELP$", "help_keyword"),
]

_HANDOFF_RESPONSE = (
    "Our consultant will be happy to help you with this personally! 🤝\n\n"
    "A senior consultant from Analytics Avenue will reach out to you directly shortly."
)

# OUT-OF-SCOPE triggers (Rule 7) — checked after handoff, before FAQ
_OUT_OF_SCOPE_PATTERNS: List[str] = [
    r"\b(politic(s|al)|election|government|party|BJP|Congress|Modi)\b",
    r"\b(religion|hindu|muslim|christian|god|prayer|temple|mosque|church)\b",
    r"\b(prescribe|prescription|symptoms?|dosage|cure|treatment\s+for|medical\s+advice|diagnose\s+me)\b",
    r"\b(legal|lawyer|court|lawsuit|attorney|case|verdict|judge)\b",
    r"\b(stock(s)?|share market|trading|forex|crypto|bitcoin|nifty|sensex|invest)\b",
    r"\b(recipe|cook(ing)?|food|restaurant)\b",
    r"\b(cricket|football|IPL|sports|match|score)\b",
    r"\b(movie|film|actor|actress|bollywood|netflix|series)\b",
    r"\b(joke|meme|funny)\b",
    r"\b(weather|forecast|rain|temperature)\b",
    r"\bwrite (me |this )?(an? )?(email|essay|letter|code|script|program)\b",
    r"\b(translate|translation)\b",
    r"\b(dating|relationship|girlfriend|boyfriend|marriage)\b",
]

_OUT_OF_SCOPE_RESPONSE = (
    "That's a little outside what I can help with here. 😊\n\n"
    "I'm specifically here to assist with Analytics Avenue's *AI & Data programmes* "
    "and *enterprise solutions*.\n\n"
    "Is there anything I can help you with on those topics?\n"
    "👉 https://analyticsavenue.in"
)

# STRICT FAQ patterns — only exact/unambiguous questions (immediate FAQ return)
# Broad patterns removed to prevent RAG bypass for complex queries like
# "What additional skills will I learn?" or "Can I transition to GenAI?"
_EXACT_FAQ_PATTERNS: List[Tuple[str, str, str, float]] = [

    # Fee / pricing — exact phrasing only
    (r"^(what (are |is )?(the )?)?fee[s]?\??$", "fees", "course_inquiry", 0.98),
    (r"^(how much (does it|is it|are they|do(es)? the course))?\??$", "fees", "course_inquiry", 0.97),
    (r"^\b(course )?fee[s]?\b$", "fees", "course_inquiry", 0.96),
    (r"^\b(pric(e|ing)|cost|tuition)\??$", "fees", "course_inquiry", 0.96),

    # ── Avy system prompt keyword triggers (exact standalone keywords) ────────
    (r"^SEND$|^send$", "send_curriculum", "course_inquiry", 0.99),
    (r"^DETAILS$|^details$", "details_request", "course_inquiry", 0.99),
    (r"^SCHOLARSHIP$|^scholarship$", "scholarship", "interested", 0.98),
    (r"^HELP$|^help$|^help me$", "help", "interested", 0.98),
    (r"^YES$|^yes$", "yes_interested", "interested", 0.98),
    (r"^RESERVE$|^reserve$", "book_consultation", "course_inquiry", 0.98),
    (r"^BOOK$|^book$", "book_consultation", "course_inquiry", 0.98),
    (r"^ENROLL$|^enroll$", "enroll_now", "course_inquiry", 0.98),
    (r"^CONSULT$|^consult$", "consult", "course_inquiry", 0.98),

    # ── Objection / status handling (exact phrases) ──────────────────────────
    (r"^\bnot interested\b[\s!.]*$", "not_interested", "closed", 0.97),
    (r"^\bno thanks?\b[\s!.]*$", "not_interested", "closed", 0.97),

    # ── Greetings (standalone) ───────────────────────────────────────────────
    (r"^(hi|hello|hey|good (morning|afternoon|evening|night)|namaste|hii+|helo|hai)[\s!.]*$", "greeting", "interested", 0.98),

    # ── Explicit send curriculum request ─────────────────────────────────────
    (r"^send (me |us )?(the )?(curriculum|brochure|syllabus|details)[\s!.?]*$", "send_curriculum", "course_inquiry", 0.97),

    # ── About company (exact questions) ──────────────────────────────────────
    (r"^who is analytics avenue[\s!.?]*$", "who_is_aa", "interested", 0.97),
    (r"^what is analytics avenue[\s!.?]*$", "who_is_aa", "interested", 0.97),
    (r"^tell me about analytics avenue[\s!.?]*$", "who_is_aa", "interested", 0.97),

    # ── Contact (explicit) ───────────────────────────────────────────────────
    (r"^(how (can|do) i )?contact (you|us)[\s!.?]*$", "contact", "interested", 0.96),
]

# Legacy broad patterns kept for logging/planner reference only — NOT for immediate FAQ return
_FAQ_PATTERNS: List[Tuple[str, str, str]] = [
    (r"\bsend (me |us )?(the )?(curriculum|details|brochure|syllabus|info)\b", "send_curriculum", "course_inquiry"),
    (r"^what (courses?|programs?) (do you|are) (offer|available)", "courses_list", "interested"),
]


# ─────────────────────────────────────────────────────────────────────────────
# FAQ Engine
# ─────────────────────────────────────────────────────────────────────────────

class FAQEngine:
    """
    Keyword + pattern FAQ matcher for the Analytics Avenue Avy AI Data Consultant.

    Call ``classify(message)`` for every incoming message BEFORE calling the LLM.
    If the result is not ``LLM_NEEDED``, use the answer directly.
    """

    def __init__(self) -> None:
        self._kp = get_knowledge_provider()
        # Pre-compile all regex patterns for performance
        self._handoff_re: List[Tuple[re.Pattern, str]] = [
            (re.compile(p, re.IGNORECASE), key) for p, key in _HANDOFF_PATTERNS
        ]
        self._oos_re: List[re.Pattern] = [
            re.compile(p, re.IGNORECASE) for p in _OUT_OF_SCOPE_PATTERNS
        ]
        self._exact_faq_re: List[Tuple[re.Pattern, str, str, float]] = [
            (re.compile(p, re.IGNORECASE), key, stage, score)
            for p, key, stage, score in _EXACT_FAQ_PATTERNS
        ]
        self._faq_re: List[Tuple[re.Pattern, str, str]] = [
            (re.compile(p, re.IGNORECASE), key, stage) for p, key, stage in _FAQ_PATTERNS
        ]

    def classify(self, message: str) -> MatchResult:
        """
        Classify an incoming message.

        Returns a MatchResult indicating whether to:
          - Return a deterministic FAQ answer (FAQ_HIT)
          - Escalate to a human consultant (HANDOFF)
          - Politely redirect (OUT_OF_SCOPE)
          - Call the LLM (LLM_NEEDED)
        """
        text = message.strip()

        # 1 — Handoff check (Rule 9) — highest priority
        for pattern, intent_key in self._handoff_re:
            if pattern.search(text):
                return MatchResult(
                    mode=MatchMode.HANDOFF,
                    answer=_HANDOFF_RESPONSE,
                    intent_key=intent_key,
                    stage="handoff_requested",
                )

        # 2 — Out-of-scope check (Rule 7)
        is_relevant_inquiry = any(k in text.lower() for k in [
            "data", "analytics", "analysis", "ai", "machine learning", "ml", "course",
            "program", "project", "curriculum", "python", "sql", "power bi", "learn", "study"
        ])
        if not is_relevant_inquiry:
            for pattern in self._oos_re:
                if pattern.search(text):
                    return MatchResult(
                        mode=MatchMode.OUT_OF_SCOPE,
                        answer=_OUT_OF_SCOPE_RESPONSE,
                        intent_key="out_of_scope",
                    )

        # 3 — Exact FAQ matching (strict — only unambiguous questions)
        for pattern, intent_key, stage, score in self._exact_faq_re:
            if pattern.search(text):
                answer = self._kp.get_faq_answer(intent_key)
                if answer:
                    return MatchResult(
                        mode=MatchMode.FAQ_HIT,
                        answer=answer,
                        intent_key=intent_key,
                        stage=stage,
                        score=score,
                        is_exact=True,
                    )

        # 4 — No exact match — defer to RAG + LLM (Mode B — conversational)
        return MatchResult(mode=MatchMode.LLM_NEEDED, score=0.0, is_exact=False)

    def is_handoff_trigger(self, message: str) -> bool:
        """Quick boolean check — True if message should escalate to human."""
        for pattern, _ in self._handoff_re:
            if pattern.search(message):
                return True
        return False

    def is_out_of_scope(self, message: str) -> bool:
        """Quick boolean check — True if message is outside admissions domain."""
        for pattern in self._oos_re:
            if pattern.search(message):
                return True
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Singleton accessor
# ─────────────────────────────────────────────────────────────────────────────

_engine: Optional[FAQEngine] = None


def get_faq_engine() -> FAQEngine:
    """Return the global FAQEngine singleton."""
    global _engine
    if _engine is None:
        _engine = FAQEngine()
    return _engine
