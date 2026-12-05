"""
conversation_policy.py — Production Conversation Stage Policy Engine

Implements:
  - 7 conversation stages (discovery → learning → interest → comparison
    → decision → consultation → enrollment)
  - Per-stage reply style guidelines
  - Per-stage adaptive word count target
  - Per-stage CTA decision (none | soft | consultation | website)
  - Conversation stage progression logic

The ConversationPolicy is separate from ConversationStateMachine.
The StateMachine owns DB state (NEW | GREETING_SENT | ...).
The Policy owns conversational behavior (what tone / length / CTA to use).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


# ─── Conversation Stages ───────────────────────────────────────────────────────

class ConvStage(str, Enum):
    DISCOVERY    = "discovery"      # First contact — who is this?
    LEARNING     = "learning"       # Exploring what we offer
    INTEREST     = "interest"       # Showing genuine interest
    COMPARISON   = "comparison"     # Evaluating against alternatives
    DECISION     = "decision"       # Almost decided, need last push
    CONSULTATION = "consultation"   # Booked / scheduling consultation
    CONSULTATION_REQUESTED = "consultation_requested" # Requested consultation / callback
    ENROLLMENT   = "enrollment"     # Enrolled / payment stage


ConversationStage = ConvStage


class StageValidationError(Exception):
    """Exception raised when a stage cannot be normalized or is invalid."""
    def __init__(self, message: str, invalid_stage: Any) -> None:
        super().__init__(message)
        self.invalid_stage = invalid_stage


class StageNormalizer:
    """
    StageNormalizer: Converts every external stage representation
    into one canonical internal representation (ConvStage).
    """
    @staticmethod
    def normalize(stage: Any) -> ConvStage:
        if isinstance(stage, ConvStage):
            return stage
            
        if not stage:
            return ConvStage.DISCOVERY
            
        s = str(stage).strip()
        # Direct check on lowercase values
        s_lower = s.lower()
        if s_lower in ConvStage._value2member_map_:
            return ConvStage(s_lower)
            
        s_upper = s.upper()
        # Mappings of all external/older stages AND DB lifecycle state values.
        # Note: lead.conversation_state holds lifecycle values (ACTIVE_CONVERSATION etc.)
        # which are DISTINCT from conversation_stage, but the conversation_manager node
        # currently reads conversation_state and normalizes it into a conversation_stage.
        mapping = {
            # ── Discovery / New Lead ────────────────────────────────────────────
            "NEW_LEAD": ConvStage.DISCOVERY,
            "NEW": ConvStage.DISCOVERY,
            "GREETING": ConvStage.DISCOVERY,
            "GREETING_SENT": ConvStage.DISCOVERY,
            "DISCOVERY": ConvStage.DISCOVERY,
            # DB lifecycle: active conversation maps to discovery by default; the intent
            # classification node will advance the stage from there based on message content.
            "ACTIVE_CONVERSATION": ConvStage.DISCOVERY,
            "WAITING_FOR_REPLY": ConvStage.DISCOVERY,

            # ── Learning / Qualification ────────────────────────────────────────
            "QUALIFICATION": ConvStage.LEARNING,
            "INFORMATION": ConvStage.LEARNING,
            "INFORMATION_REQUEST": ConvStage.LEARNING,
            "LEARNING": ConvStage.LEARNING,

            # ── Interest / Course Selection ─────────────────────────────────────
            "INTEREST": ConvStage.INTEREST,
            "COURSE_DISCUSSION": ConvStage.INTEREST,
            "CAREER_DISCUSSION": ConvStage.INTEREST,
            "CURRICULUM": ConvStage.INTEREST,
            "PROJECTS": ConvStage.INTEREST,
            "CERTIFICATIONS": ConvStage.INTEREST,
            # Legacy & historical LangGraph checkpoint tolerance during migration window
            "CURRICULUM_PHASE_1": ConvStage.INTEREST,
            "CURRICULUM_PHASE_2": ConvStage.INTEREST,
            "CURRICULUM_PHASE_3": ConvStage.INTEREST,
            "CURRICULUM_PHASE1": ConvStage.INTEREST,
            "CURRICULUM_PHASE2": ConvStage.INTEREST,
            "CURRICULUM_PHASE3": ConvStage.INTEREST,
            "PROGRAM_SYNTHESIS": ConvStage.INTEREST,
            "MENTOR_DISCUSSION": ConvStage.INTEREST,
            "PROJECT_DISCUSSION": ConvStage.INTEREST,

            # ── Comparison / Fees ───────────────────────────────────────────────
            "COMPARISON": ConvStage.COMPARISON,
            "COURSE_SELECTION": ConvStage.COMPARISON,
            "FEES": ConvStage.COMPARISON,
            "FEE_DISCUSSION": ConvStage.COMPARISON,
            "PLACEMENT": ConvStage.COMPARISON,

            # ── Decision / Closing / Follow Up ──────────────────────────────────
            "DECISION": ConvStage.DECISION,
            "CLOSING": ConvStage.DECISION,
            "FOLLOW_UP": ConvStage.DECISION,
            "FOLLOWUP": ConvStage.DECISION,
            "OBJECTION_HANDLING": ConvStage.DECISION,
            # DB lifecycle: idle/closed/paused leads restart from discovery
            "IDLE": ConvStage.DISCOVERY,
            "CLOSED": ConvStage.DISCOVERY,
            "PAUSED": ConvStage.DISCOVERY,

            # ── Consultation / Consultation Requested ───────────────────────────
            "CONSULTATION": ConvStage.CONSULTATION,
            "CONSULTATION_BOOKING": ConvStage.CONSULTATION,
            "CONSULTATION_REQUESTED": ConvStage.CONSULTATION_REQUESTED,

            # ── Enrollment / Payment ────────────────────────────────────────────
            "ENROLLMENT": ConvStage.ENROLLMENT,
            "PAYMENT": ConvStage.ENROLLMENT,
            "ENROLLED": ConvStage.ENROLLMENT,
            "COMPLETED": ConvStage.ENROLLMENT,

            # ── Handoff (map to consultation_requested: human is managing) ───────
            "HANDOFF_ACTIVE": ConvStage.CONSULTATION_REQUESTED,
            "HANDOFF": ConvStage.CONSULTATION_REQUESTED,
        }
        
        if s_upper in mapping:
            # Structured logging for normalization
            logger.info(f"[ENUM_NORMALIZATION] raw={stage} -> normalized={mapping[s_upper].value}")
            return mapping[s_upper]
            
        raise StageValidationError(f"Invalid conversation stage: {stage}", stage)


# ─── CTA Types ─────────────────────────────────────────────────────────────────

class CTAType(str, Enum):
    NONE         = "none"           # Greeting, simple answers — no CTA
    SOFT         = "soft"           # Subtle nudge (visit our website)
    CONSULTATION = "consultation"   # Book a 1:1 consultation link
    WEBSITE      = "website"        # Direct to analyticsavenue.in


# ─── Policy Decision ────────────────────────────────────────────────────────────

@dataclass
class PolicyDecision:
    stage: ConvStage
    cta_type: CTAType
    target_words: int            # Adaptive response length target
    reply_style: str             # Brief style instruction for the LLM
    tone_hint: str               # Tone instruction
    cta_text: Optional[str]      # Exact CTA text (or None)


# ─── Stage Transition Rules ────────────────────────────────────────────────────

# Intent → ConvStage mapping
_INTENT_TO_STAGE: Dict[str, ConvStage] = {
    "greeting":           ConvStage.DISCOVERY,
    "about":              ConvStage.DISCOVERY,
    "who_is_aa":          ConvStage.DISCOVERY,
    "courses_list":       ConvStage.LEARNING,
    "technologies":       ConvStage.LEARNING,
    "mode_online":        ConvStage.LEARNING,
    "industries":         ConvStage.LEARNING,
    "projects":           ConvStage.LEARNING,
    "internship":         ConvStage.LEARNING,
    "who_can_join":       ConvStage.LEARNING,
    "freshers":           ConvStage.LEARNING,
    "non_it":             ConvStage.LEARNING,
    "send_curriculum":    ConvStage.INTEREST,
    "batch_timing":       ConvStage.INTEREST,
    "certification":      ConvStage.INTEREST,
    "career_guidance":    ConvStage.INTEREST,
    "success_stories":    ConvStage.INTEREST,
    "placement":          ConvStage.INTEREST,
    "placement_partners": ConvStage.INTEREST,
    "already_employed":   ConvStage.INTEREST,
    "no_coding_background": ConvStage.INTEREST,
    "fees":               ConvStage.COMPARISON,
    "scholarship":        ConvStage.COMPARISON,
    "enterprise_solutions": ConvStage.COMPARISON,
    "ai_automation":      ConvStage.COMPARISON,
    "corporate_training": ConvStage.COMPARISON,
    "yes_interested":     ConvStage.DECISION,
    "details_request":    ConvStage.DECISION,
    "enroll_now":         ConvStage.ENROLLMENT,
    "book_consultation":  ConvStage.CONSULTATION,
    "consult":            ConvStage.CONSULTATION,
    "contact":            ConvStage.CONSULTATION,
    "need_to_think":      ConvStage.DECISION,
    "not_interested":     ConvStage.DECISION,
}

# Stage → Policy (static policy for each stage)
_STAGE_POLICIES: Dict[ConvStage, Dict] = {
    ConvStage.DISCOVERY: {
        "target_words": 30,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Greet warmly. One or two sentences maximum. "
            "Introduce Analytics Avenue in one line. No links."
        ),
        "tone_hint": "Warm, friendly, welcoming.",
        "cta_text": None,
    },
    ConvStage.LEARNING: {
        "target_words": 50,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Answer the question clearly and concisely in a few sentences. "
            "Default to prose. Do NOT recommend booking or share links. Answer only what was asked."
        ),
        "tone_hint": "Informative and helpful.",
        "cta_text": None,
    },
    ConvStage.INTEREST: {
        "target_words": 50,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Provide specific details the user asked for. "
            "Answer only what was asked, concisely in a few sentences."
        ),
        "tone_hint": "Encouraging and supportive.",
        "cta_text": None,
    },
    ConvStage.COMPARISON: {
        "target_words": 60,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Address their comparison concern directly and concisely in a few sentences. "
            "Highlight our unique value proposition: mentor-led, actual production ML/AI project work."
        ),
        "tone_hint": "Confident and value-focused.",
        "cta_text": None,
    },
    ConvStage.DECISION: {
        "target_words": 50,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Address their concern directly and concisely. Keep it to a few short sentences."
        ),
        "tone_hint": "Confident and action-oriented.",
        "cta_text": None,
    },
    ConvStage.CONSULTATION: {
        "target_words": 50,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "A Senior Data Consultant from Analytics Avenue will reach out to you directly shortly. "
            "Reassure them and keep it short and clear."
        ),
        "tone_hint": "Helpful and action-oriented.",
        "cta_text": None,
    },
    ConvStage.ENROLLMENT: {
        "target_words": 50,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Celebrate their decision and concisely guide them. "
            "A Senior Data Consultant will connect with them shortly."
        ),
        "tone_hint": "Celebratory and supportive.",
        "cta_text": None,
    },
    ConvStage.CONSULTATION_REQUESTED: {
        "target_words": 50,
        "cta_type": CTAType.NONE,
        "reply_style": (
            "Reassure the user that a Senior Data Consultant will be contacting them shortly. "
            "Do NOT recommend booking a consultation or share links. "
            "Answer any questions directly and professionally like a mentor."
        ),
        "tone_hint": "Warm, professional, and reassuring.",
        "cta_text": None,
    },
}


# ─── Policy Engine ──────────────────────────────────────────────────────────────

class ConversationPolicy:
    """
    Determines conversation policy for each message based on:
      1. Current lead stage (from DB / memory)
      2. Intent of the current message
      3. Conversation history context

    Returns a PolicyDecision used by the prompt builder and CTA engine.
    """

    @classmethod
    def decide(
        cls,
        intent: str,
        current_stage: str,
        consultation_offered: bool = False,
        turn_count: int = 0,
        message: str = "",
    ) -> PolicyDecision:
        """
        Determine the conversation policy for this turn.

        Args:
            intent:               Intent key from FAQ engine / intent classifier.
            current_stage:        Current ConvStage value (string) from DB/memory.
            consultation_offered: Whether consultation was already offered.
            turn_count:           Number of turns so far.
            message:              Original user message (for pattern matching).

        Returns:
            PolicyDecision with stage, CTA type, target word count, and style.
        """
        # Resolve stage from current_stage safely
        try:
            stage = StageNormalizer.normalize(current_stage)
        except StageValidationError as e:
            logger.warning(f"Stage validation failed for current_stage={e.invalid_stage}, falling back to DISCOVERY.")
            stage = ConvStage.DISCOVERY

        # Resolve new stage from intent
        new_stage_key = _INTENT_TO_STAGE.get(intent)
        if new_stage_key:
            try:
                new_stage = StageNormalizer.normalize(new_stage_key)
            except StageValidationError:
                new_stage = ConvStage.DISCOVERY
        else:
            new_stage = stage

        # Advance stage only — never go backward
        stage = cls._advance_stage(stage, new_stage)

        # Override: if consultation already offered, bump to CONSULTATION stage
        if consultation_offered and stage in (ConvStage.DISCOVERY, ConvStage.LEARNING):
            stage = ConvStage.INTEREST

        policy = _STAGE_POLICIES[stage]

        # Adjust CTA: No CTAs or links for any stage in WhatsApp conversation (Issue 1/2)
        cta_type = CTAType.NONE
        cta_text = None

        return PolicyDecision(
            stage=stage,
            cta_type=cta_type,
            target_words=policy["target_words"],
            reply_style=policy["reply_style"],
            tone_hint=policy["tone_hint"],
            cta_text=cta_text,
        )

    @staticmethod
    def _advance_stage(current: ConvStage, new_stage: ConvStage) -> ConvStage:
        """Return the more advanced of the two stages (never go backward)."""
        _order = [
            ConvStage.DISCOVERY,
            ConvStage.LEARNING,
            ConvStage.INTEREST,
            ConvStage.COMPARISON,
            ConvStage.DECISION,
            ConvStage.CONSULTATION,
            ConvStage.CONSULTATION_REQUESTED,
            ConvStage.ENROLLMENT,
        ]
        
        try:
            curr_idx = _order.index(current)
        except ValueError:
            curr_idx = 0
            
        try:
            new_idx = _order.index(new_stage)
        except ValueError:
            new_idx = 0

        if new_idx > curr_idx:
            return new_stage
        return current

    @classmethod
    def stage_from_db_state(cls, db_state: str) -> ConvStage:
        """Map DB conversation_state to ConvStage."""
        try:
            return StageNormalizer.normalize(db_state)
        except StageValidationError:
            return ConvStage.DISCOVERY
