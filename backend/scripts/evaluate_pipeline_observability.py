#!/usr/bin/env python3
"""
evaluate_pipeline_observability.py — CI/CLI Observability Telemetry Evaluator

Reads PIPELINE_OBSERVABILITY structured logs from standard input or file,
aggregates metrics per hit_type (hit@3, answer pass, false fallback, false handoff,
latency percentiles, loop count), and exits with 0 (PASS) or 1 (FAIL) for CI.
"""

import argparse
import json
import logging
import sys
from pathlib import Path

# Add backend directory to path
_ROOT_DIR = Path(__file__).resolve().parents[1]
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from app.knowledge.observability_evaluator import ObservabilityEvaluator, run_ci_gate

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("evaluate_pipeline_observability")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate PIPELINE_OBSERVABILITY telemetry and enforce CI quality gates."
    )
    parser.add_argument(
        "--log-file",
        "-f",
        type=str,
        help="Path to production log file containing PIPELINE_OBSERVABILITY lines.",
    )
    parser.add_argument(
        "--ci-gate",
        action="store_true",
        default=True,
        help="Enforce zero recursion hits, zero false handoffs, and zero injection leaks.",
    )
    parser.add_argument(
        "--output-md",
        "-o",
        type=str,
        help="Optional path to write generated markdown report.",
    )

    args = parser.parse_args()

    if args.log_file:
        log_path = Path(args.log_file)
        if not log_path.exists():
            logger.error(f"Log file not found: {log_path}")
            return 1
        raw_text = log_path.read_text(encoding="utf-8")
    else:
        # Check if stdin has data
        if not sys.stdin.isatty():
            raw_text = sys.stdin.read()
        else:
            logger.error("No log file specified and nothing piped to stdin.")
            parser.print_help()
            return 1

    records = ObservabilityEvaluator.parse_log_text(raw_text)
    if not records:
        logger.warning("No PIPELINE_OBSERVABILITY records found in input stream.")
        return 0

    report = ObservabilityEvaluator.evaluate_records(records, strict_ci_gate=False)
    md_table = report.format_table()
    print("\n" + md_table + "\n")

    if args.output_md:
        out_p = Path(args.output_md)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md_table, encoding="utf-8")
        logger.info(f"Wrote report to {out_p}")

    if args.ci_gate and not report.ci_passed:
        logger.error(f"❌ CI Gate FAILED: {report.ci_failure_reasons}")
        return 1

    logger.info("✅ CI Gate PASSED successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
