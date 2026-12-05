import pytest
import asyncio
from app.knowledge.knowledge_service import EnterpriseKnowledgeService

GOLDEN_EVAL_DATASET = [
    {
        "query": "What are the projects in data analytics?",
        "intent_path": "PROJECT.list",
        "program": "data_analytics",
        "must_cover": ["projects", "analytics"],
        "must_not_contain": ["not looking for data analyst", "what has changed since you contacted me", "guest lectures & workshops"]
    },
    {
        "query": "Explain the SQL topics covered in the curriculum.",
        "intent_path": "TECHNICAL.sql",
        "program": "sql",
        "must_cover": ["sql", "select"],
        "must_not_contain": ["not looking for data analyst", "what has changed since you contacted me"]
    },
    {
        "query": "What are the fees and 0% EMI options?",
        "intent_path": "ENROLLMENT.fees",
        "program": "all",
        "must_cover": ["fee"],
        "must_not_contain": ["guest lectures & workshops", "module objectives:"]
    },
    {
        "query": "Can I transition from manual testing to Gen AI?",
        "intent_path": "CAREER.transition",
        "program": "generative_ai",
        "must_cover": ["career", "gen ai"],
        "must_not_contain": ["not looking for data analyst"]
    },
    {
        "query": "Explain machine learning and gen ai courses and curriculum",
        "intent_path": "COURSE.curriculum",
        "program": "machine_learning",
        "must_cover": ["machine learning", "generative ai"],
        "must_not_contain": ["what has changed since you contacted me"]
    }
]

def test_rag_golden_dataset_retrievals():
    kms = EnterpriseKnowledgeService()
    kms._load_heavy_models()
    kms.bootstrap_indexes()

    async def _run():
        for item in GOLDEN_EVAL_DATASET:
            query = item["query"]
            intent_path = item["intent_path"]
            
            res = await kms.retrieve_context_async(query, intent_path=intent_path)
            context = res.get("context", "").lower()
            chunks = res.get("final_chunks", [])
            
            assert len(chunks) > 0, f"RAG failed to retrieve any chunks for query: {query}"
            
            for mc in item["must_cover"]:
                assert mc.lower() in context, f"Must cover token '{mc}' missing in retrieved context for query '{query}'. Context: {context[:200]}"
                
            for mnc in item["must_not_contain"]:
                assert mnc.lower() not in context, f"Must not contain forbidden string '{mnc}' found in retrieved context for query '{query}'"

    asyncio.run(_run())
