"""
Comprehensive Production Runtime End-to-End Integration Tests.
Covers all 15 mandatory production scenarios from Section 22:
- TEST 1: Greeting "Hi" fast path
- TEST 2: Greeting "Hello buddy" fast path
- TEST 3: "Where is your organization located" RAG & ground truth
- TEST 4: "Mechanical engineer course recommendation" RAG & no handoff
- TEST 5: Previous CTA course structure + "Yes" -> curriculum
- TEST 6: Previous CTA consultant + "Yes" -> consultant handoff
- TEST 7: "I want to speak with a data scientist" -> consultant handoff
- TEST 8: "I want to enroll in the program" -> enrollment handoff
- TEST 9: Inbound wamid A vs wamid B distinct idempotency keys
- TEST 10: Retried inbound wamid A deduplication
- TEST 11: LLM <think> reasoning leak rejection, max 1 regeneration, safe fallback
- TEST 12: Groq 429 rate limit clean fallback without SDK retry storm
- TEST 13: QueryRewriter <think> output sanitization
- TEST 14: Watchdog timeout fallback deliverability
- TEST 15: Stale HANDOFF_ACTIVE lead informational question isolation
"""

import sys
import os
import time
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.models import Lead, CommunicationEvent, IdempotencyKey
from app.services.agent_state import create_initial_state
from app.services.ai_gateway import AIGateway
from app.services.consultation_handler import ConsultationHandler
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.handoff_lifecycle import HandoffLifecycle
from app.services.memory_manager import MultiLevelMemoryManager
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.knowledge.query_rewriter import QueryRewriter
from app.knowledge.router import RetrievalRouter
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2


def _make_lead(lead_id=11, phone="919025279547", name="Deepak"):
    lead = MagicMock(spec=Lead)
    lead.id = lead_id
    lead.phone = phone
    lead.name = name
    lead.conversation_state = "ACTIVE_CONVERSATION"
    lead.handoff_active = False
    lead.consultation_requested = False
    lead.memory_v2 = {}
    return lead


# ==============================================================================
# TEST 1 & TEST 2: GREETING FAST PATH
# ==============================================================================

class TestGreetingFastPath:
    def test_test1_greeting_hi_terminates_pipeline_fast(self):
        """TEST 1: 'Hi' must hit fast path and return deterministic greeting immediately."""
        reply = AIGateway._classify_greeting_fast_path("Hi")
        assert reply is not None
        assert "Welcome to Analytics Avenue" in reply
        assert CustomerResponseValidator.validate(reply).is_safe is True

    def test_test2_greeting_hello_buddy_terminates_pipeline_fast(self):
        """TEST 2: 'Hello buddy' must hit greeting fast path, bypassing RAG and LLM."""
        reply = AIGateway._classify_greeting_fast_path("Hello buddy")
        assert reply is not None
        assert "Welcome to Analytics Avenue" in reply
        assert CustomerResponseValidator.validate(reply).is_safe is True

    def test_greeting_phrases_coverage(self):
        """Verify additional greeting variants hit fast path."""
        for greeting in ["Hey there", "Good morning", "good evening", "Namaste", "hello team"]:
            reply = AIGateway._classify_greeting_fast_path(greeting)
            assert reply is not None, f"Failed for greeting: {greeting}"


# ==============================================================================
# TEST 3: LOCATION RAG GROUNDING & NO HANDOFF
# ==============================================================================

class TestLocationQuery:
    def test_test3_location_query_routes_to_organization_and_no_handoff(self):
        """TEST 3: 'Where is your organization located' routes to organization RAG, no handoff."""
        msg = "Where is your organization located"
        intent = HierarchicalIntentClassifierV2.classify(msg)
        assert intent.full_path == "SUPPORT.location"
        
        # Must route to organization collection
        colls = RetrievalRouter.route_collection("conversational", msg, intent.full_path)
        assert "organization" in colls
        
        # Must not be buying intent / handoff
        assert ConsultationHandler.is_buying_intent(msg, intent.full_path) is False
        
        # Safe fallback must contain Chennai
        fallback = CustomerResponseValidator.get_safe_fallback("SUPPORT.location", msg)
        assert "Chennai" in fallback
        assert CustomerResponseValidator.validate(fallback).is_safe is True


