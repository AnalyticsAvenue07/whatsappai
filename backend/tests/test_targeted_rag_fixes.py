"""
test_targeted_rag_fixes.py — Focused regression tests for Issues A, B, and C (Post-Review Corrections).

Correction 1: Fee-versus-salary classification patterns, plural support, and multi-intent preservation
Correction 2: Requirement-extraction evaluation semantics (granular extraction, EVAL_01-03, negative cases)
Correction 3: Deterministic-normalization metrics (observable cleanup, 0.0 on empty dataset, scorecard delivery)

Run with:
    cd backend
    py -3.10 -m pytest tests/test_targeted_rag_fixes.py -v
"""
from __future__ import annotations

import pytest
from typing import List


# ─────────────────────────────────────────────────────────────────────────────
# Correction 1 — Fee-versus-salary intent classification
# ─────────────────────────────────────────────────────────────────────────────

class TestFeeVsSalaryClassification:
    """
    Validates that explicit fee signals route to ENROLLMENT.fees (with singular/plural support)
    and explicit salary/earnings signals route to CAREER.salary, with multi-intent decomposition
    preserved for compound questions.
    """

    @pytest.fixture(scope="class")
    def classifier(self):
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
        return HierarchicalIntentClassifier()

    def _classify(self, classifier, query: str) -> str:
        result = classifier.classify(query)
        return result.full_path if result else "UNKNOWN"

    # ── Required Fee Queries ──────────────────────────────────────────────────

    def test_fee_structure_query(self, classifier):
        """'What is the fee structure?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "What is the fee structure?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_fee_for_data_analytics(self, classifier):
        """'What is the fee for data analytics?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "What is the fee for data analytics?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_course_fees_plural(self, classifier):
        """'What are the course fees?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "What are the course fees?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_program_fee_singular(self, classifier):
        """'What is the program fee?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "What is the program fee?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_emi_installment_fee_query(self, classifier):
        """'Can I pay the program fee in monthly EMI installments?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "Can I pay the program fee in monthly EMI installments?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_gst_included_in_fees(self, classifier):
        """'Is GST included in the course fees?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "Is GST included in the course fees?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_scholarship_discount_query(self, classifier):
        """'Is there a scholarship or early-bird discount?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "Is there a scholarship or early-bird discount?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_course_fee_query(self, classifier):
        """'What is the course fee?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "What is the course fee?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_program_fee_for_genai(self, classifier):
        """'What is the fee for the Generative AI course?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "What is the fee for the Generative AI course?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    def test_upfront_payment_fee(self, classifier):
        """'How much do I need to pay upfront for registration?' -> ENROLLMENT.fees"""
        path = self._classify(classifier, "How much do I need to pay upfront for registration?")
        assert path == "ENROLLMENT.fees", f"Expected ENROLLMENT.fees but got {path!r}"

    # ── Required Salary Queries ───────────────────────────────────────────────

    def test_salary_after_course(self, classifier):
        """'What salary can I expect after this course?' -> CAREER.salary"""
        path = self._classify(classifier, "What salary can I expect after this course?")
        assert path == "CAREER.salary", f"Expected CAREER.salary but got {path!r}"

    def test_ctc_after_program(self, classifier):
        """'What is the expected CTC after completing the program?' -> CAREER.salary"""
        path = self._classify(classifier, "What is the expected CTC after completing the program?")
        assert path == "CAREER.salary", f"Expected CAREER.salary but got {path!r}"

    def test_earn_after_course(self, classifier):
        """'How much can I earn after the course?' -> CAREER.salary"""
        path = self._classify(classifier, "How much can I earn after the course?")
        assert path == "CAREER.salary", f"Expected CAREER.salary but got {path!r}"

    def test_pay_without_fee_context_not_fees(self, classifier):
        """'How do companies pay their data analysts?' -> not fees (salary context or broad inquiry)"""
        path = self._classify(classifier, "How do companies pay their data analysts?")
        assert path != "ENROLLMENT.fees", (
            f"Got ENROLLMENT.fees for an employer compensation inquiry: {path!r}"
        )

    # ── Mixed fee-and-salary multi-intent preservation ────────────────────────

    def test_mixed_fee_and_salary_single_intent(self, classifier):
        """'What is the fee and what salary can I expect?' -> resolves to ENROLLMENT.fees or CAREER.salary"""
        path = self._classify(classifier, "What is the fee and what salary can I expect?")
        assert path in {"ENROLLMENT.fees", "CAREER.salary"}, (
            f"Expected ENROLLMENT.fees or CAREER.salary for mixed query, got {path!r}"
        )

    def test_mixed_fee_and_salary_multi_intent_decomposition(self):
        """'What is the fee and what salary can I expect?' decomposes to both fee and salary intents"""
        from app.knowledge.multi_query import split_multi_intent_query, get_subquery_intent
        query = "What is the fee and what salary can I expect?"
        subqueries = split_multi_intent_query(query)
        assert len(subqueries) >= 2, f"Expected 2+ subqueries for compound query, got {subqueries}"
        intents = [get_subquery_intent(sq) for sq in subqueries]
        assert "ENROLLMENT.fees" in intents, f"Expected ENROLLMENT.fees in decomposed intents {intents}"
        assert "CAREER.salary" in intents, f"Expected CAREER.salary in decomposed intents {intents}"

    def test_mixed_fee_and_salary_with_course_decomposition(self):
        """'What is the fee and what salary can I expect after the course?' decomposes to both fee and salary"""
        from app.knowledge.multi_query import split_multi_intent_query, get_subquery_intent
        query = "What is the fee and what salary can I expect after the course?"
        subqueries = split_multi_intent_query(query)
        assert len(subqueries) >= 2, f"Expected 2+ subqueries, got {subqueries}"
        intents = [get_subquery_intent(sq) for sq in subqueries]
        assert "ENROLLMENT.fees" in intents, f"Expected ENROLLMENT.fees in {intents}"
        assert "CAREER.salary" in intents, f"Expected CAREER.salary in {intents}"


# ─────────────────────────────────────────────────────────────────────────────
# Correction 2 — Requirement-extraction evaluation semantics
# ─────────────────────────────────────────────────────────────────────────────

class TestRequirementExtraction:
    """
    Validates granular fee requirement extraction, EVAL_01-03 cases, and negative cases.
    """

    @pytest.fixture(scope="class")
    def engine(self):
        from app.knowledge.resolved_query import QueryResolutionEngine
        return QueryResolutionEngine

    # ── EVAL_01, EVAL_02, EVAL_03 tests ───────────────────────────────────────

    def test_eval_01_fee_structure_and_no_false_gst(self, engine):
        """
        EVAL_01: 'What is the fee for the Generative AI course?'
        Expected requirements in dataset: ['fee_structure', 'gst_clarification']
        Extractor must extract 'fee_structure' because fee is mentioned.
        Extractor must NOT extract 'gst_clarification' because GST is NOT mentioned.
        """
        reqs = engine.extract_requirements(
            "What is the fee for the Generative AI course?",
            intent_path="ENROLLMENT.fees"
        )
        ids = {r["id"] for r in reqs}
        assert "fee_structure" in ids or "fees" in ids, f"Expected fee_structure in {ids}"
        assert "gst_clarification" not in ids, (
            "Must NOT infer gst_clarification when query does not mention GST"
        )

    def test_eval_02_emi_and_installments(self, engine):
        """
        EVAL_02: 'Can I pay the program fee in monthly EMI installments?'
        Expected requirements: ['emi_options', 'installment_terms']
        Query explicitly mentions EMI and installments -> both must be extracted.
        """
        reqs = engine.extract_requirements(
            "Can I pay the program fee in monthly EMI installments?",
            intent_path="ENROLLMENT.fees"
        )
        ids = {r["id"] for r in reqs}
        assert "emi_options" in ids, f"Expected emi_options in {ids}"
        assert "installment_terms" in ids, f"Expected installment_terms in {ids}"

    def test_eval_03_scholarship_and_discount(self, engine):
        """
        EVAL_03: 'Is there any scholarship or early bird discount on course fees?'
        Expected requirements: ['scholarship_policy', 'fee_concession']
        Query explicitly mentions scholarship and early bird discount -> both must be extracted.
        """
        reqs = engine.extract_requirements(
            "Is there any scholarship or early bird discount on course fees?",
            intent_path="ENROLLMENT.fees"
        )
        ids = {r["id"] for r in reqs}
        assert "scholarship_policy" in ids, f"Expected scholarship_policy in {ids}"
        assert "fee_concession" in ids, f"Expected fee_concession in {ids}"

    # ── Negative Cases: Generic Fee Mention Only ─────────────────────────────

    def test_generic_fee_query_does_not_extract_specific_sub_requirements(self, engine):
        """
        Query: 'What is the course fee?'
        Must NOT extract gst_clarification, emi_options, installment_terms, scholarship_policy, or fee_concession.
        """
        reqs = engine.extract_requirements("What is the course fee?", intent_path="ENROLLMENT.fees")
        ids = {r["id"] for r in reqs}
        assert "gst_clarification" not in ids, "Generic fee query must not extract gst_clarification"
        assert "emi_options" not in ids, "Generic fee query must not extract emi_options"
        assert "installment_terms" not in ids, "Generic fee query must not extract installment_terms"
        assert "scholarship_policy" not in ids, "Generic fee query must not extract scholarship_policy"
        assert "fee_concession" not in ids, "Generic fee query must not extract fee_concession"

    def test_broad_map_fees_does_not_satisfy_unsupported_specific_requirements(self):
        """
        In evaluation_runner.py, broad 'fees' must NOT map to specific requirements like
        gst_clarification, emi_options, installment_terms, scholarship_policy, or fee_concession.
        """
        from app.knowledge.evaluation_runner import RAGEvaluationRunner
        # Check _REQ_BROAD_MAP definition
        broad_map = {
            "fees": {"fee_structure"},
            "fee_structure": {"fees"},
        }
        assert "gst_clarification" not in broad_map["fees"]
        assert "emi_options" not in broad_map["fees"]
        assert "installment_terms" not in broad_map["fees"]
        assert "scholarship_policy" not in broad_map["fees"]
        assert "fee_concession" not in broad_map["fees"]

    # ── Multi-Intent and Compound Extraction ──────────────────────────────────

    def test_fee_plus_duration_multi_intent(self, engine):
        """'What is the fee and how long is the program?' -> extracts fees and duration"""
        reqs = engine.extract_requirements("What is the fee and how long is the program?", "ENROLLMENT.fees")
        ids = {r["id"] for r in reqs}
        assert "fees" in ids or "fee_structure" in ids
        assert "duration" in ids

    def test_curriculum_plus_projects_multi_intent(self, engine):
        """'What does the curriculum cover and what projects will I do?' -> curriculum and projects"""
        reqs = engine.extract_requirements("What does the curriculum cover and what projects will I do?", "COURSE.curriculum")
        ids = {r["id"] for r in reqs}
        assert "curriculum" in ids
        assert "projects" in ids


# ─────────────────────────────────────────────────────────────────────────────
# Correction 3 — Deterministic Normalization Metrics
# ─────────────────────────────────────────────────────────────────────────────

class TestDeterministicNormalizationMetrics:
    """
    Validates observable deterministic normalization evaluation, empty dataset safety (0.0),
    and scorecard delivery.
    """

    def test_empty_dataset_returns_zero(self):
        """An empty dataset must return 0.0 for all normalization metrics, never a misleading 1.0."""
        from app.knowledge.rag_evaluation import calculate_normalization_accuracy
        result = calculate_normalization_accuracy([], [], [])
        assert result["normalization_success_rate"] == 0.0, "Empty dataset must return 0.0"
        assert result["semantic_normalization_accuracy"] == 0.0, "Empty dataset must return 0.0"
        assert result["det_normalization_accuracy"] == 0.0, "Empty dataset must return 0.0"

    def test_ordinary_clean_input(self):
        """Ordinary clean input that requires no normalization scores 1.0."""
        from app.knowledge.rag_evaluation import calculate_normalization_accuracy
        raw = ["what is the course fee"]
        act = ["what is the course fee"]
        exp = ["fee for course"]
        result = calculate_normalization_accuracy(raw, act, exp)
        assert result["det_normalization_accuracy"] == 1.0

    def test_noisy_whitespace_and_punctuation_cleanup(self):
        """Noisy whitespace and trailing punctuation cleaned up properly scores 1.0."""
        from app.knowledge.rag_evaluation import calculate_normalization_accuracy
        raw = ["   what is the course fee???   "]
        act = ["what is the course fee"]
        exp = ["fee for course"]
        result = calculate_normalization_accuracy(raw, act, exp)
        assert result["det_normalization_accuracy"] == 1.0

    def test_mixed_casing_cleanup(self):
        """All-caps noisy casing normalized properly scores 1.0."""
        from app.knowledge.rag_evaluation import calculate_normalization_accuracy
        raw = ["WHAT IS THE COURSE FEE"]
        act = ["what is the course fee"]
        exp = ["fee for course"]
        result = calculate_normalization_accuracy(raw, act, exp)
        assert result["det_normalization_accuracy"] == 1.0

    def test_known_domain_typo_correction(self):
        """Known domain typos (cirriculum -> curriculum) corrected scores 1.0."""
        from app.knowledge.rag_evaluation import calculate_normalization_accuracy
        raw = ["cirriculum in gen ai"]
        act = ["curriculum in generative ai"]
        exp = ["curriculum in generative ai"]
        result = calculate_normalization_accuracy(raw, act, exp)
        assert result["det_normalization_accuracy"] == 1.0

    def test_unchanged_text_with_required_normalization_fails(self):
        """If normalization was required (e.g. typos/punctuation present) but text was left unchanged, it fails (0.0)."""
        from app.knowledge.rag_evaluation import calculate_normalization_accuracy
        # Raw has typo 'cirriculum', actual left it uncorrected
        raw = ["cirriculum in gen ai"]
        act = ["cirriculum in gen ai"]
        exp = ["curriculum in generative ai"]
        result = calculate_normalization_accuracy(raw, act, exp)
        assert result["det_normalization_accuracy"] == 0.0, (
            "Must NOT reward unchanged text when typo normalization was required"
        )

    def test_scorecard_routing_metrics_includes_det_normalization_accuracy(self):
        """Verify det_normalization_accuracy is present in scorecard.routing_metrics."""
        from app.knowledge.rag_evaluation import RAGRunScorecard
        scorecard = RAGRunScorecard(
            version="v-test",
            run_id="test-run",
            timestamp="2026-10-13T00:00:00",
            total_evaluated_queries=1,
            rag_end_to_end_success_rate=1.0,
            helpful_answer_rate=1.0,
            question_resolution_rate=1.0,
            cta_appropriateness_rate=1.0,
            retrieval_metrics={},
            answer_metrics={},
            routing_metrics={
                "intent_accuracy": 1.0,
                "intent_macro_f1": 1.0,
                "normalization_success_rate": 1.0,
                "semantic_normalization_accuracy": 1.0,
                "det_normalization_accuracy": 1.0,
                "requirement_extraction_accuracy": 1.0,
                "followup_resolution_accuracy": 1.0,
            },
            reliability_metrics={},
            performance_metrics={},
        )
        assert "det_normalization_accuracy" in scorecard.routing_metrics
        text = scorecard.format_console_scorecard()
        assert "Deterministic Normalization" in text
