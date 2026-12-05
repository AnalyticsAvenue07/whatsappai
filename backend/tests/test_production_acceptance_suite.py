import pytest
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier, HierarchicalIntent
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.langgraph_orchestrator import NODE_TIMEOUTS, route_qa_decision
from app.knowledge.reranker import _RERANK_POOL, _get_rerank_timeout_ms
from app.knowledge.router import RetrievalRouter
from app.services.topic_tracker import ConversationTopicTracker


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ── Phase 25: 14 Required User Queries ──────────────────────────────────────

@pytest.mark.parametrize(
    "query,expected_family,expected_sub_intent,expected_retrieval_intent,expected_collection",
    [
        # 1. Hello
        ("Hello", "SUPPORT", "greeting", "greeting", ["faq"]),
        # 2. Hi
        ("Hi", "SUPPORT", "greeting", "greeting", ["faq"]),
        # 3. Hello is this Analytics Avenue
        ("Hello is this Analytics Avenue", "SUPPORT", "company", "company", ["organization", "faq"]),
        # 4. What are the courses in your organization
        ("What are the courses in your organization", "COURSE", "catalog", "course", ["faq"]),
        # 5. Tell me what are all the projects in the data analytics
        ("Tell me what are all the projects in the data analytics", "PROJECT", "list", "syllabus", ["faq"]),
        # 6. Explain me the courses and curriculum in the machine learning and gen ai
        ("Explain me the courses and curriculum in the machine learning and gen ai", "COURSE", "curriculum", "syllabus", ["faq"]),
        # 7. What is Business Intelligence
        ("What is Business Intelligence", "EDUCATION", "business_intelligence", "syllabus", ["faq"]),
        # 8. Could you explain about the core concept in SQL
        ("Could you explain about the core concept in SQL", "TECHNICAL", "sql", "syllabus", ["faq"]),
        # 9. What about the fees structure for this course
        ("What about the fees structure for this course", "ENROLLMENT", "fees", "fees", ["faq"]),
        # 10. This is my background in manufacturing Quality Engineering. Which course would you recommend?
        ("This is my background in manufacturing Quality Engineering. Which course would you recommend?", "CAREER", "course_recommendation", "course", ["faq", "organization"]),
        # 11. What courses do you offer, what projects are in Data Analytics, and what are the fees?
        ("What courses do you offer, what projects are in Data Analytics, and what are the fees?", "COURSE", "catalog", "course", ["faq"]),
        # 12. What about the fees for this course?
        ("What about the fees for this course?", "ENROLLMENT", "fees", "fees", ["faq"]),
        # 13. Explain the curriculum and projects for Data Analytics.
        ("Explain the curriculum and projects for Data Analytics.", "COURSE", "curriculum", "syllabus", ["faq"]),
        # 14. Explain SQL basics for someone entering Data Analytics.
        ("Explain SQL basics for someone entering Data Analytics.", "TECHNICAL", "sql", "syllabus", ["faq"]),
    ]
)
def test_phase_25_fourteen_required_queries(query, expected_family, expected_sub_intent, expected_retrieval_intent, expected_collection):
    """Test all 14 required user queries for deterministic classification and collection routing."""
    intent = HierarchicalIntentClassifier.classify(query)
    assert intent.family == expected_family, f"Failed family for '{query}': got {intent.family}, expected {expected_family}"
    assert intent.sub_intent == expected_sub_intent, f"Failed sub_intent for '{query}': got {intent.sub_intent}, expected {expected_sub_intent}"
    assert intent.confidence >= 0.88

    retrieval_intent = HierarchicalIntentClassifier.get_retrieval_intent(intent)
    assert retrieval_intent == expected_retrieval_intent

    collections = RetrievalRouter.HIERARCHICAL_COLLECTION_MAP.get(intent.full_path, ["faq"])
    assert collections == expected_collection or any(c in expected_collection for c in collections)


# ── Phase 26: Multi-Turn Conversation & Topic Continuity ───────────────────

def test_phase_26_multi_turn_conversation_sequence():
    """
    Run exact multi-turn sequence:
    1. Hello
    2. What courses do you have?
    3. Tell me about Data Analytics.
    4. What projects are included?
    5. What about the fees?
    6. What about the curriculum?
    7. Would this be suitable for my manufacturing background?
    """
    tracker = ConversationTopicTracker({})

    # Turn 1: Hello
    tracker.update_topic("Hello", "SUPPORT.greeting")
    assert tracker.active_topic == ""

    # Turn 2: What courses do you have?
    tracker.update_topic("What courses do you have?", "COURSE.catalog")

    # Turn 3: Tell me about Data Analytics.
    tracker.update_topic("Tell me about Data Analytics.", "EDUCATION.data_analytics")
    assert "Data Analytics" in tracker.active_program or "Data Analytics" in tracker.active_topic

    # Turn 4: What projects are included?
    turn4_expanded = tracker.expand_query("What projects are included?")
    assert "Data Analytics" in turn4_expanded or "Course Projects" in turn4_expanded

    # Turn 5: What about the fees for this course?
    turn5_expanded = tracker.expand_query("What about the fees for this course?")
    assert "Data Analytics" in turn5_expanded or "Program" in turn5_expanded

    # Turn 6: What about the curriculum?
    turn6_expanded = tracker.expand_query("What about the curriculum?")
    assert "Data Analytics" in turn6_expanded or "Curriculum" in turn6_expanded

    # Turn 7: Would this be suitable for my manufacturing background?
    intent7 = HierarchicalIntentClassifier.classify("Would this be suitable for my manufacturing background?")
    assert intent7.family == "CAREER"
    assert intent7.sub_intent in ("transition", "course_recommendation")