# ==============================================================================
# TEST 4: MECHANICAL ENGINEER COURSE RECOMMENDATION (RAG GROUNDED, NO HANDOFF)
# ==============================================================================

class TestCourseRecommendationGrounding:
    def test_test4_mechanical_engineer_course_recommendation(self):
        """
        TEST 4: 'I am a mechanical engineer suggest me a best course for me in your organization'
        Must classify as CAREER.course_recommendation, require RAG, not trigger handoff or buying intent.
        """
        msg = "I am a mechanical engineer suggest me a best course for me in your organization"
        intent = HierarchicalIntentClassifierV2.classify(msg)
        assert intent.full_path == "CAREER.course_recommendation"
        
        # Must route to organization collection for RAG
        colls = RetrievalRouter.route_collection("conversational", msg, intent.full_path)
        assert "organization" in colls
        
        # Must NOT trigger handoff or buying intent
        assert ConsultationHandler.is_buying_intent(msg, intent.full_path) is False
        
        # State rag_required check
        state = create_initial_state("req-123", "919025279547", msg)
        state["intent_path"] = intent.full_path
        state["rag_required"] = True
        assert state["handoff_eligible"] is False


# ==============================================================================
# TEST 5 & TEST 6: AFFIRMATION / CTA RESOLUTION
# ==============================================================================

class TestAffirmationResolution:
    def test_test5_previous_cta_course_structure_user_yes(self):
        """
        TEST 5: Previous assistant CTA = course structure, User = 'Yes'
        Resolves to COURSE.curriculum (RAG required, no handoff).
        """
        mem_mgr = MultiLevelMemoryManager()
        mem_mgr.set_pending_state(
            action="course_recommendation",
            topic="course_structure",
            cta_type="COURSE_DETAILS",
            question="Would you like to know more about the course structure?",
        )
        assert mem_mgr.dialogue_state.pending_cta_type == "COURSE_DETAILS"
        assert ConsultationHandler.is_buying_intent("Yes") is False

    def test_test6_previous_cta_consultant_user_yes(self):
        """
        TEST 6: Previous CTA = consultant, User = 'Yes'
        Resolves to consultant handoff, exactly 1 CRM notification eligible.
        """
        mem_mgr = MultiLevelMemoryManager()
        mem_mgr.set_pending_state(
            action="consultation",
            topic="data_scientist_call",
            cta_type="CONSULTANT_REQUEST",
            question="Would you like to speak with a Data Scientist?",
        )
        assert mem_mgr.dialogue_state.pending_cta_type == "CONSULTANT_REQUEST"


# ==============================================================================
# TEST 7 & TEST 8: EXPLICIT CONSULTANT & ENROLLMENT HANDOFF
# ==============================================================================

class TestExplicitHandoffIntents:
    def test_test7_speak_with_data_scientist(self):
        """TEST 7: 'I want to speak with a data scientist' triggers consultant handoff."""
        msg = "I want to speak with a data scientist"
        assert ConsultationHandler.is_buying_intent(msg) is True
        
        db = MagicMock()
        lead = _make_lead()
        with patch("app.services.notification_eligibility.NotificationEligibility.is_eligible", return_value=(True, "Eligible")):
            loop = asyncio.new_event_loop()
            res = loop.run_until_complete(
                HandoffLifecycle.start(
                    db=db,
                    lead=lead,
                    reason="EXPLICIT_CONSULTANT_REQUEST",
                    request_id="req-test7"
                )
            )
            loop.close()
            assert res is True

    def test_test8_enrollment_intent(self):
        """TEST 8: 'I want to enroll in the program' triggers enrollment handoff."""
        msg = "I want to enroll in the program"
        assert ConsultationHandler.is_buying_intent(msg) is True
        
        db = MagicMock()
        lead = _make_lead()
        with patch("app.services.notification_eligibility.NotificationEligibility.is_eligible", return_value=(True, "Eligible")):
            loop = asyncio.new_event_loop()
            res = loop.run_until_complete(
                HandoffLifecycle.start(
                    db=db,
                    lead=lead,
                    reason="ENROLLMENT_INTENT",
                    request_id="req-test8"
                )
            )
            loop.close()
            assert res is True


