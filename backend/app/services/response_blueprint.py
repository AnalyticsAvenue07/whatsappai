"""
Response Blueprint Specification for Analytics Avenue WhatsApp Sales AI.

Defines the strongly-typed contracts for response structure, word count limits,
required sections, forbidden content keys, bridge questions, and sales objectives.
"""

from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional


@dataclass
class SalesObjectives:
    """Explicit internal triple sales conversation objectives per turn."""
    answer_objective: str
    conversation_objective: str
    sales_objective: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "answer_objective": self.answer_objective,
            "conversation_objective": self.conversation_objective,
            "sales_objective": self.sales_objective,
        }


@dataclass
class ResponseBlueprint:
    """
    Strongly-typed blueprint governing what the LLM is allowed to generate,
    how long the response should be, what sections must exist, and what must be forbidden.
    """
    intent: str
    entity: str
    phase_to_show: Optional[int] = None
    request_mode: str = "direct"          # "overview", "deep_dive", "confirmation", "comparison", "direct"
    response_mode: str = "progressive"     # "progressive", "direct", "consultative"
    required_sections: List[str] = field(default_factory=list)
    forbidden_content_keys: List[str] = field(default_factory=list)
    target_min_words: int = 40
    target_max_words: int = 80
    absolute_max_words: int = 95
    requires_bridge_question: bool = False
    suggested_bridge: str = ""
    next_action: str = ""
    sales_objectives: Optional[SalesObjectives] = None
    structured_slot_evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent": self.intent,
            "entity": self.entity,
            "phase_to_show": self.phase_to_show,
            "request_mode": self.request_mode,
            "response_mode": self.response_mode,
            "required_sections": self.required_sections,
            "forbidden_content_keys": self.forbidden_content_keys,
            "target_min_words": self.target_min_words,
            "target_max_words": self.target_max_words,
            "absolute_max_words": self.absolute_max_words,
            "requires_bridge_question": self.requires_bridge_question,
            "suggested_bridge": self.suggested_bridge,
            "next_action": self.next_action,
            "sales_objectives": self.sales_objectives.to_dict() if self.sales_objectives else None,
            "structured_slot_evidence": self.structured_slot_evidence,
        }
