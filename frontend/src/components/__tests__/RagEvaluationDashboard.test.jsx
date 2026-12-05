import React from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react-dom/test-utils';
import RagEvaluationDashboard from '../RagEvaluationDashboard';
import * as api from '../../services/api';

jest.mock('../../services/api');
jest.mock('react-hot-toast', () => ({
  error: jest.fn(),
  success: jest.fn(),
  loading: jest.fn(),
}));

// Configure React 18 act environment
global.IS_REACT_ACT_ENVIRONMENT = true;

describe('RagEvaluationDashboard Component Tests', () => {
  let container = null;
  let root = null;

  // Actual production payload captured from live backend run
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

  const sampleHistory = [
    {
      run_id: 'eval_v7_0_0-unit-test_1788589034',
      version: 'v7.0.0-unit-test',
      timestamp: '2026-09-05T06:17:14.244190Z',
      total_queries: 5,
      rag_success_rate: 0.6,
      recall_at_5: 1.0,
      faithfulness: 1.0,
      completeness: 1.0,
      p95_latency_ms: 484.2,
    },
  ];

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    jest.clearAllMocks();
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
    container = null;
  });

  test('Scenario 1: Complete real production API response renders successfully without errors', async () => {
    api.getRagEvalDashboard.mockResolvedValueOnce(realProductionPayload);
    api.getRagEvalHistory.mockResolvedValueOnce(sampleHistory);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('RAG Evaluation & Tuning Diagnostic Suite');
    expect(container.textContent).toContain('PRIMARY KPI: RAG SUCCESS');
    expect(container.textContent).toContain('60.0%');
    expect(container.textContent).toContain('100.0%');
    expect(container.textContent).toContain('eval_v7_0_0-unit-test_1788589034');
  });

  test('Scenario 2: Missing secondary / nested fields renders without crash', async () => {
    const payloadWithoutSecondary = {
      source: 'benchmark_run',
      version: 'v7.0.0-missing-secondary',
      total_queries: 10,
      kpis: { rag_end_to_end_success_rate: 0.75 },
    };
    api.getRagEvalDashboard.mockResolvedValueOnce(payloadWithoutSecondary);
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('RAG Evaluation & Tuning Diagnostic Suite');
    expect(container.textContent).toContain('75.0%');
  });

  test('Scenario 3: Explicit null values for sub-objects render safely', async () => {
    const payloadWithNulls = {
      source: 'benchmark_run',
      version: 'v7.0.0-null-props',
      kpis: null,
      retrieval: null,
      answer: null,
      routing: null,
      reliability: null,
      performance: null,
    };
    api.getRagEvalDashboard.mockResolvedValueOnce(payloadWithNulls);
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('PRIMARY KPI: RAG SUCCESS');
    expect(container.textContent).toContain('0.0%');
  });

  test('Scenario 4: Primary KPIs missing renders default metrics', async () => {
    const payloadMissingKpis = {
      source: 'benchmark_run',
      version: 'v7.0.0-no-kpi',
      retrieval: { 'recall@5': 0.85 },
    };
    api.getRagEvalDashboard.mockResolvedValueOnce(payloadMissingKpis);
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('0.0%');
    expect(container.textContent).toContain('85.0%');
  });

  test('Scenario 5: Empty evaluation (0 queries) renders empty state prompt', async () => {
    const emptyPayload = {
      source: 'benchmark_run',
      version: 'v7.0.0-empty',
      total_queries: 0,
      kpis: {},
    };
    api.getRagEvalDashboard.mockResolvedValueOnce(emptyPayload);
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('No Offline Benchmark Runs Recorded Yet');
    expect(container.textContent).toContain('Run Golden Benchmark (20 Cases)');
  });

  test('Scenario 6: API 500 error renders professional error state with retry action', async () => {
    const error500 = new Error('Internal Server Error');
    error500.response = { status: 500, data: { detail: 'Database connection failed' } };
    api.getRagEvalDashboard.mockRejectedValueOnce(error500);
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('Evaluation data could not be loaded');
    expect(container.textContent).toContain('Database connection failed');
    expect(container.textContent).toContain('Retry Connection');
  });

  test('Scenario 7: API timeout / network failure renders error state safely', async () => {
    api.getRagEvalDashboard.mockRejectedValueOnce(new Error('Network Error: Connection Timed Out'));
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('Evaluation data could not be loaded');
    expect(container.textContent).toContain('Network Error: Connection Timed Out');
  });

  test('Scenario 8: Malformed API response string is normalized safely without crash', async () => {
    api.getRagEvalDashboard.mockResolvedValueOnce('<html><head><title>502 Bad Gateway</title></head></html>');
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('RAG Evaluation & Tuning Diagnostic Suite');
    expect(container.textContent).toContain('0.0%');
  });

  test('Scenario 9: Loading state displays clean loading indicator with safe styling', async () => {
    // Keep promise pending to inspect loading state
    let resolvePromise;
    api.getRagEvalDashboard.mockImplementationOnce(() => new Promise((resolve) => {
      resolvePromise = resolve;
    }));
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('Loading Enterprise RAG Evaluation Scorecard...');

    // Clean up pending promise
    await act(async () => {
      resolvePromise(realProductionPayload);
    });
  });

  test('Scenario 10: Retry after error successfully loads dashboard', async () => {
    // First call fails
    api.getRagEvalDashboard.mockRejectedValueOnce(new Error('Temporary Server Unavailable'));
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).toContain('Evaluation data could not be loaded');

    // Second call succeeds
    api.getRagEvalDashboard.mockResolvedValueOnce(realProductionPayload);
    api.getRagEvalHistory.mockResolvedValueOnce(sampleHistory);

    const retryBtn = container.querySelector('button');
    expect(retryBtn).not.toBeNull();

    await act(async () => {
      retryBtn.click();
    });

    expect(container.textContent).toContain('RAG Evaluation & Tuning Diagnostic Suite');
    expect(container.textContent).toContain('PRIMARY KPI: RAG SUCCESS');
    expect(container.textContent).toContain('60.0%');
  });

  test('Scenario 11: Valid evaluation with zero metrics formats clean 0.0% values without NaN', async () => {
    const zeroMetrics = {
      source: 'benchmark_run',
      version: 'v7.0.0-zero-metrics',
      total_queries: 1,
      kpis: {
        rag_end_to_end_success_rate: 0,
        helpful_answer_rate: 0,
        question_resolution_rate: 0,
        cta_appropriateness_rate: 0,
      },
      retrieval: {
        'recall@5': 0,
        mrr: 0,
        'ndcg@5': 0,
      },
    };
    api.getRagEvalDashboard.mockResolvedValueOnce(zeroMetrics);
    api.getRagEvalHistory.mockResolvedValueOnce([]);

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    expect(container.textContent).not.toContain('NaN');
    expect(container.textContent).toContain('0.0%');
    expect(container.textContent).toContain('0.0000');
  });

  test('Scenario 12: Live telemetry toggle normalizes live metrics without error', async () => {
    api.getRagEvalDashboard.mockResolvedValueOnce(realProductionPayload);
    api.getRagEvalHistory.mockResolvedValueOnce(sampleHistory);
    api.getRagLiveTelemetry.mockResolvedValueOnce({
      actual_count: 50,
      rag_end_to_end_success_rate: 0.94,
      hallucination_rate: 0.01,
      fallback_rate: 0.02,
      false_fallback_rate: 0.0,
      recall_at_5: 0.91,
      total_latency_p95: 1800,
    });

    await act(async () => {
      root.render(<RagEvaluationDashboard />);
    });

    const liveBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('Live Telemetry'));
    expect(liveBtn).not.toBeUndefined();

    await act(async () => {
      liveBtn.click();
    });

    expect(container.textContent).toContain('94.0%');
    expect(container.textContent).toContain('91.0%');
  });
});