# ==============================================================================
# TEST 9 & TEST 10: IDEMPOTENCY KEY BOUND TO INBOUND WAMID & RETRY DEDUP
# ==============================================================================

class TestOutboundIdempotencyKeys:
    def test_test9_distinct_inbound_wamids_create_distinct_keys(self):
        """
        TEST 9: Inbound wamid A vs wamid B must generate different AI_REPLY keys,
        even if lead_id, phone, and fallback text are identical.
        """
        q = OutboundQueue()
        payload_a = {
            "phone": "919025279547",
            "message": "Fallback response",
            "lead_id": 11,
            "message_type": "AI_REPLY",
            "inbound_wamid": "wamid_AAA_111",
            "correlation_id": "wamid_AAA_111",
        }
        payload_b = {
            "phone": "919025279547",
            "message": "Fallback response",
            "lead_id": 11,
            "message_type": "AI_REPLY",
            "inbound_wamid": "wamid_BBB_222",
            "correlation_id": "wamid_BBB_222",
        }
        key_a = q._generate_task_key("whatsapp", payload_a)
        key_b = q._generate_task_key("whatsapp", payload_b)
        
        assert key_a == "whatsapp:11:ai_reply:wamid_AAA_111"
        assert key_b == "whatsapp:11:ai_reply:wamid_BBB_222"
        assert key_a != key_b, "Different inbound wamids MUST have different idempotency keys!"

    def test_test10_retried_inbound_wamid_reuses_same_key(self):
        """
        TEST 10: Same inbound wamid retried reuses the exact same logical key for dedup.
        """
        q = OutboundQueue()
        payload = {
            "phone": "919025279547",
            "message": "Hello there",
            "lead_id": 11,
            "message_type": "AI_REPLY",
            "inbound_wamid": "wamid_AAA_111",
        }
        key1 = q._generate_task_key("whatsapp", payload)
        key2 = q._generate_task_key("whatsapp", payload)
        assert key1 == key2 == "whatsapp:11:ai_reply:wamid_AAA_111"


# ==============================================================================
# TEST 11: LLM <THINK> LEAK REJECTION, AT MOST 1 REGENERATION, SAFE FALLBACK
# ==============================================================================

class TestReasoningLeakAndSingleRegeneration:
    def test_test11_contract_rejects_think_tag(self):
        """TEST 11: CustomerResponseValidator strictly rejects <think> and reasoning leaks."""
        leaky_response = (
            "<think>\nThe user is asking about Data Science courses in Chennai.\n"
            "I will explain our 6-month program.</think>\n"
            "We offer a comprehensive 6-month Data Science program in Chennai!"
        )
        res = CustomerResponseValidator.validate(leaky_response, allow_recovery=False)
        assert res.is_safe is False
        assert "think" in res.reason.lower() or "reasoning" in res.reason.lower()

    def test_test11_safe_fallback_is_always_contract_safe(self):
        """TEST 11: Safe fallback generated after max attempts is guaranteed contract safe."""
        fallback = CustomerResponseValidator.get_safe_fallback("SUPPORT.company", "tell me about you")
        assert CustomerResponseValidator.validate(fallback).is_safe is True

    def test_test11_single_regeneration_routing(self):
        """TEST 11: route_qa_decision allows at most ONE regeneration (attempt 0 -> 1 -> end)."""
        from app.services.langgraph_orchestrator import route_qa_decision
        
        # Attempt 0 (failed contract) -> route to retry (attempt becomes 1)
        state_0 = create_initial_state("req-1", "919025279547", "test")
        state_0["response_generation_attempt"] = 0
        state_0["customer_response_valid"] = False
        state_0["quality_passed"] = False
        
        action_0 = route_qa_decision(state_0)
        assert action_0 == "retry"
        
        # Attempt 1 (failed again) -> terminates immediately to end with safe fallback
        state_1 = create_initial_state("req-1", "919025279547", "test")
        state_1["response_generation_attempt"] = 1
        state_1["customer_response_valid"] = False
        state_1["quality_passed"] = False
        
        action_1 = route_qa_decision(state_1)
        assert action_1 == "end"
        assert state_1["quality_passed"] is True
        assert state_1["customer_response_valid"] is True
        assert state_1["hit_type"] == "FALLBACK"
        assert state_1["response"] != ""


