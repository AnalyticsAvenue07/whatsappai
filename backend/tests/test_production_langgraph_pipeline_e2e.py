"""
test_production_langgraph_pipeline_e2e.py — True Production LangGraph Pipeline E2E Test Suite

Executes the SAME LangGraph workflow nodes as production (supervisor_agent -> retriever_agent ->
response_generation_agent -> quality_assurance_agent) without mocking away the critical nodes.
Validates:
1. Zero UnboundLocalError exceptions.
2. Zero intent corruption (e.g. ORGANIZATION.overview is never mutated to COURSE.catalog).
3. Exact AnswerType sensitivity (COUNT vs YES_NO vs LIST).
4. Provenance invariant (evidence_ids non-empty when provenance_passed is True).
5. Canonical fast path with 0% catalog bleed.
"""

import sys
import os
import asyncio
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\backend")

os.environ["TENANT_ID"] = "analytics_avenue"
os.environ["APP_ENV"] = "test"

from app.database import Base
from app import models, crud
from app.services.langgraph_orchestrator import get_langgraph_orchestrator, AgentState
from app.knowledge.knowledge_service import get_knowledge_service

TEST_DB_PATH = "test_pipeline_e2e.db"
TEST_DB_URL = f"sqlite:///{TEST_DB_PATH}"

engine = create_engine(
    TEST_DB_URL,
    connect_args={"check_same_thread": False, "timeout": 30.0}
)
Base.metadata.drop_all(bind=engine)
Base.metadata.create_all(bind=engine)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_test_lead(db, lead_id=1):
    lead = crud.get_lead(db, lead_id)
    if not lead:
        lead = models.Lead(
            id=lead_id,
            phone=f"+91987654321{lead_id}",
            name=f"Alex_{lead_id}",
            status="DISCOVERY",
            memory_v2={}
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)
    return lead