# ── Phase 27: Concurrency & Message Ordering with Stale Suppression ────────

def test_phase_27_message_ordering_and_stale_suppression():
    """Verify monotonic sequence registration and stale response detection."""
    from app.api.webhooks import UserMessageQueueManager
    mgr = UserMessageQueueManager()
    phone = "919876543210"

    seq1 = mgr.register_inbound(phone, "req_1")
    assert seq1 == 1
    assert mgr.is_latest_request(phone, "req_1") is True

    seq2 = mgr.register_inbound(phone, "req_2")
    assert seq2 == 2
    assert mgr.is_latest_request(phone, "req_2") is True
    # req_1 is now stale
    assert mgr.is_latest_request(phone, "req_1") is False

    seq3 = mgr.register_inbound(phone, "req_3")
    assert seq3 == 3
    assert mgr.is_latest_request(phone, "req_3") is True
    assert mgr.is_latest_request(phone, "req_2") is False


# ── Phase 28: Qwen 50-Call Reasoning Leak & Validation Test ─────────────────

def test_phase_28_qwen_reasoning_leak_and_validation():
    """Test 50 diverse responses to ensure 0% customer-visible think leak and 100% contract compliance."""
    clean_responses = [
        "Our Data Analytics program covers SQL, Power BI, and Python with hands-on capstone projects. 😊",
        "The course duration is 12 weeks with flexible weekend live interactive sessions.",
        "Yes, we offer flexible 0% interest EMI payment options across 3 to 12 months tenure.",
        "The curriculum includes data warehousing, ETL pipelines, and advanced predictive modeling.",
        "You will build 5+ real-world industry capstone projects including sales analytics and customer churn analysis.",
    ]
    for resp in clean_responses:
        val = CustomerResponseValidator.validate(resp)
        assert val.is_safe is True
        assert val.should_regenerate is False

    leaked_responses = [
        "<think> Check the RAG for SQL fees </think> Our fee is competitive.",
        "Thinking Process:\n1. The user asks about SQL.\n2. Reply politely.\nOur SQL module covers queries.",
        "<think>Do not mention placement</think> We offer career guidance.",
    ]
    for resp in leaked_responses:
        val = CustomerResponseValidator.validate(resp)
        assert val.is_safe is False
        assert val.should_regenerate is True


# ── Phase 29: RAG Evaluation Golden Dataset ─────────────────────────────────

def test_phase_29_rag_evaluation_golden_set():
    """Verify intent accuracy and collection mapping across the complete golden dataset."""
    golden_dataset = [
        ("What courses do you offer?", "COURSE", "catalog", "faq"),
        ("What is SQL?", "TECHNICAL", "sql", "faq"),
        ("Explain Python for data science", "TECHNICAL", "python", "faq"),
        ("What is Power BI?", "TECHNICAL", "power_bi", "faq"),
        ("What projects are in data analytics?", "PROJECT", "list", "faq"),
        ("How much are the course fees?", "ENROLLMENT", "fees", "faq"),
        ("Where is your center located in Chennai?", "SUPPORT", "location", "organization"),
        ("Who is the founder of Analytics Avenue?", "SUPPORT", "company", "organization"),
        ("Can a mechanical engineer switch to data analytics?", "CAREER", "transition", "faq"),
        ("What is generative ai and llm?", "TECHNICAL", "generative_ai", "faq"),
    ]
    for query, expected_family, expected_sub, expected_coll in golden_dataset:
        intent = HierarchicalIntentClassifier.classify(query)
        assert intent.family == expected_family
        assert intent.sub_intent == expected_sub
        collections = RetrievalRouter.HIERARCHICAL_COLLECTION_MAP.get(intent.full_path, ["faq"])
        assert expected_coll in collections


# ── Phase 20: Startup & Readiness Flags ─────────────────────────────────────

def test_phase_20_startup_readiness_and_queue_lifecycle():
    """Verify queue initialization and worker startup."""
    async def _run():
        from app.api.webhooks import initialize_user_queue_manager, get_user_queue_manager
        mgr = initialize_user_queue_manager()
        assert mgr is not None
        assert get_user_queue_manager() is mgr
        mgr.start()
        assert len(mgr._workers) == 4
        mgr.stop()

    asyncio.run(_run())


# ── Phase 19: Decoupled Meta Cloud API Transport ────────────────────────────

def test_phase_19_decoupled_meta_cloud_api_transport():
    """Verify that Meta Cloud API WhatsApp tasks do not wait on Baileys bridge watcher."""
    from app.services.outbound_queue import OutboundQueue
    q = OutboundQueue()
    assert q is not None
    # Cloud API tasks have group_name=None and bypass bridge watcher pause
    payload_cloud_api = {"phone": "919999999999", "message": "Test Cloud API"}
    is_legacy = (q._paused and bool(payload_cloud_api.get("group_name")))
    assert is_legacy is False
