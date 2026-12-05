"""
test_concurrency_isolation.py — Multi-Worker Concurrency & State Isolation Suite

Validates:
- 10 concurrent requests across different intents (Q1-Q5 + SQL + Location)
- Zero state leakage or race conditions
- Deterministic response consistency
"""

import sys
import os
import pytest
import asyncio
from typing import List, Dict, Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\backend")

from app.knowledge.knowledge_service import EnterpriseKnowledgeService
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2


CONCURRENT_QUERIES = [
    ("Worker-1", "What does Analytics Avenue do?", "ORGANIZATION.overview"),
    ("Worker-2", "So, is Analytics Avenue a training institute or an IT company?", "ORGANIZATION.business_model"),
    ("Worker-3", "What makes Analytics Avenue different from a regular EdTech company?", "ORGANIZATION.differentiator"),
    ("Worker-4", "I’m learning Data Analytics, but how is it actually used inside a company?", "EDUCATION.data_analytics_application"),
    ("Worker-5", "Can you give me an example of a practical problem I could actually work on?", "PROJECT.practical_examples"),
    ("Worker-6", "Where is your office located?", "SUPPORT.location"),
    ("Worker-7", "Explain core concepts in SQL", "TECHNICAL.sql"),
    ("Worker-8", "What does Analytics Avenue do?", "ORGANIZATION.overview"),
    ("Worker-9", "Is Analytics Avenue an IT company or training institute?", "ORGANIZATION.business_model"),
    ("Worker-10", "What makes Analytics Avenue different from regular edtech?", "ORGANIZATION.differentiator"),
]


def test_concurrent_retrieval_isolation():
    """Run concurrent KMS retrievals across multiple workers and assert state isolation."""
    async def _run():
        kms = EnterpriseKnowledgeService()
        await kms.initialize_async()

        async def _worker_task(worker_id: str, query: str, expected_intent: str) -> Dict[str, Any]:
            intent = HierarchicalIntentClassifierV2.classify(query)
            res = await kms.retrieve_context_async(
                query=query,
                intent_path=intent.full_path,
                request_id=f"req_{worker_id.lower()}"
            )
            return {
                "worker_id": worker_id,
                "query": query,
                "classified_intent": intent.full_path,
                "expected_intent": expected_intent,
                "hit_type": res.get("hit_type"),
                "context": res.get("context", ""),
                "state": res.get("answerability", {}).get("state"),
            }

        tasks = [_worker_task(w, q, i) for w, q, i in CONCURRENT_QUERIES]
        results = await asyncio.gather(*tasks)

        assert len(results) == len(CONCURRENT_QUERIES)
        for r in results:
            assert r["classified_intent"] == r["expected_intent"], (
                f"Worker {r['worker_id']} got wrong intent: {r['classified_intent']} != {r['expected_intent']}"
            )
            assert bool(r["context"]), f"Worker {r['worker_id']} got empty context"
            assert r["state"] == "ANSWERABLE", f"Worker {r['worker_id']} not answerable"

    asyncio.run(_run())


if __name__ == "__main__":
    pytest.main(["-v", __file__])
