import asyncio
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["TENANT_ID"] = "analytics_avenue"
os.environ["APP_ENV"] = "test"

from app.knowledge.knowledge_service import get_knowledge_service
from app.knowledge.evidence_selector import EvidenceSelector
from app.knowledge.resolved_query import QueryResolutionEngine

async def main():
    kp = get_knowledge_service()
    if not kp.initialized:
        await kp.initialize_async()
    for q in ["How is Python taught for data science and analytics?", "Can a non-technical beginner join this course?"]:
        res = await kp.retrieve_context_async(query=q, history=[], source="conversational")
        chunks = res.get("final_chunks", [])
        score = res.get("metrics", {}).get("best_similarity_score")
        conf = res.get("confidence")
        print(f"\n=== {q} ===")
        print(f"RAG score: {score} | Confidence: {conf} | Chunks: {len(chunks)}")
        rq = QueryResolutionEngine.resolve(q)
        sel, dec = EvidenceSelector.select_evidence_decision(rq, chunks)
        print(f"Decision suff: {dec.sufficient} | Support level: {dec.support_level} | Reason: {dec.reason}")
        for c in chunks[:2]:
            print(f"  Chunk: {c.get('text', '')[:100]}...")

if __name__ == "__main__":
    asyncio.run(main())
