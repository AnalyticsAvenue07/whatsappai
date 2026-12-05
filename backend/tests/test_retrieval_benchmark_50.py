"""
test_retrieval_benchmark_50.py — Production RAG Retrieval Benchmark (50 Golden Production Queries)

Measures:
- Recall@1, Recall@3, Recall@5, Recall@10
- MRR (Mean Reciprocal Rank)
- nDCG (Normalized Discounted Cumulative Gain)
- Evidence Precision & Requirement Coverage
"""

import math
import pytest
from typing import List, Dict, Any
from app.knowledge.knowledge_service import get_knowledge_service
from app.knowledge.resolved_query import QueryResolutionEngine, extract_requirements
from app.knowledge.evidence_selector import EvidenceSelector


BENCHMARK_50_QUERIES = [
    # ── 1. Program Fees & Financials (1-6) ──
    {"id": "Q01", "query": "What is the fee for the Generative AI course?", "target_terms": ["45,000", "fee", "gst", "inr", "emi"], "category": "fees"},
    {"id": "Q02", "query": "Can I pay the program fee in monthly EMI installments?", "target_terms": ["emi", "installment", "no-cost", "options"], "category": "fees"},
    {"id": "Q03", "query": "Is there any scholarship or early bird discount on course fees?", "target_terms": ["scholarship", "discount", "fee", "financial"], "category": "fees"},
    {"id": "Q04", "query": "What is the total cost including GST?", "target_terms": ["45,000", "gst", "fee", "tax"], "category": "fees"},
    {"id": "Q05", "query": "How much do I need to pay upfront for registration?", "target_terms": ["fee", "registration", "payment", "enrollment"], "category": "fees"},
    {"id": "Q06", "query": "What are the payment options for joining?", "target_terms": ["emi", "payment", "fee", "options"], "category": "fees"},

    # ── 2. Onboarding & Enrollment Process (7-11) ──
    {"id": "Q07", "query": "How to join the program?", "target_terms": ["shortlisted", "aspirants", "enroll", "registration", "application"], "category": "onboarding"},
    {"id": "Q08", "query": "What is the procedure to join the program?", "target_terms": ["shortlisted", "aspirants", "process", "steps", "application"], "category": "onboarding"},
    {"id": "Q09", "query": "Where can I find the application form?", "target_terms": ["application", "form", "shortlisted", "aspirants", "enroll"], "category": "onboarding"},
    {"id": "Q10", "query": "What happens after I submit my application?", "target_terms": ["shortlisted", "counselor", "consultation", "onboarding"], "category": "onboarding"},
    {"id": "Q11", "query": "How do I register for the upcoming batch?", "target_terms": ["shortlisted", "batch", "register", "enrollment"], "category": "onboarding"},

    # ── 3. Eligibility & Prerequisites (12-16) ──
    {"id": "Q12", "query": "Who can join the program?", "target_terms": ["freshers", "working professionals", "eligibility", "anyone", "background"], "category": "eligibility"},
    {"id": "Q13", "query": "Am I eligible if I do not have a computer science degree?", "target_terms": ["non-tech", "background", "freshers", "eligibility", "degree"], "category": "eligibility"},
    {"id": "Q14", "query": "Can working professionals with career gaps join?", "target_terms": ["gap", "career gap", "working professionals", "freshers"], "category": "eligibility"},
    {"id": "Q15", "query": "Are freshers eligible for this AI course?", "target_terms": ["freshers", "graduates", "eligible", "eligibility"], "category": "eligibility"},
    {"id": "Q16", "query": "Do I need prior coding experience in Python?", "target_terms": ["prerequisites", "python", "foundation", "from scratch", "beginner"], "category": "eligibility"},

    # ── 4. Learning Format, Mode & Schedule (17-21) ──
    {"id": "Q17", "query": "What is the learning mode for this course?", "target_terms": ["live online", "saturday", "weekend", "sessions", "interactive"], "category": "mode"},
    {"id": "Q18", "query": "Are the sessions live or pre-recorded?", "target_terms": ["live", "saturday", "online", "weekly"], "category": "mode"},
    {"id": "Q19", "query": "What if I miss a live class, do I get recordings?", "target_terms": ["recording", "recordings", "portal", "lms", "access"], "category": "mode"},
    {"id": "Q20", "query": "What is the total duration of the program?", "target_terms": ["16 weeks", "duration", "weeks", "months"], "category": "mode"},
    {"id": "Q21", "query": "What time are the weekend classes held?", "target_terms": ["saturday", "weekend", "sessions", "timing", "live"], "category": "mode"},

    # ── 5. Curriculum Phase 1: Data Analytics (22-26) ──
    {"id": "Q22", "query": "What is covered in the Data Analytics module?", "target_terms": ["excel", "sql", "power bi", "eda", "analytics", "phase 1"], "category": "curriculum_p1"},
    {"id": "Q23", "query": "Do you teach SQL and MySQL from basics?", "target_terms": ["sql", "mysql", "queries", "database", "joins"], "category": "curriculum_p1"},
    {"id": "Q24", "query": "Will I learn Power BI and DAX formulas?", "target_terms": ["power bi", "dax", "dashboard", "visualization"], "category": "curriculum_p1"},
    {"id": "Q25", "query": "What Python libraries are taught for analytics?", "target_terms": ["python", "pandas", "numpy", "eda", "seaborn"], "category": "curriculum_p1"},
    {"id": "Q26", "query": "How many projects are included in Phase 1?", "target_terms": ["6", "projects", "analytics", "phase 1"], "category": "curriculum_p1"},

    # ── 6. Curriculum Phase 2: Machine Learning (27-31) ──
    {"id": "Q27", "query": "What machine learning algorithms are included?", "target_terms": ["regression", "classification", "clustering", "supervised", "xgboost"], "category": "curriculum_p2"},
    {"id": "Q28", "query": "Do you cover feature engineering and hyperparameter tuning?", "target_terms": ["feature engineering", "tuning", "hyperparameter", "preprocessing"], "category": "curriculum_p2"},
    {"id": "Q29", "query": "Will we deploy machine learning models to APIs?", "target_terms": ["fastapi", "deploy", "serving", "api", "production"], "category": "curriculum_p2"},
    {"id": "Q30", "query": "Is Scikit-Learn taught in the ML phase?", "target_terms": ["scikit-learn", "sklearn", "python", "machine learning"], "category": "curriculum_p2"},
    {"id": "Q31", "query": "What predictive projects do we build in Phase 2?", "target_terms": ["churn", "predictive", "credit risk", "maintenance"], "category": "curriculum_p2"},

    # ── 7. Curriculum Phase 3: Generative AI & Agents (32-36) ──
    {"id": "Q32", "query": "What Generative AI topics are covered?", "target_terms": ["llm", "transformers", "rag", "langchain", "langgraph", "agents"], "category": "curriculum_p3"},
    {"id": "Q33", "query": "Do you teach LangGraph and multi-agent workflows?", "target_terms": ["langgraph", "agents", "multi-agent", "workflows", "autonomous"], "category": "curriculum_p3"},
    {"id": "Q34", "query": "What vector databases are used for RAG?", "target_terms": ["faiss", "chromadb", "vector", "retrieval", "embeddings"], "category": "curriculum_p3"},
    {"id": "Q35", "query": "Is model fine-tuning like LoRA and PEFT included?", "target_terms": ["peft", "lora", "fine-tuning", "tuning", "llms"], "category": "curriculum_p3"},
    {"id": "Q36", "query": "Can I build enterprise AI agents in this course?", "target_terms": ["enterprise", "agents", "langgraph", "rag", "ai"], "category": "curriculum_p3"},

    # ── 8. Real-World Projects & Capstones (37-40) ──
    {"id": "Q37", "query": "What kind of capstone projects will I complete?", "target_terms": ["capstone", "projects", "industry", "portfolio", "real-world"], "category": "projects"},
    {"id": "Q38", "query": "Are the projects based on real industry data?", "target_terms": ["industry", "retail", "bfsi", "healthcare", "production"], "category": "projects"},
    {"id": "Q39", "query": "Can I showcase these projects on my GitHub and resume?", "target_terms": ["portfolio", "github", "resume", "projects", "practical"], "category": "projects"},
    {"id": "Q40", "query": "How many total hands-on projects are in the curriculum?", "target_terms": ["projects", "hands-on", "capstone", "portfolio"], "category": "projects"},

    # ── 9. Career Transition & Domain Switch (41-43) ──
    {"id": "Q41", "query": "How do you help me in my career transition?", "target_terms": ["transition", "domains", "skill upgrade", "9+", "portfolio", "guidance"], "category": "transition"},
    {"id": "Q42", "query": "Can someone from mechanical or civil engineering switch to AI?", "target_terms": ["transition", "non-tech", "domains", "background", "switch"], "category": "transition"},
    {"id": "Q43", "query": "I have a 3-year career gap, will this program help me restart?", "target_terms": ["career gap", "restart", "transition", "portfolio", "confidence"], "category": "transition"},

    # ── 10. Placement Support & Modes (44-46) ──
    {"id": "Q44", "query": "What placement support do you provide?", "target_terms": ["placement", "referral", "corporate", "assistance", "support"], "category": "placement"},
    {"id": "Q45", "query": "What are the 3 placement channels?", "target_terms": ["referral network", "corporate drives", "career assistance", "placement"], "category": "placement"},
    {"id": "Q46", "query": "Do you provide mock interviews and resume reviews?", "target_terms": ["mock interview", "resume", "interview prep", "linkedin"], "category": "placement"},

    # ── 11. Organization, Brand & Location (47-48) ──
    {"id": "Q47", "query": "Tell me about Analytics Avenue and its mission?", "target_terms": ["analytics avenue", "every home", "every industry", "upskillindia", "edtech"], "category": "organization"},
    {"id": "Q48", "query": "Where is your office located?", "target_terms": ["chennai", "tamil nadu", "office", "headquarters"], "category": "organization"},

    # ── 12. Mentors & Consultation (49-50) ──
    {"id": "Q49", "query": "Who are the mentors teaching the courses?", "target_terms": ["data scientists", "practitioners", "faculty", "industry", "experience"], "category": "mentors"},
    {"id": "Q50", "query": "May I know why should I need to attend the consultation?", "target_terms": ["consultation", "counselor", "profile", "career", "guidance"], "category": "consultation"},
]


