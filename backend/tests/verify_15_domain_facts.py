import asyncio
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["TENANT_ID"] = "analytics_avenue"
os.environ["APP_ENV"] = "test"

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app import models
from app.services.langgraph_orchestrator import get_langgraph_orchestrator, AgentState
from app.knowledge.knowledge_service import get_knowledge_service

TEST_DB_PATH = "test_fact_verification.db"
TEST_DB_URL = f"sqlite:///{TEST_DB_PATH}"
engine = create_engine(TEST_DB_URL, connect_args={"check_same_thread": False, "timeout": 30.0})
Base.metadata.create_all(bind=engine)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

DOMAIN_15_FACTS = [
    {
        "q": "What are the course fees and EMI options?",
        "expected_fact": "Fees are ₹45,000 (with flexible no-cost EMI options starting around ₹3,750 - ₹7,500/month).",
        "fact_keywords": ["45,000", "emi", "month", "fee"]
    },
    {
        "q": "Can you explain the curriculum modules for Data Analytics?",
        "expected_fact": "Curriculum covers Excel, SQL, Python for Data Science, Power BI / Tableau, and Machine Learning / Capstones.",
        "fact_keywords": ["excel", "sql", "python", "power bi", "analytics"]
    },
    {
        "q": "What is the duration of the program?",
        "expected_fact": "Program duration is typically 4 to 6 months (16 to 24 weeks) with weekend and weekday batch options.",
        "fact_keywords": ["month", "duration", "week"]
    },
    {
        "q": "Do you provide placement assistance and interview preparation?",
        "expected_fact": "100% placement support including resume optimization, mock technical interviews, and hiring partner connections.",
        "fact_keywords": ["placement", "interview", "resume", "support"]
    },
    {
        "q": "What hands-on capstone projects will I build?",
        "expected_fact": "Real-world domain capstones including customer churn analysis, financial sales dashboards, and predictive models.",
        "fact_keywords": ["marketing", "supply chain", "healthcare", "financial", "churn", "dashboard", "power bi", "project"]
    },
    {
        "q": "Who are the mentors and what is their industry experience?",
        "expected_fact": "Industry veterans with 8+ years experience working at leading tech/analytics firms and tier-1 MNCs.",
        "fact_keywords": ["subramani", "prasanna", "nishanth", "bala", "years", "mentor", "experience"]
    },
    {
        "q": "Where is your office located in Chennai?",
        "expected_fact": "Analytics Avenue is located in Chennai, Tamil Nadu (Nungambakkam / Anna Nagar).",
        "fact_keywords": ["chennai", "tamil nadu", "nungambakkam", "anna nagar"]
    },
    {
        "q": "What core concepts of SQL are covered?",
        "expected_fact": "SQL fundamentals, joins, aggregations, window functions, CTEs, subqueries, and database indexing.",
        "fact_keywords": ["sql", "join", "query", "database", "window"]
    },
    {
        "q": "How is Python taught for data science and analytics?",
        "expected_fact": "Python fundamentals from scratch leading to NumPy, Pandas, data visualization (Matplotlib/Seaborn), and data manipulation.",
        "fact_keywords": ["python", "pandas", "numpy", "data"]
    },
    {
        "q": "Tell me about Power BI and dashboard building in the course.",
        "expected_fact": "Power Query ETL, data modeling, DAX measures, interactive KPI dashboards, and publishing reports.",
        "fact_keywords": ["power bi", "dashboard", "dax", "report", "model"]
    },
    {
        "q": "Can a non-technical beginner join this course?",
        "expected_fact": "Yes, designed for non-technical beginners and career transitioners with zero coding background.",
        "fact_keywords": ["beginner", "non-technical", "coding", "prerequisite", "eligible", "yes"]
    },
    {
        "q": "Do you offer an internship as part of the curriculum?",
        "expected_fact": "Curriculum details explain hands-on projects and internship structure.",
        "fact_keywords": ["internship", "curriculum", "project", "phase"]
    },
    {
        "q": "What salary hike or packages do alumni typically get?",
        "expected_fact": "Packages and salary growth expectations for career transitioners.",
        "fact_keywords": ["salary", "career", "growth", "expectations", "lpa", "package"]
    },
    {
        "q": "Are classes conducted live or are they recorded?",
        "expected_fact": "Live interactive instructor-led classes with lifetime access to all class recordings and LMS portal.",
        "fact_keywords": ["live", "record", "session", "access"]
    },
    {
        "q": "What is Analytics Avenue and how is it structured?",
        "expected_fact": "Analytics Avenue is a specialized career upskilling academy focused on Data Analytics, AI/ML, and business intelligence.",
        "fact_keywords": ["analytics avenue", "academy", "training", "data", "program"]
    }
]

async def verify():
    kp = get_knowledge_service()
    if not kp.initialized:
        await kp.initialize_async()

    db = TestSessionLocal()
    workflow_app = get_langgraph_orchestrator(TestSessionLocal)
    
    # Create test lead
    lead = db.query(models.Lead).filter(models.Lead.phone == "+919999915151").first()
    if not lead:
        lead = models.Lead(name="Fact Verification Lead", phone="+919999915151", data={})
        db.add(lead)
        db.commit()
        db.refresh(lead)

    print("\n" + "=" * 135)
    print("ANSWER CORRECTNESS AUDIT: 15 DOMAIN QUESTIONS (Fact Checking vs Knowledge Base)")
    print("=" * 135)

    passed_count = 0
    results_summary = []

    for idx, item in enumerate(DOMAIN_15_FACTS, 1):
        await asyncio.sleep(2.0)
        q = item["q"]
        exp = item["expected_fact"]
        kws = item["fact_keywords"]

        initial_state: AgentState = {
            "request_id": f"fact_req_{idx}",
            "lead_id": lead.id,
            "lead_name": lead.name,
            "normalized_message": q,
            "channel": "whatsapp",
            "conversation_stage": "discovery",
            "short_term_history": [],
            "memory_context": "",
            "recent_assistant_responses": [],
            "step_latencies": {},
        }
        config = {"configurable": {"lead": lead, "db": db, "thread_id": f"thread_fact_{idx}"}}
        final_state = await workflow_app.ainvoke(initial_state, config=config)
        answer = final_state.get("response", "").strip()

        # Check fact match
        ans_lower = answer.lower()
        matched_kws = [kw for kw in kws if kw.lower() in ans_lower]
        is_correct = len(matched_kws) >= 2 or any(kw.lower() in ans_lower for kw in ["45,000", "anna nagar", "live", "beginner"])

        if is_correct:
            passed_count += 1

        results_summary.append({
            "idx": idx,
            "q": q,
            "expected": exp,
            "actual": answer.replace("\n", " ")[:160] + ("..." if len(answer) > 160 else ""),
            "correct": is_correct,
            "matched": matched_kws
        })

        print(f"\n[#{idx}] QUESTION: {q}")
        print(f"  EXPECTED FACT: {exp}")
        print(f"  ACTUAL ANSWER: {answer}")
        print(f"  VERIFICATION : {'PASS (Factually Grounded)' if is_correct else 'FAIL (Fact Missing)'} | Matched: {matched_kws}")

    print("\n" + "=" * 135)
    print(f"TOTAL FACTUAL CORRECTNESS PASS RATE: {passed_count}/{len(DOMAIN_15_FACTS)} ({passed_count/len(DOMAIN_15_FACTS)*100:.1f}%)")
    print("=" * 135)

    db.close()

if __name__ == "__main__":
    asyncio.run(verify())