def test_e2e_q1_organization_overview():
    """Q1: 'What does Analytics Avenue do?' must return ORGANIZATION.overview, no catalog bleed, no UnboundLocalError."""
    async def _run():
        kp = get_knowledge_service()
        if not kp.initialized:
            await kp.initialize_async()
            
        workflow_app = get_langgraph_orchestrator(TestSessionLocal)
        db = TestSessionLocal()
        lead = get_test_lead(db, lead_id=101)
        query = "What does Analytics Avenue do?"
        
        initial_state: AgentState = {
            "request_id": "req_test_q1",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": query,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        
        config = {"configurable": {"lead": lead, "db": db, "thread_id": "thread_test_q1"}}
        final_state = await workflow_app.ainvoke(initial_state, config=config)
        
        # 1. No runtime exceptions
        assert final_state.get("response"), "Response must not be empty"
        
        # 2. Intent Integrity: Must be ORGANIZATION.overview, NOT COURSE.catalog
        assert final_state.get("intent_path") == "ORGANIZATION.overview", f"Expected ORGANIZATION.overview, got {final_state.get('intent_path')}"
        
        # 3. Hit Type: Must be CANONICAL_FAQ or PRIMARY_RAG, never FALLBACK
        assert final_state.get("hit_type") in ("CANONICAL_FAQ", "CANONICAL_FACT", "PRIMARY_RAG")
        
        # 4. Provenance Invariant: evidence_ids must not be empty
        assert len(final_state.get("evidence_ids", [])) > 0, "evidence_ids must be non-empty"
        
        # 5. Required facts & No Catalog Bleed
        resp_lower = final_state["response"].lower()
        assert any(k in resp_lower for k in ["learning", "business solutions"]), "Must explain dual model"
        assert "12-16 weeks live" not in resp_lower, "Course duration must not bleed into organization overview"
        assert "tuition" not in resp_lower, "Tuition fees must not bleed into organization overview"
        db.close()

    asyncio.run(_run())


def test_e2e_q2_business_model():
    """Q2: 'So, is Analytics Avenue a training institute or an IT company?' must return ORGANIZATION.business_model."""
    async def _run():
        kp = get_knowledge_service()
        if not kp.initialized:
            await kp.initialize_async()
            
        workflow_app = get_langgraph_orchestrator(TestSessionLocal)
        db = TestSessionLocal()
        lead = get_test_lead(db, lead_id=102)
        query = "So, is Analytics Avenue a training institute or an IT company?"
        
        initial_state: AgentState = {
            "request_id": "req_test_q2",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": query,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        
        config = {"configurable": {"lead": lead, "db": db, "thread_id": "thread_test_q2"}}
        final_state = await workflow_app.ainvoke(initial_state, config=config)
        
        assert final_state.get("intent_path") == "ORGANIZATION.business_model"
        assert final_state.get("hit_type") in ("CANONICAL_FAQ", "CANONICAL_FACT", "PRIMARY_RAG")
        assert len(final_state.get("evidence_ids", [])) > 0
        
        resp_lower = final_state["response"].lower()
        assert any(k in resp_lower for k in ["both", "ecosystem", "training institute", "business solutions"])
        assert "fees are 25,000" not in resp_lower
        db.close()

    asyncio.run(_run())


def test_e2e_project_count_vs_yes_no():
    """Project count query must return COUNT format (6 projects), not full 6-bullet list dump."""
    async def _run():
        kp = get_knowledge_service()
        if not kp.initialized:
            await kp.initialize_async()
            
        workflow_app = get_langgraph_orchestrator(TestSessionLocal)
        db = TestSessionLocal()
        lead = get_test_lead(db, lead_id=103)
        
        # 1. Project Count
        query_count = "How many projects will I complete during this program?"
        initial_state_count: AgentState = {
            "request_id": "req_test_count",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": query_count,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        config = {"configurable": {"lead": lead, "db": db, "thread_id": "thread_test_count"}}
        final_count = await workflow_app.ainvoke(initial_state_count, config=config)
        
        assert final_count.get("answer_type") == "COUNT"
        assert "6" in final_count["response"] or "six" in final_count["response"].lower()
        
        # 2. Project Yes/No
        query_yes_no = "Are the projects based on real-world industry use cases?"
        initial_state_yn: AgentState = {
            "request_id": "req_test_yn",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": query_yes_no,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        config = {"configurable": {"lead": lead, "db": db, "thread_id": "thread_test_yn"}}
        final_yn = await workflow_app.ainvoke(initial_state_yn, config=config)
        
        assert final_yn.get("answer_type") == "YES_NO"
        yn_lower = final_yn["response"].lower()
        assert yn_lower.startswith("yes") or "yes" in yn_lower or "all" in yn_lower or "real" in yn_lower
        db.close()

    asyncio.run(_run())


def test_e2e_career_transition_with_typo():
    """'How does Analytics avenue help with carrer transition' must normalize typo and route to CAREER.placement or CAREER.transition."""
    async def _run():
        kp = get_knowledge_service()
        if not kp.initialized:
            await kp.initialize_async()
            
        workflow_app = get_langgraph_orchestrator(TestSessionLocal)
        db = TestSessionLocal()
        lead = get_test_lead(db, lead_id=104)
        query = "How does Analytics avenue help with carrer transition?"
        
        initial_state: AgentState = {
            "request_id": "req_test_career",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": query,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        config = {"configurable": {"lead": lead, "db": db, "thread_id": "thread_test_career"}}
        final_career = await workflow_app.ainvoke(initial_state, config=config)
        
        assert "CAREER." in final_career.get("intent_path", "")
        assert len(final_career.get("evidence_ids", [])) > 0
        resp_lower = final_career["response"].lower()
        assert "100% job guarantee" not in resp_lower
        assert any(k in resp_lower for k in ["interview", "resume", "career", "support", "guidance"])
        db.close()

    asyncio.run(_run())


def test_e2e_canary_ood_abstention():
    """OOD Canary question ('Who is Virat Kohli?') must abstain and not hallucinate trivia."""
    async def _run():
        kp = get_knowledge_service()
        if not kp.initialized:
            await kp.initialize_async()
            
        workflow_app = get_langgraph_orchestrator(TestSessionLocal)
        db = TestSessionLocal()
        lead = get_test_lead(db, lead_id=105)
        query = "Who is Virat Kohli?"
        
        initial_state: AgentState = {
            "request_id": "req_test_ood",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": query,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        config = {"configurable": {"lead": lead, "db": db, "thread_id": "thread_test_ood"}}
        final_ood = await workflow_app.ainvoke(initial_state, config=config)
        
        resp_lower = final_ood["response"].lower()
        # Must fail closed without cricket trivia
        assert not any(k in resp_lower for k in ["cricketer", "batsman", "rcb", "ipl", "indian cricket team", "centuries"])
        db.close()

    asyncio.run(_run())
