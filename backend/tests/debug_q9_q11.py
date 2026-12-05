import asyncio
import os
import sys
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["TENANT_ID"] = "analytics_avenue"
os.environ["APP_ENV"] = "test"

from app.database import Base
from app import models
from app.services.langgraph_orchestrator import get_langgraph_orchestrator, AgentState

async def check():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    lead = models.Lead(name="Test", phone="+919999915151", data={})
    db.add(lead)
    db.commit()
    
    app = get_langgraph_orchestrator(Session)
    for q in ["How is Python taught for data science and analytics?", "Can a non-technical beginner join this course?"]:
        st = {
            "request_id": "req_chk", "lead_id": lead.id, "lead_name": lead.name,
            "normalized_message": q, "channel": "whatsapp", "conversation_stage": "discovery",
            "short_term_history": [], "memory_context": "", "recent_assistant_responses": [], "step_latencies": {}
        }
        res = await app.ainvoke(st, config={"configurable": {"lead": lead, "db": db, "thread_id": "t"}})
        print(f"Q: {q}")
        print(f"Intent: {res.get('intent_path')} | HitType: {res.get('hit_type')} | RAG: {res.get('rag_score')} | Suff: {res.get('evidence_sufficient')}")
        print(f"Fallback reason: {res.get('fallback_reason')} | Early exit: {res.get('early_exit_reason')}")
        print(f"Ans: {res.get('response')}\n")

if __name__ == "__main__":
    asyncio.run(check())
