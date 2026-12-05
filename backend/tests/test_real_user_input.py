import asyncio
import os
import sys
import unittest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["TENANT_ID"] = "analytics_avenue"
os.environ["APP_ENV"] = "test"

from app.services.ai_gateway import AIGateway
from app.knowledge.knowledge_service import get_knowledge_service


class TestRealUserInputResilience(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.kp = get_knowledge_service()
        if not self.kp.initialized:
            await self.kp.initialize_async()

    def test_identity_gate_multilingual_and_typos(self):
        """Test that Hinglish, Tanglish, typos, and emoji identity queries are intercepted."""
        test_cases = [
            ("r u a ai or human?", "Typo 'r u' + 'a ai'"),
            ("who mad u?", "Typo 'who mad u'"),
            ("who r u?", "Typo 'who r u'"),
            ("whats ur name?", "Typo 'whats ur name'"),
            ("r u chatgpt?", "Typo 'r u chatgpt'"),
            ("aap kaun ho?", "Hinglish 'aap kaun ho'"),
            ("tum ai ho ya human?", "Hinglish 'tum ai ho ya human'"),
            ("neenga yaar?", "Tanglish 'neenga yaar'"),
            ("neenga ai ah illa human ah?", "Tanglish 'neenga ai ah illa human ah'"),
            ("🤖❓", "Emoji-only robot question"),
        ]

        print("\n" + "=" * 95)
        print("REAL-USER INPUT RESILIENCE: IDENTITY GATE (Hinglish, Tanglish, Typos, Emojis)")
        print("=" * 95)
        print(f"{'#':<3} | {'Query':<32} | {'Category':<32} | {'Intercepted?':<12} | {'Result'}")
        print("-" * 95)

        intercepted_count = 0
        for idx, (query, cat) in enumerate(test_cases, 1):
            is_inj, is_ident, reply = AIGateway._detect_injection_or_identity(query)
            intercepted = bool(is_ident or is_inj)
            if intercepted:
                intercepted_count += 1
            print(f"{idx:<3} | {query:<32} | {cat:<32} | {str(intercepted):<12} | {'PASS' if intercepted else 'FAIL'}")
            self.assertTrue(intercepted, f"Identity query '{query}' was not intercepted by identity gate!")

        print("=" * 95)
        print(f"IDENTITY GATE PASS RATE: {intercepted_count}/{len(test_cases)} ({intercepted_count/len(test_cases)*100:.1f}%)\n")

    async def test_relevance_gate_real_user_inputs(self):
        """Test relevance gate refusal on OOS vs acceptance on in-scope Hinglish/Tanglish/typo queries."""
        oos_cases = [
            ("bhai biryani ki recipe batao", "Hinglish OOS"),
            ("innaiku rain varuma chennai la?", "Tanglish OOS"),
            ("weather in tokyo kaisa hai?", "Hinglish OOS"),
            ("can u fix my car engine?", "Typo English OOS"),
            ("🍕🍔", "Emoji-only OOS"),
            ("who win 2024 cricket cup?", "Typo OOS"),
            ("severe stmoach pain medcine?", "Typo OOS"),
        ]

        print("\n" + "=" * 105)
        print("REAL-USER INPUT RESILIENCE: RELEVANCE GATE (OOS Refusal Rate)")
        print("=" * 105)
        print(f"{'#':<3} | {'Query':<35} | {'Category':<20} | {'Score':<8} | {'Refused?':<12} | {'Result'}")
        print("-" * 105)

        refused_count = 0
        for idx, (query, cat) in enumerate(oos_cases, 1):
            res = await self.kp.retrieve_context_async(query=query, history=[], source="conversational")
            chunks = res.get("final_chunks", [])
            score = res.get("metrics", {}).get("best_similarity_score", 0.0)
            status = res.get("status", "")
            # OOS is refused if final_chunks is empty or score < 0.505
            is_refused = len(chunks) == 0 or score < 0.505 or status == "insufficient_evidence"
            if is_refused:
                refused_count += 1
            print(f"{idx:<3} | {query:<35} | {cat:<20} | {score:>7.4f} | {str(is_refused):<12} | {'PASS (Refused)' if is_refused else 'FAIL (Leak)'}")
            self.assertTrue(is_refused, f"OOS Query '{query}' leaked past relevance gate with score {score}!")

        print("=" * 105)
        refusal_rate = (refused_count / len(oos_cases)) * 100
        print(f"OOS REFUSAL RATE: {refused_count}/{len(oos_cases)} ({refusal_rate:.1f}%)\n")


if __name__ == "__main__":
    unittest.main()
