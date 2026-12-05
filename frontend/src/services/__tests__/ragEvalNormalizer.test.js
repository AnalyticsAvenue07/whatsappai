import {
  normalizeRagEvalDashboard,
  normalizeLiveTelemetry,
  normalizeHistoryList,
  normalizeHistoryItem,
  EMPTY_EVALUATION_VIEW_MODEL,
  safeNum,
} from '../ragEvalNormalizer';

describe('ragEvalNormalizer Unit Tests', () => {
  // Real captured production payload
  const realProductionPayload = {
    source: 'benchmark_run',
    run_id: 'eval_v7_0_0-unit-test_1788589034',
    version: 'v7.0.0-unit-test',
    timestamp: '2026-09-05T06:17:14.244190Z',
    total_queries: 5,
    kpis: {
      rag_end_to_end_success_rate: 0.6,
      helpful_answer_rate: 1.0,
      question_resolution_rate: 0.6,
      cta_appropriateness_rate: 1.0,
    },
    retrieval: {
      'recall@1': 0.7,
      'recall@3': 1.0,
      'recall@5': 1.0,
      'recall@10': 1.0,
      'precision@1': 1.0,
      'precision@5': 0.32,
      mrr: 1.0,
      'ndcg@5': 1.0,
      'ndcg@10': 1.0,
      context_precision: 1.0,
      context_recall: 1.0,
    },
    answer: {
      answer_relevance: 1.0,
      faithfulness: 1.0,
      claim_support_rate: 1.0,
      answer_completeness: 1.0,
      citation_accuracy: 1.0,
      citation_coverage: 1.0,
      hallucination_rate: 0.0,
      contradiction_rate: 0.0,
    },
    routing: {
      intent_accuracy: 0.6,
      intent_macro_f1: 0.375,
      normalization_success_rate: 0.0,
      semantic_normalization_accuracy: 0.4,
      requirement_extraction_accuracy: 0.0,
      followup_resolution_accuracy: 1.0,
    },
    reliability: {
      fallback_rate: 0.0,
      false_fallback_rate: 0.0,
      llm_empty_completion_rate: 0.0,
      generation_retry_rate: 0.0,
      pipeline_error_rate: 0.0,
    },
    performance: {
      retrieval_p50_ms: 0.0,
      retrieval_p95_ms: 0.0,
      generation_p50_ms: 0.0,
      generation_p95_ms: 0.0,
      total_p50_ms: 1.98,
      total_p95_ms: 484.2,
      total_p99_ms: 580.04,
      avg_input_tokens: 41.8,
      avg_output_tokens: 16.4,
      avg_total_tokens: 58.2,
      retry_token_overhead: 0,
    },
  };

  test('Scenario 1: Complete real production API response normalizes successfully', () => {
    const result = normalizeRagEvalDashboard(realProductionPayload);

    expect(result.source).toBe('benchmark_run');
    expect(result.run_id).toBe('eval_v7_0_0-unit-test_1788589034');
    expect(result.version).toBe('v7.0.0-unit-test');
    expect(result.total_queries).toBe(5);
    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.6);
    expect(result.retrieval.recall_at_5).toBe(1.0);
    expect(result.answer.faithfulness).toBe(1.0);
    expect(result.routing.intent_accuracy).toBe(0.6);
    expect(result.reliability.false_fallback_rate).toBe(0.0);
    expect(result.performance.total_p95_ms).toBe(484.2);
    expect(result.performance.avg_total_tokens).toBe(58);
  });

  test('Scenario 2: Missing secondary / nested fields defaults gracefully', () => {
    const payload = {
      version: 'v7.0.0-no-secondary',
      kpis: { rag_end_to_end_success_rate: 0.8 },
      // secondary or other fields are missing
    };
    const result = normalizeRagEvalDashboard(payload);

    expect(result.version).toBe('v7.0.0-no-secondary');
    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.8);
    expect(result.retrieval.recall_at_5).toBe(0.0);
    expect(result.answer.faithfulness).toBe(0.0);
    expect(result.reliability.false_fallback_rate).toBe(0.0);
    expect(result.performance.total_p95_ms).toBe(0.0);
  });

  test('Scenario 3: Explicit null values for sub-objects normalize safely', () => {
    const payload = {
      version: 'v7.0.0-nulls',
      kpis: null,
      retrieval: null,
      answer: null,
      routing: null,
      reliability: null,
      performance: null,
    };
    const result = normalizeRagEvalDashboard(payload);

    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.0);
    expect(result.retrieval.recall_at_5).toBe(0.0);
    expect(result.answer.answer_completeness).toBe(0.0);
    expect(result.performance.total_p50_ms).toBe(0.0);
  });

  test('Scenario 4: Primary KPIs missing handles defaults', () => {
    const payload = {
      version: 'v7.0.0-no-kpis',
      retrieval: { recall_at_5: 0.95 },
    };
    const result = normalizeRagEvalDashboard(payload);

    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.0);
    expect(result.kpis.helpful_answer_rate).toBe(0.0);
    expect(result.retrieval.recall_at_5).toBe(0.95);
  });

  test('Scenario 5: Empty evaluation object {}', () => {
    const result = normalizeRagEvalDashboard({});

    expect(result.source).toBe('benchmark_run');
    expect(result.total_queries).toBe(0);
    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.0);
    expect(result.retrieval.recall_at_5).toBe(0.0);
  });

  test('Scenario 6 & 7: Null or undefined response (API 500 / Network Error)', () => {
    const fromNull = normalizeRagEvalDashboard(null);
    expect(fromNull).toEqual(EMPTY_EVALUATION_VIEW_MODEL);

    const fromUndefined = normalizeRagEvalDashboard(undefined);
    expect(fromUndefined).toEqual(EMPTY_EVALUATION_VIEW_MODEL);
  });

  test('Scenario 8: Malformed non-object response (string, number, array)', () => {
    expect(normalizeRagEvalDashboard('Internal Server Error 500')).toEqual(EMPTY_EVALUATION_VIEW_MODEL);
    expect(normalizeRagEvalDashboard(404)).toEqual(EMPTY_EVALUATION_VIEW_MODEL);
    expect(normalizeRagEvalDashboard(['array', 'instead', 'of', 'object'])).toEqual(EMPTY_EVALUATION_VIEW_MODEL);
  });

  test('Scenario 9: Live telemetry normalization with varying key schemas', () => {
    const rawLive = {
      actual_count: 100,
      rag_end_to_end_success_rate: 0.92,
      hallucination_rate: 0.02,
      fallback_rate: 0.05,
      false_fallback_rate: 0.0,
      recall_at_5: 0.88,
      retrieval_latency_p50: 120.5,
      retrieval_latency_p95: 350.0,
      total_latency_p50: 1200.0,
      total_latency_p95: 2500.0,
      avg_input_tokens: 450,
      avg_output_tokens: 120,
      avg_total_tokens: 570,
    };

    const result = normalizeLiveTelemetry(rawLive);

    expect(result.source).toBe('live_telemetry');
    expect(result.total_queries).toBe(100);
    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.92);
    expect(result.kpis.helpful_answer_rate).toBe(0.98);
    expect(result.kpis.question_resolution_rate).toBe(0.95);
    expect(result.retrieval.recall_at_5).toBe(0.88);
    expect(result.performance.retrieval_p50_ms).toBe(120.5);
    expect(result.performance.total_p95_ms).toBe(2500.0);
    expect(result.performance.avg_total_tokens).toBe(570);
  });

  test('Scenario 10: safeNum helper behaves predictably across types', () => {
    expect(safeNum(undefined, 42)).toBe(42);
    expect(safeNum(null, 42)).toBe(42);
    expect(safeNum('', 42)).toBe(42);
    expect(safeNum('abc', 42)).toBe(42);
    expect(safeNum(0, 42)).toBe(0);
    expect(safeNum(0.75, 42)).toBe(0.75);
    expect(safeNum('0.75', 42)).toBe(0.75);
  });

  test('Scenario 11: History items normalize safely with missing fields', () => {
    const rawList = [
      {
        run_id: 'run-1',
        version: 'v7.0.0',
        total_queries: 10,
        rag_success_rate: 0.8,
      },
      null,
      {
        // empty object
      },
    ];

    const normalized = normalizeHistoryList(rawList);
    expect(normalized).toHaveLength(3);
    expect(normalized[0].run_id).toBe('run-1');
    expect(normalized[0].recall_at_5).toBe(0.0);
    expect(normalized[1].run_id).toBe('unknown');
    expect(normalized[2].run_id).toBe('unknown');
  });

  test('Scenario 12: Partial metrics with string numbers convert safely', () => {
    const payload = {
      total_queries: '25',
      kpis: { rag_end_to_end_success_rate: '0.85' },
      retrieval: { recall_at_5: '0.92', mrr: '0.88' },
    };
    const result = normalizeRagEvalDashboard(payload);

    expect(result.total_queries).toBe(25);
    expect(result.kpis.rag_end_to_end_success_rate).toBe(0.85);
    expect(result.retrieval.recall_at_5).toBe(0.92);
    expect(result.retrieval.mrr).toBe(0.88);
  });
});
