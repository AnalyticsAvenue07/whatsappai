"""
MultiLevelMemoryManager — MEM-1 through MEM-5

Four-tier memory architecture:
  1. ShortTermMemory   — Last 10-20 message turns (conversation context)
  2. EpisodicMemory    — User goals, interests, budget, preferred course/schedule
  3. LongTermCRMMemory — Lead status, consultation booked, payment, follow-up history
  4. SemanticMemory    — Frequently asked concepts, persistent preferences

Each tier has a different retention policy and retrieval strategy.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ─── Tier 1: Short-Term Memory ────────────────────────────────────────────────

@dataclass
class ShortTermMemory:
    """
    Last N conversation turns. Provides immediate conversational context.
    Retention: sliding window of MAX_TURNS (default 20).
    """
    MAX_TURNS: int = 20
    turns: List[Dict[str, str]] = field(default_factory=list)

    def add_turn(self, role: str, content: str) -> None:
        """Add a conversation turn. Evicts oldest if over limit."""
        import re
        clean_content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        self.turns.append({
            "role": role,
            "content": clean_content[:500],  # cap per-turn to 500 chars
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        })
        if len(self.turns) > self.MAX_TURNS:
            self.turns = self.turns[-self.MAX_TURNS:]

    def get_last_n(self, n: int = 6) -> List[Dict[str, str]]:
        """Get last N turns as {role, content} for LLM messages list."""
        return [{"role": t["role"], "content": t["content"]} for t in self.turns[-n:]]

    def to_dict(self) -> Dict[str, Any]:
        return {"turns": self.turns}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ShortTermMemory":
        obj = cls()
        obj.turns = d.get("turns", [])
        return obj


# ─── Tier 2: Episodic Memory ──────────────────────────────────────────────────

@dataclass
class EpisodicMemory:
    """
    User-specific episode tracking: goals, interests, budget, preferred
    course, learning schedule.
    Retention: persistent per lead (survives session resets).
    """
    goals: List[str] = field(default_factory=list)
    interests: List[str] = field(default_factory=list)
    preferred_course: Optional[str] = None
    budget: Optional[str] = None
    preferred_schedule: Optional[str] = None   # e.g. "weekends", "evenings"
    background: Optional[str] = None           # e.g. "working professional", "fresher"
    experience_years: Optional[int] = None
    location: Optional[str] = None
    notes: List[str] = field(default_factory=list)
    updated_at: Optional[str] = None

    def update_from_message(self, message: str, intent: str) -> None:
        """Heuristically extract episodic data from user messages."""
        msg_lower = message.lower()

        # Course interest detection
        course_keywords = {
            "data analytics": ["data analytics", "analytics", "power bi", "tableau"],
            "data engineering": ["data engineering", "sql", "spark", "airflow", "pipeline"],
            "machine learning": ["machine learning", "ml", "ai", "deep learning", "nlp"],
            "gen ai": ["gen ai", "generative ai", "llm", "chatgpt"],
        }
        for course, keywords in course_keywords.items():
            if any(kw in msg_lower for kw in keywords):
                if self.preferred_course != course:
                    self.preferred_course = course
                    if course not in self.interests:
                        self.interests.append(course)
                break

        # Budget detection
        budget_patterns = [
            "₹", "inr", "rupee", "per month", "emi", "lakh", "thousand",
            "affordable", "budget", "cost", "fee", "price"
        ]
        if any(p in msg_lower for p in budget_patterns):
            self.budget = message[:100]

        # Schedule detection
        schedule_keywords = {
            "weekends": ["weekend", "saturday", "sunday"],
            "evenings": ["evening", "after 6", "after 7", "night"],
            "mornings": ["morning", "before 10", "9 am"],
            "flexible": ["flexible", "anytime", "any time"],
        }
        for sched, keywords in schedule_keywords.items():
            if any(kw in msg_lower for kw in keywords):
                self.preferred_schedule = sched
                break

        # Background detection
        if "working" in msg_lower or "professional" in msg_lower or "job" in msg_lower:
            self.background = "working professional"
        elif "fresher" in msg_lower or "graduate" in msg_lower or "college" in msg_lower:
            self.background = "fresher"

        self.updated_at = datetime.now(tz=timezone.utc).isoformat()

    def to_prompt_context(self) -> str:
        """Format for inclusion in system prompt."""
        parts = []
        if self.preferred_course:
            parts.append(f"Course Interest: {self.preferred_course}")
        if self.background:
            parts.append(f"Background: {self.background}")
        if self.preferred_schedule:
            parts.append(f"Preferred Schedule: {self.preferred_schedule}")
        if self.budget:
            parts.append(f"Budget Concern: {self.budget[:80]}")
        if self.goals:
            parts.append(f"Goals: {', '.join(self.goals[:3])}")
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "EpisodicMemory":
        obj = cls()
        obj.goals = d.get("goals", [])
        obj.interests = d.get("interests", [])
        obj.preferred_course = d.get("preferred_course")
        obj.budget = d.get("budget")
        obj.preferred_schedule = d.get("preferred_schedule")
        obj.background = d.get("background")
        obj.experience_years = d.get("experience_years")
        obj.location = d.get("location")
        obj.notes = d.get("notes", [])
        obj.updated_at = d.get("updated_at")
        return obj


# ─── Tier 3: Long-Term CRM Memory ────────────────────────────────────────────

@dataclass
class LongTermCRMMemory:
    """
    Lead's CRM lifecycle state: consultation, payment, follow-up history, and multi-factor lead scoring.
    Retention: permanent, synced with DB columns.
    """
    lead_status: Optional[str] = None
    consultation_booked: bool = False
    consultation_requested: bool = False
    consultation_date: Optional[str] = None
    payment_status: Optional[str] = None    # pending | partial | complete
    enrollment_status: Optional[str] = None  # enrolled | dropped | completed
    follow_up_count: int = 0
    last_follow_up: Optional[str] = None
    objection_handled: List[str] = field(default_factory=list)
    source: Optional[str] = None
    handoff_triggered: bool = False
    handoff_reason: Optional[str] = None
    interest_score: int = 0
    scored_topics: List[str] = field(default_factory=list)
    
    # Multi-Factor Lead Scoring & Intent Tracking
    engagement_score: int = 0
    curriculum_interest: bool = False
    mentor_interest: bool = False
    project_interest: bool = False
    price_interest: bool = False
    purchase_intent: str = "LOW"  # LOW | MEDIUM | HIGH
    objection_type: Optional[str] = None

    def update_interest_score(self, intent_path: str, msg: str) -> bool:
        prev_score = self.interest_score
        
        # Calculate increments
        increment = 0
        topic = None
        
        if "SUPPORT.consultation" in intent_path or "SUPPORT.callback" in intent_path:
            topic = "consultation"
            increment = 100
            self.purchase_intent = "HIGH"
        elif "ENROLLMENT.fees" in intent_path or "price" in intent_path:
            topic = "fees"
            increment = 20
            self.price_interest = True
            if self.purchase_intent == "LOW":
                self.purchase_intent = "MEDIUM"
        elif "PROJECT" in intent_path:
            topic = "projects"
            increment = 15
            self.project_interest = True
        elif "MENTOR" in intent_path or "COURSE.mentors" in intent_path:
            topic = "mentors"
            increment = 15
            self.mentor_interest = True
        elif "CAREER.placement" in intent_path:
            topic = "placement"
            increment = 15
        elif "COURSE.curriculum" in intent_path:
            topic = "curriculum"
            increment = 10
            self.curriculum_interest = True
        elif "COURSE.duration" in intent_path:
            topic = "duration"
            increment = 10
        elif "COURSE" in intent_path:
            topic = "courses"
            increment = 10
            
        # Check strong interest regexes
        from app.services.consultation_handler import ConsultationHandler
        if ConsultationHandler.is_strong_interest(msg) and "strong_interest" not in self.scored_topics:
            self.scored_topics.append("strong_interest")
            self.interest_score += 30
            self.purchase_intent = "HIGH"
            
        if topic and topic not in self.scored_topics:
            self.scored_topics.append(topic)
            self.interest_score += increment
            
        # Ensure max 100
        self.interest_score = min(self.interest_score, 100)
        self.engagement_score += 1
        
        # Returns True if it just crossed the high intent threshold of 70
        return prev_score <= 70 and self.interest_score > 70

    def to_prompt_context(self) -> str:
        """Format for CRM context in system prompt."""
        parts = []
        if self.consultation_booked:
            parts.append("Consultation: BOOKED" + (f" on {self.consultation_date}" if self.consultation_date else ""))
        elif self.consultation_requested:
            parts.append("Consultation Status: REQUESTED")
        if self.payment_status:
            parts.append(f"Payment: {self.payment_status}")
        if self.lead_status:
            parts.append(f"CRM Status: {self.lead_status}")
        if self.follow_up_count:
            parts.append(f"Follow-ups sent: {self.follow_up_count}")
        parts.append(f"Interest Score: {self.interest_score}/100 (Purchase Intent: {self.purchase_intent})")
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "LongTermCRMMemory":
        obj = cls()
        obj.lead_status = d.get("lead_status")
        obj.consultation_booked = d.get("consultation_booked", False)
        obj.consultation_requested = d.get("consultation_requested", False)
        obj.consultation_date = d.get("consultation_date")
        obj.payment_status = d.get("payment_status")
        obj.enrollment_status = d.get("enrollment_status")
        obj.follow_up_count = d.get("follow_up_count", 0)
        obj.last_follow_up = d.get("last_follow_up")
        obj.objection_handled = d.get("objection_handled", [])
        obj.source = d.get("source")
        obj.handoff_triggered = d.get("handoff_triggered", False)
        obj.handoff_reason = d.get("handoff_reason")
        obj.interest_score = d.get("interest_score", 0)
        obj.scored_topics = d.get("scored_topics", [])
        obj.engagement_score = d.get("engagement_score", 0)
        obj.curriculum_interest = d.get("curriculum_interest", False)
        obj.mentor_interest = d.get("mentor_interest", False)
        obj.project_interest = d.get("project_interest", False)
        obj.price_interest = d.get("price_interest", False)
        obj.purchase_intent = d.get("purchase_intent", "LOW")
        obj.objection_type = d.get("objection_type")
        return obj


# ─── Tier 4: Semantic Memory ──────────────────────────────────────────────────

@dataclass
class SemanticMemory:
    """
    Frequently asked concepts and persistent preferences derived from pattern
    analysis of conversation history.
    Retention: persistent, grows over time, used for context compression.
    """
    frequent_topics: List[str] = field(default_factory=list)
    summary: str = ""
    topic: str = ""
    preferences: str = ""
    consultation_offered: bool = False
    last_question: str = ""

    def to_prompt_context(self) -> str:
        parts = []
        if self.summary:
            parts.append(f"Conversation Summary: {self.summary[:300]}")
        if self.topic:
            parts.append(f"Current Topic: {self.topic}")
        if self.frequent_topics:
            parts.append(f"Topics Discussed: {', '.join(self.frequent_topics[:5])}")
        if self.consultation_offered:
            parts.append("Consultation booking link has already been shared.")
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SemanticMemory":
        obj = cls()
        obj.frequent_topics = d.get("frequent_topics", [])
        obj.summary = d.get("summary", "")
        obj.topic = d.get("topic", "")
        obj.preferences = d.get("preferences", "")
        obj.consultation_offered = d.get("consultation_offered", False)
        obj.last_question = d.get("last_question", "")
        return obj


# ─── Dialogue State (Pending Dialog State Resume & Curriculum Phase Tracking) ──

@dataclass
class DialogueState:
    awaiting_confirmation: bool = False
    pending_action: Optional[str] = None
    pending_topic: Optional[str] = None
    pending_entity: Optional[str] = None
    pending_question: Optional[str] = None
    # CTA type for affirmation resolution:
    # "COURSE_DETAILS"      -> resolve "Yes" to COURSE.curriculum / course info (RAG, no handoff)
    # "CONSULTANT_REQUEST"  -> resolve "Yes" to SUPPORT.consultation (handoff eligible)
    # "ENROLLMENT_INTENT"   -> resolve "Yes" to ENROLLMENT.registration (handoff eligible)
    # "PHASE_PROGRESSION"   -> resolve "Yes" to next curriculum phase
    # None                  -> no pending CTA, treat "Yes" as clarification
    pending_cta_type: Optional[str] = None

    # Contextual Message and Question Attributes
    last_ai_message_id: Optional[str] = None
    last_ai_message_text: Optional[str] = None
    last_ai_question_type: Optional[str] = None
    expected_action_if_yes: Optional[str] = None
    current_curriculum_phase: Optional[int] = None  # 1: DA, 2: ML, 3: GenAI, 4: Synthesis
    conversation_cycle_id: Optional[str] = None

    def set_pending_state(
        self,
        action: Optional[str] = None,
        topic: Optional[str] = None,
        entity: Optional[str] = None,
        question: Optional[str] = None,
        cta_type: Optional[str] = None,
        expected_action_if_yes: Optional[str] = None,
        current_curriculum_phase: Optional[int] = None,
        last_ai_question_type: Optional[str] = None,
        last_ai_message_text: Optional[str] = None,
        last_ai_message_id: Optional[str] = None,
    ) -> None:
        self.awaiting_confirmation = True
        self.pending_action = action
        self.pending_topic = topic
        self.pending_entity = entity
        self.pending_question = question
        self.pending_cta_type = cta_type
        if expected_action_if_yes is not None:
            self.expected_action_if_yes = expected_action_if_yes
        elif action is not None:
            self.expected_action_if_yes = action
        if current_curriculum_phase is not None:
            self.current_curriculum_phase = current_curriculum_phase
        if last_ai_question_type is not None:
            self.last_ai_question_type = last_ai_question_type
        if last_ai_message_text is not None:
            self.last_ai_message_text = last_ai_message_text
        if last_ai_message_id is not None:
            self.last_ai_message_id = last_ai_message_id

    def clear_pending_state(self) -> None:
        self.awaiting_confirmation = False
        self.pending_action = None
        self.pending_topic = None
        self.pending_entity = None
        self.pending_question = None
        self.pending_cta_type = None
        self.expected_action_if_yes = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DialogueState":
        return cls(
            awaiting_confirmation=d.get("awaiting_confirmation", False),
            pending_action=d.get("pending_action"),
            pending_topic=d.get("pending_topic"),
            pending_entity=d.get("pending_entity"),
            pending_question=d.get("pending_question"),
            pending_cta_type=d.get("pending_cta_type"),
            last_ai_message_id=d.get("last_ai_message_id"),
            last_ai_message_text=d.get("last_ai_message_text"),
            last_ai_question_type=d.get("last_ai_question_type"),
            expected_action_if_yes=d.get("expected_action_if_yes"),
            current_curriculum_phase=d.get("current_curriculum_phase"),
            conversation_cycle_id=d.get("conversation_cycle_id"),
        )


# ─── Multi-Level Memory Manager ───────────────────────────────────────────────

class MultiLevelMemoryManager:
    """
    MEM-5: Central memory manager that coordinates all four memory tiers.

    Usage:
        mgr = MultiLevelMemoryManager.from_lead(lead)
        mgr.update(user_message, intent, ai_response)
        memory_v2 = mgr.to_dict()  # save back to lead.memory_v2
        context = mgr.build_prompt_context()  # inject into system prompt
    """

    def __init__(
        self,
        short_term: Optional[ShortTermMemory] = None,
        episodic: Optional[EpisodicMemory] = None,
        crm: Optional[LongTermCRMMemory] = None,
        semantic: Optional[SemanticMemory] = None,
        dialogue_state: Optional[DialogueState] = None,
    ) -> None:
        self.short_term = short_term or ShortTermMemory()
        self.episodic = episodic or EpisodicMemory()
        self.crm = crm or LongTermCRMMemory()
        self.semantic = semantic or SemanticMemory()
        self.dialogue_state = dialogue_state or DialogueState()

    @classmethod
    def from_lead(cls, lead: Any) -> "MultiLevelMemoryManager":
        """Load memory from a Lead ORM object."""
        memory_v2 = lead.memory_v2 or {}

        short_term = ShortTermMemory.from_dict(memory_v2.get("short_term", {}))
        episodic = EpisodicMemory.from_dict(memory_v2.get("episodic", {}))
        crm = LongTermCRMMemory.from_dict(memory_v2.get("crm", {}))
        semantic = SemanticMemory.from_dict(memory_v2.get("semantic", {}))
        dialogue_state = DialogueState.from_dict(memory_v2.get("dialogue_state", {}))

        # ── Backward compat: migrate legacy memory format ─────────────────
        if not memory_v2 and lead.data:
            legacy = lead.data.get("memory", {})
            if legacy:
                semantic.summary = legacy.get("summary", "")
                semantic.topic = legacy.get("topic", "")
                semantic.consultation_offered = legacy.get("consultation_offered", False)
                semantic.last_question = legacy.get("last_question", "")

        # ── Populate CRM memory from lead DB fields (safely extracting primitives) ───
        status_val = getattr(lead, "status", None)
        if isinstance(status_val, str):
            crm.lead_status = status_val
        source_val = getattr(lead, "source", None)
        if isinstance(source_val, str):
            crm.source = source_val
        handoff_val = getattr(lead, "handoff_active", None)
        if isinstance(handoff_val, bool):
            crm.handoff_triggered = handoff_val
        reason_val = getattr(lead, "handoff_reason", None)
        if isinstance(reason_val, str):
            crm.handoff_reason = reason_val
        consult_val = getattr(lead, "consultation_requested", None)
        if isinstance(consult_val, bool):
            crm.consultation_requested = consult_val

        return cls(
            short_term=short_term,
            episodic=episodic,
            crm=crm,
            semantic=semantic,
            dialogue_state=dialogue_state
        )

    def set_pending_state(
        self,
        action: str,
        topic: Optional[str] = None,
        entity: Optional[str] = None,
        question: Optional[str] = None,
        cta_type: Optional[str] = None,
        last_ai_message_id: Optional[str] = None,
        last_ai_message_text: Optional[str] = None,
        last_ai_question_type: Optional[str] = None,
        expected_action_if_yes: Optional[str] = None,
        current_curriculum_phase: Optional[int] = None,
        conversation_cycle_id: Optional[str] = None,
    ) -> None:
        """Record a pending CTA so the next affirmation can be resolved deterministically."""
        self.dialogue_state.awaiting_confirmation = True
        self.dialogue_state.pending_action = action
        self.dialogue_state.pending_topic = topic
        self.dialogue_state.pending_entity = entity
        self.dialogue_state.pending_question = question
        self.dialogue_state.pending_cta_type = cta_type
        if last_ai_message_id:
            self.dialogue_state.last_ai_message_id = last_ai_message_id
        if last_ai_message_text:
            self.dialogue_state.last_ai_message_text = last_ai_message_text[:200]
        if last_ai_question_type:
            self.dialogue_state.last_ai_question_type = last_ai_question_type
        if expected_action_if_yes:
            self.dialogue_state.expected_action_if_yes = expected_action_if_yes
        if current_curriculum_phase is not None:
            self.dialogue_state.current_curriculum_phase = current_curriculum_phase
        if conversation_cycle_id:
            self.dialogue_state.conversation_cycle_id = conversation_cycle_id

    def clear_pending_state(self) -> None:
        self.dialogue_state.awaiting_confirmation = False
        self.dialogue_state.pending_action = None
        self.dialogue_state.pending_topic = None
        self.dialogue_state.pending_entity = None
        self.dialogue_state.pending_question = None
        self.dialogue_state.pending_cta_type = None
        self.dialogue_state.last_ai_question_type = None
        self.dialogue_state.expected_action_if_yes = None

    def update(self, user_message: str, intent: str, ai_response: str) -> None:
        """Update all memory tiers after a conversation turn."""
        # Short-term: add turn
        self.short_term.add_turn("user", user_message)
        self.short_term.add_turn("assistant", ai_response)

        # Episodic: extract user intent signals
        self.episodic.update_from_message(user_message, intent)

        # Semantic: update last question and topic tracking
        self.semantic.last_question = user_message[:60]
        if intent and intent not in ("UNKNOWN", "GREETING"):
            if intent not in self.semantic.frequent_topics:
                self.semantic.frequent_topics.append(intent)
            self.semantic.frequent_topics = self.semantic.frequent_topics[-10:]
        if "consultation" in user_message.lower() or "book" in user_message.lower():
            self.semantic.consultation_offered = True
        if "consultation" in ai_response.lower() or "https://pages.razorpay" in ai_response:
            self.semantic.consultation_offered = True

    def update_crm_from_lead(self, lead: Any) -> None:
        """Sync CRM memory from current lead DB state."""
        self.crm.lead_status = lead.status or self.crm.lead_status
        self.crm.handoff_triggered = getattr(lead, "handoff_active", False)
        self.crm.handoff_reason = getattr(lead, "handoff_reason", None)
        self.crm.consultation_requested = getattr(lead, "consultation_requested", False)

    def get_short_term_history(self, n: int = 6) -> List[Dict[str, str]]:
        """Return last N turns for LLM context."""
        return self.short_term.get_last_n(n)

    def build_prompt_context(self, budget_chars: int = 800) -> str:
        """
        Build a combined memory context string for injection into system prompt.
        Respects a character budget to avoid ballooning token counts.
        """
        sections = []

        crm_ctx = self.crm.to_prompt_context()
        if crm_ctx:
            sections.append(f"[CRM Context]\n{crm_ctx}")

        episodic_ctx = self.episodic.to_prompt_context()
        if episodic_ctx:
            sections.append(f"[User Profile]\n{episodic_ctx}")

        semantic_ctx = self.semantic.to_prompt_context()
        if semantic_ctx:
            sections.append(f"[Conversation History]\n{semantic_ctx}")

        combined = "\n\n".join(sections)
        if len(combined) > budget_chars:
            combined = combined[:budget_chars] + "..."
        return combined

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dict for storage in lead.memory_v2."""
        return {
            "short_term": self.short_term.to_dict(),
            "episodic": self.episodic.to_dict(),
            "crm": self.crm.to_dict(),
            "semantic": self.semantic.to_dict(),
            "dialogue_state": self.dialogue_state.to_dict(),
        }

    def to_legacy_dict(self) -> Dict[str, Any]:
        """
        Legacy format for backward compatibility with code that reads lead.data["memory"].
        """
        return {
            "summary": self.semantic.summary,
            "topic": self.semantic.topic,
            "last_question": self.semantic.last_question,
            "consultation_offered": self.semantic.consultation_offered,
            "preferences": self.episodic.to_prompt_context(),
        }

    def generate_structured_crm_intelligence(self) -> Dict[str, Any]:
        """
        Synthesizes the complete multi-turn conversation into a typed CRM intelligence object.
        """
        history_turns = self.short_term.turns[-12:]
        questions_asked = []
        for turn in history_turns:
            if turn.get("role") == "user":
                questions_asked.append(turn.get("content", ""))

        prog = self.episodic.preferred_course or "Data Analytics / AI Track"
        bg = self.episodic.background or "Professional / Aspirant"

        return {
            "lead_profile": {
                "background": bg,
                "experience": self.episodic.goals or "Career Transition / Skill Upgrade",
                "preferred_schedule": self.episodic.preferred_schedule or "Weekend Live Online",
            },
            "programs_discussed": [prog],
            "program_recommended": prog,
            "questions_asked": questions_asked,
            "buying_signals": ["Consultation Request", "Curriculum Inquiry"],
            "latest_message": questions_asked[-1] if questions_asked else "Consultation requested",
            "conversation_summary": self.generate_summary_for_notification(),
            "recommended_action": "Senior admissions consultant should schedule a 1-on-1 discovery call to explain learning path, curriculum modules, and finalize registration."
        }

    def generate_summary_for_notification(self) -> str:
        """
        Generate an objective, highly informative conversation summary from stored memory.
        Synthesizes candidate background, program interests, key inquiries, and next steps.
        Zero repetitive placeholders.
        """
        import re
        history_lines = []
        for turn in self.short_term.turns[-10:]:
            role = "Candidate" if turn.get("role") == "user" else "AI"
            history_lines.append(f"{role}: {turn.get('content', '')}")
        history_str = "\n".join(history_lines)

        user_profile = self.episodic.to_prompt_context()

        # If history is very brief (1-2 messages), construct deterministic rich summary immediately
        if len(self.short_term.turns) <= 2:
            latest_msg = self.short_term.turns[-1]["content"] if self.short_term.turns else "Inquired about programs."
            summary_parts = [
                f"• Candidate reached out expressing interest in learning programs and guidance.",
                f"• Background / Context: {self.episodic.background or 'Candidate seeking professional data / AI skilling'}.",
                f"• Preferred Track: {self.episodic.preferred_course or 'Data Analytics / Generative AI'}.",
                f"• Latest Inquiry: \"{latest_msg}\"",
                f"• Recommended Next Step: Consultant call to review curriculum roadmap and onboarding details."
            ]
            return "\n".join(summary_parts)

        prompt = f"""You are a professional EdTech sales operations assistant for Analytics Avenue.
Review the following Candidate Profile and Conversation History.
Generate a concise, highly factual 3-5 bullet point summary capturing:
1. Candidate's career background and learning goal.
2. Specific programs, tools, or syllabus modules discussed.
3. Key questions or concerns raised (timing, prerequisites, fees, projects).
4. Buying signals or consultation request status.

Rules:
- Format as bullet points starting with •
- Do NOT output empty filler lines or phrases like 'No additional details provided'.
- Keep it factual, crisp, and directly useful for the salesperson.

Candidate Profile:
{user_profile}

Conversation History:
{history_str}
"""
        try:
            from app.services.ai_service import call_gpt_oss_sync
            completion = call_gpt_oss_sync(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=250,
                reasoning_effort="low"
            )

            raw_summary = completion.choices[0].message.content.strip()
            summary = re.sub(r"<think>.*?</think>", "", raw_summary, flags=re.DOTALL).strip()
            lines = [line.strip() for line in summary.split("\n") if line.strip() and "no additional details" not in line.lower()]
            
            # Ensure bullets
            formatted_lines = []
            for line in lines:
                cleaned = re.sub(r"^([1-5]\.\s*|[-*]\s*)", "• ", line)
                if not cleaned.startswith("• "):
                    cleaned = f"• {cleaned}"
                formatted_lines.append(cleaned)

            if formatted_lines:
                return "\n".join(formatted_lines[:5])
            
            raise ValueError("Empty LLM summary")
        except Exception as e:
            logger.warning(f"Using deterministic summary fallback: {e}")
            fallback = [
                f"• Background: {self.episodic.background or 'Candidate evaluating career transition / data skilling'}.",
                f"• Program Interest: {self.episodic.preferred_course or 'Data Analytics & AI programs'}.",
                f"• Timing Preference: {self.episodic.preferred_schedule or 'Live Online Weekend Sessions'}.",
                f"• Engagement Status: Candidate expressed direct interest and requested consultation / callback.",
                f"• Recommended Action: Admissions advisor follow-up to explain curriculum modules and schedule."
            ]
            return "\n".join(fallback)