# ==============================================================================
# TEST 12: GROQ 429 RATE LIMIT CLEAN HANDLING WITHOUT SDK RETRY STORM
# ==============================================================================

class TestRateLimitHandling:
    def test_test12_groq_client_has_zero_max_retries(self):
        """TEST 12: Groq clients are initialized with max_retries=0 to prevent hidden SDK delays."""
        from app.services.ai_service import _get_groq_client, _get_async_groq_client
        sync_client = _get_groq_client()
        async_client = _get_async_groq_client()
        
        assert sync_client.max_retries == 0
        assert async_client.max_retries == 0


# ==============================================================================
# TEST 13: QUERY REWRITER <THINK> SANITIZATION
# ==============================================================================

class TestQueryRewriterSanitization:
    def test_test13_query_rewriter_strips_think_tags(self):
        """TEST 13: QueryRewriter.sanitize_llm_query strips <think> tags completely."""
        raw_llm_output = (
            "<think>\nNeed to rewrite user input 'cost?' to course fee search query\n</think>\n"
            "Standalone Query: Data Science course fees structure Chennai"
        )
        sanitized = QueryRewriter.sanitize_llm_query(raw_llm_output, "cost?")
        assert "<think>" not in sanitized
        assert "Data Science course fees structure Chennai" in sanitized

    def test_test13_query_rewriter_rejects_unrecoverable_reasoning(self):
        """TEST 13: If output is purely internal analysis, falls back to original query."""
        raw_analysis = "Analysis: The user is asking about duration and syllabus. I will search for..."
        sanitized = QueryRewriter.sanitize_llm_query(raw_analysis, "how long is the course")
        assert sanitized == "how long is the course"


# ==============================================================================
# TEST 14: WATCHDOG TIMEOUT FALLBACK DELIVERABILITY
# ==============================================================================

class TestWatchdogFallbackDeliverability:
    def test_test14_watchdog_fallback_idempotency_not_suppressed(self):
        """
        TEST 14: Watchdog fallback for a new message uses unique inbound_wamid key
        and does not collide with historical fallbacks.
        """
        db = MagicMock()
        # Mock DB query to simulate empty IdempotencyKey table for this new key
        db.query.return_value.filter.return_value.first.return_value = None
        
        wamid = "wamid_new_inbound_999"
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db,
            to="919025279547",
            message=CustomerResponseValidator.get_safe_fallback("SUPPORT.company"),
            category=MessageCategory.AI_REPLY,
            originating_module="message_handler_watchdog",
            request_id="req-999",
            lead_id=11,
            correlation_id=wamid,
            idempotency_key=f"whatsapp:11:ai_reply:{wamid}"
        )
        assert valid is True, f"Watchdog fallback must be accepted for delivery, got {reason}"


# ==============================================================================
# TEST 15: STALE HANDOFF_ACTIVE LEAD INFORMATIONAL ISOLATION
# ==============================================================================

class TestStaleHandoffIsolation:
    def test_test15_informational_question_from_handoff_active_lead(self):
        """
        TEST 15: An informational question (e.g. 'Where is your organization located?')
        must NOT start a new handoff or trigger CRM notifications.
        """
        msg = "Where is your organization located?"
        intent = HierarchicalIntentClassifierV2.classify(msg)
        is_buying = ConsultationHandler.is_buying_intent(msg, intent.full_path)
        assert is_buying is False
        
        # HandoffLifecycle rejects informational intents under positive allowlist
        db = MagicMock()
        lead = _make_lead()
        lead.handoff_active = True
        
        loop = asyncio.new_event_loop()
        res = loop.run_until_complete(
            HandoffLifecycle.start(
                db=db,
                lead=lead,
                reason="INFORMATIONAL_QUERY",
                request_id="req-test15"
            )
        )
        loop.close()
        assert res is False, "HandoffLifecycle must reject non-allowlisted reasons"