@pytest.mark.asyncio
async def test_retrieval_benchmark_50_production_queries():
    """Run all 50 production golden queries and compute official RAG metrics."""
    ks = get_knowledge_service()
    if not ks.initialized:
        await ks.initialize_async()

    r1_hits = 0
    r3_hits = 0
    r5_hits = 0
    r10_hits = 0
    reciprocal_ranks = []
    dcg_scores = []
    evidence_precisions = []

    for item in BENCHMARK_50_QUERIES:
        qid = item["id"]
        q_text = item["query"]
        targets = item["target_terms"]

        res = await ks.retrieve_context_async(
            query=q_text,
            source="conversational",
            request_id=f"bench_{qid}",
            intent_confidence=1.0,
        )

        chunks = res.get("final_chunks", [])
        ret_texts = [
            (c.get("canonical_answer") or c.get("text") or c.get("content") or c.get("page_content") or "").lower()
            for c in chunks
        ]

        # Determine rank of first relevant chunk
        first_relevant_rank = None
        relevant_chunks_count = 0

        for rank, chunk_txt in enumerate(ret_texts, start=1):
            is_match = any(t.lower() in chunk_txt for t in targets)
            if is_match:
                relevant_chunks_count += 1
                if first_relevant_rank is None:
                    first_relevant_rank = rank

        # Compute recall at K
        if first_relevant_rank is not None:
            if first_relevant_rank <= 1:
                r1_hits += 1
            if first_relevant_rank <= 3:
                r3_hits += 1
            if first_relevant_rank <= 5:
                r5_hits += 1
            if first_relevant_rank <= 10:
                r10_hits += 1
            reciprocal_ranks.append(1.0 / first_relevant_rank)
            dcg_scores.append(1.0 / math.log2(first_relevant_rank + 1))
        else:
            reciprocal_ranks.append(0.0)
            dcg_scores.append(0.0)

        # Precision of top-5 retrieved chunks
        prec = (relevant_chunks_count / min(len(ret_texts), 5)) if ret_texts else 0.0
        evidence_precisions.append(prec)

    n_total = len(BENCHMARK_50_QUERIES)
    recall_1 = r1_hits / n_total
    recall_3 = r3_hits / n_total
    recall_5 = r5_hits / n_total
    recall_10 = r10_hits / n_total
    mrr = sum(reciprocal_ranks) / n_total
    ndcg = sum(dcg_scores) / n_total
    avg_prec = sum(evidence_precisions) / n_total

    print("\n" + "=" * 60)
    print("50 GOLDEN PRODUCTION QUERIES RETRIEVAL BENCHMARK RESULTS")
    print("=" * 60)
    print(f"Total Queries Evaluated : {n_total}")
    print(f"Recall@1                : {recall_1 * 100:.1f}% ({r1_hits}/{n_total})")
    print(f"Recall@3                : {recall_3 * 100:.1f}% ({r3_hits}/{n_total})")
    print(f"Recall@5                : {recall_5 * 100:.1f}% ({r5_hits}/{n_total})")
    print(f"Recall@10               : {recall_10 * 100:.1f}% ({r10_hits}/{n_total})")
    print(f"MRR                     : {mrr:.4f}")
    print(f"nDCG                    : {ndcg:.4f}")
    print(f"Evidence Precision      : {avg_prec * 100:.1f}%")
    print("=" * 60)

    # Benchmark Quality Gates
    assert recall_5 >= 0.85, f"Recall@5 {recall_5:.2f} is below 85% requirement"
    assert recall_10 >= 0.90, f"Recall@10 {recall_10:.2f} is below 90% requirement"
    assert mrr >= 0.65, f"MRR {mrr:.4f} is below 0.65 requirement"
