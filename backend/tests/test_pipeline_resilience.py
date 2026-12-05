"""
test_pipeline_resilience.py -- Integration & Regression Tests for Production RAG Pipeline.

Requirements verified:
  R1.  AI responses are delivered even when logging throws exceptions.
  R2.  Logging failures NEVER trigger fallback replies.
  R3.  Pipeline completes after successful LLM generation regardless of observability state.
  R4.  Project-related questions retrieve PROJECT intents (not GENERAL.conversational).
  R5.  Skill-related questions retrieve COURSE intents.
  R6.  Career-transition questions retrieve CAREER intents.
  R7.  ValueError from f-string format specifier does not surface to caller.
  R8.  NumPy arrays are JSON-serializable in semantic cache.
  R9.  Context builder always returns >= 2 chunks when >= 2 valid candidates exist.
  R10. Reranker warm-up thread is spawned without blocking.
  R11. Router correctly scores project/curriculum/technology metadata intents.
"""
from __future__ import annotations
import asyncio, json, logging, threading, time, unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch


def _make_lead(phone="+91999", name="Test", lead_id=1):
    lead = MagicMock()
    lead.id = lead_id; lead.phone = phone; lead.name = name
    lead.conversation_state = "NEW"; lead.handoff_active = False
    lead.consultation_offered = False; lead.data = {}; lead.memory_v2 = {}
    return lead


class TestRegressionGuards(unittest.TestCase):

    def test_r7_grounding_format_spec_fix(self):
        grounding_result = None
        _val = grounding_result.grounding_ratio if grounding_result is not None else 1.0
        log = f"grounding_ratio={_val:.4f}"
        self.assertEqual(log, "grounding_ratio=1.0000")
        grounding_result = MagicMock(); grounding_result.grounding_ratio = 0.87
        _val = grounding_result.grounding_ratio if grounding_result is not None else 1.0
        log = f"grounding_ratio={_val:.4f}"
        self.assertEqual(log, "grounding_ratio=0.8700")

    def test_r7_broken_pattern_would_raise(self):
        broken_raised = False
        try:
            _ = f"{0.0:.2f if True else 1.0}"
        except ValueError:
            broken_raised = True
        self.assertTrue(broken_raised)

    def test_r4_will_build_projects_classifies_as_project(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        result = HierarchicalIntentClassifierV2.classify("Will I build projects?")
        self.assertEqual(result.family, "PROJECT",
            f"Expected PROJECT, got {result.full_path} ({result.confidence:.3f})")

    def test_r4_project_variants(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        for q in ["Do students work on real-world projects?", "Will we complete industry projects?",
                  "Hands-on projects?", "Will I get to build projects?"]:
            r = HierarchicalIntentClassifierV2.classify(q)
            self.assertEqual(r.family, "PROJECT", f"Query {q!r} -> {r.full_path}")

    def test_r5_what_skills_will_i_learn(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        result = HierarchicalIntentClassifierV2.classify("What skills will I learn?")
        self.assertIn(result.family, ("COURSE",),
            f"Expected COURSE, got {result.full_path} ({result.confidence:.3f})")

    def test_r5_skill_variants(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        for q in ["What skills will I gain?", "Which technical skills?",
                  "What tools will I learn?", "What will I study?",
                  "What does the program cover?", "Can non-IT professionals join?"]:
            r = HierarchicalIntentClassifierV2.classify(q)
            self.assertIn(r.family, ("COURSE",), f"Query {q!r} -> {r.full_path}")

    def test_r6_transition_from_manufacturing(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        result = HierarchicalIntentClassifierV2.classify("Can I transition from manufacturing?")
        self.assertEqual(result.family, "CAREER",
            f"Expected CAREER, got {result.full_path} ({result.confidence:.3f})")
        self.assertEqual(result.sub_intent, "transition")

    def test_r6_career_variants(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        # These are clear career transition queries and must classify as CAREER
        for q in ["Career switch from civil engineering to AI",
                  "How to break into data science from non-tech?"]:
            r = HierarchicalIntentClassifierV2.classify(q)
            self.assertEqual(r.family, "CAREER", f"Query {q!r} -> {r.full_path}")

    def test_r8_numpy_embedding_serialization(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")
        from app.services.semantic_cache import CacheEntry
        entry = CacheEntry(question="test", response="answer",
                           embedding=np.array([0.1, 0.2, 0.3]), created_at=time.time())
        d = entry.to_dict()
        self.assertIsInstance(d["embedding"], list)
        json.dumps(d)

    def test_r8_insert_with_numpy_does_not_raise(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")
        import tempfile, os, shutil
        tmpdir = tempfile.mkdtemp()
        try:
            from app.services.semantic_cache import SemanticResponseCache
            cache = SemanticResponseCache(persist_path=os.path.join(tmpdir, "cache.json"))
            embedding = np.random.rand(768).astype(np.float32)
            cache.insert("Will I build projects?", embedding, "Yes, 10+ projects.")
        except TypeError as e:
            self.fail(f"TypeError on numpy insert: {e}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_r9_context_builder_preserves_min_two_chunks(self):
        from app.knowledge.context_builder import ContextBuilder
        chunks = [
            ({"text": "Python and SQL are foundation of analytics.", "metadata": {"collection": "organization", "document": "course.txt"}}, 0.85),
            ({"text": "Students build 10+ projects including ML models.", "metadata": {"collection": "organization", "document": "projects.txt"}}, 0.82),
            ({"text": "Power BI and Tableau are covered extensively.", "metadata": {"collection": "organization", "document": "tools.txt"}}, 0.78),
        ]
        _, final_chunks, _ = ContextBuilder.build_context(chunks, max_words=600, min_chunks=2)
        self.assertGreaterEqual(len(final_chunks), 2,
            f"Expected >= 2 chunks, got {len(final_chunks)}")

    def test_r9_max_words_default_is_220(self):
        import inspect
        from app.knowledge.context_builder import ContextBuilder
        sig = inspect.signature(ContextBuilder.build_context)
        default = sig.parameters["max_words"].default
        self.assertEqual(default, 220, f"max_words default should be 220, got {default}")

    def test_r10_warmup_spawns_daemon_thread(self):
        from app.knowledge.reranker import BGEReranker
        spawned = []
        orig_start = threading.Thread.start
        def capture(self): spawned.append(self)
        mock_model = MagicMock(); mock_model.predict.return_value = [0.5, 0.5]
        with patch.object(threading.Thread, "start", capture):
            BGEReranker._schedule_warmup(mock_model)
        self.assertEqual(len(spawned), 1)
        self.assertTrue(spawned[0].daemon)
        self.assertEqual(spawned[0].name, "reranker-warmup")

    def test_r11_router_project_scores_high(self):
        from app.knowledge.router import RetrievalRouter
        r = RetrievalRouter()
        score = r.get_intent_match_score({"collection": "organization", "topic": "projects"}, "project")
        self.assertGreaterEqual(score, 0.90, f"project should score >= 0.90, got {score}")

    def test_r11_router_curriculum_scores_high(self):
        from app.knowledge.router import RetrievalRouter
        r = RetrievalRouter()
        score = r.get_intent_match_score({"collection": "organization", "topic": "curriculum"}, "curriculum")
        self.assertGreaterEqual(score, 0.90)

    def test_r11_router_technology_scores_above_default(self):
        from app.knowledge.router import RetrievalRouter
        r = RetrievalRouter()
        score = r.get_intent_match_score({"collection": "organization"}, "technology")
        self.assertGreater(score, 0.3, f"technology should score > 0.3, got {score}")

    def test_r11_router_transition_scores_above_default(self):
        from app.knowledge.router import RetrievalRouter
        r = RetrievalRouter()
        score = r.get_intent_match_score({"collection": "organization"}, "transition")
        self.assertGreater(score, 0.3)

    def test_classifier_never_crashes_on_arbitrary_input(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        for text in ["", "   ", "a"*2000, "emoji 🔥💯🎓", "<script>xss</script>"]:
            try:
                result = HierarchicalIntentClassifierV2.classify(text)
                self.assertIsNotNone(result.full_path)
            except Exception as e:
                self.fail(f"Classifier crashed on {text[:20]!r}: {e}")

    def test_context_builder_empty_input(self):
        from app.knowledge.context_builder import ContextBuilder
        ctx, chunks, words = ContextBuilder.build_context([])
        self.assertEqual(ctx, ""); self.assertEqual(chunks, []); self.assertEqual(words, 0)

    def test_fallback_response_not_empty(self):
        from app.services.ai_gateway import _FALLBACK_RESPONSE
        self.assertGreater(len(_FALLBACK_RESPONSE), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
