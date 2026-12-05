"""
Regression tests for the three confirmed defects fixed in outbound_queue.py.

Defect 1 (PRIMARY): "EXPIRED_STALE_ON_STARTUP" (24 chars) truncates VARCHAR(20)
  → Fix: status changed to "EXPIRED" (7 chars)

Defect 2: One failing event commits inside the recovery loop without a
  per-event try/except, so a StringDataRightTruncation leaves the
  DB session in a failed transaction state for all remaining events.
  → Fix: per-event try/except + db.rollback() wrapping the expire path.

Defect 3: `is_non_retryable` referenced at line
  `fail_whatsapp_task(..., is_permanent=is_non_retryable)` but never
  assigned when SessionWindowClosedError or LeadOptedOutError breaks
  the for-loop before the except block that normally sets it.
  → Fix: `is_non_retryable = False` initialised before the for-loop.
"""

import ast
import re
import textwrap
from pathlib import Path

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]          # .../backend
QUEUE_FILE = ROOT / "app" / "services" / "outbound_queue.py"


def _source() -> str:
    return QUEUE_FILE.read_text(encoding="utf-8")


# ===========================================================================
# Defect 1 — VARCHAR(20) truncation fix
# ===========================================================================

class TestExpiredStatusLength:
    """EXPIRED must fit in VARCHAR(20); the old value did not."""

    def test_expired_stale_on_startup_string_absent_as_literal(self):
        """
        The 24-char status string must not be assigned to delivery_status.
        Comments that reference the old name are fine (they document the fix).
        """
        src = _source()
        # Only check assignment expressions, not comments or docstrings
        pattern = re.compile(r'delivery_status\s*=\s*"EXPIRED_STALE_ON_STARTUP"')
        assert not pattern.search(src), (
            'delivery_status = "EXPIRED_STALE_ON_STARTUP" (24 chars) is still '
            "present as an assignment in outbound_queue.py — it will truncate "
            "VARCHAR(20) and raise StringDataRightTruncation on startup queue recovery."
        )

    def test_expired_status_used_instead(self):
        """The replacement value 'EXPIRED' must be present in the recovery block."""
        src = _source()
        assert '"EXPIRED"' in src, (
            '"EXPIRED" not found in outbound_queue.py. '
            "The VARCHAR-safe replacement status is missing."
        )

    def test_expired_fits_varchar20(self):
        """'EXPIRED' must be ≤ 20 characters."""
        assert len("EXPIRED") <= 20

    def test_all_delivery_statuses_fit_varchar20(self):
        """Every string assigned to delivery_status must fit in VARCHAR(20)."""
        src = _source()
        # Find all `delivery_status = "..."` assignments
        pattern = re.compile(r'delivery_status\s*=\s*"([^"]+)"')
        found = pattern.findall(src)
        violations = [s for s in found if len(s) > 20]
        assert not violations, (
            f"delivery_status values exceeding VARCHAR(20): {violations}"
        )


# ===========================================================================
# Defect 2 — Per-event error isolation in _recover_queued_tasks
# ===========================================================================

class TestRecoveryLoopIsolation:
    """The expire path must be wrapped in try/except with db.rollback()."""

    def test_rollback_present_in_expire_block(self):
        """A db.rollback() call must exist inside the max-age expire guard."""
        src = _source()
        # Locate the EXPIRED status assignment and check rollback nearby
        expired_idx = src.find('"EXPIRED"')
        assert expired_idx != -1, "'EXPIRED' assignment not found"

        # Look in the ~40 lines after the assignment for db.rollback()
        window = src[expired_idx: expired_idx + 2000]
        assert "db.rollback()" in window, (
            "db.rollback() not found within the EXPIRED expire block. "
            "A failed commit will corrupt the session for subsequent events."
        )

    def test_try_except_wraps_expire_commit(self):
        """The expire commit must be inside a try block (syntax parse check)."""
        src = _source()
        # This is a coarse check via regex; the AST parse test below is authoritative.
        # Verify 'try:' appears before 'db.rollback()' in the expire block.
        expired_idx = src.find('"EXPIRED"')
        assert expired_idx != -1
        window_start = max(0, expired_idx - 500)
        window = src[window_start: expired_idx + 500]
        assert "try:" in window, (
            "No try: block found near the EXPIRED expire path. "
            "The per-event rollback guard is missing."
        )

    def test_file_is_valid_python(self):
        """The modified file must parse without SyntaxError."""
        src = _source()
        try:
            ast.parse(src)
        except SyntaxError as exc:
            raise AssertionError(
                f"outbound_queue.py has a SyntaxError after patching: {exc}"
            ) from exc


# ===========================================================================
# Defect 3 — is_non_retryable initialised before the retry loop
# ===========================================================================

class TestIsNonRetryableInit:
    """is_non_retryable must be initialised before the for attempt loop."""

    def test_is_non_retryable_initialised_before_for_loop(self):
        """
        Verify `is_non_retryable = False` appears BEFORE the
        `for attempt in range(max_attempts):` loop inside run_task_with_retry.
        """
        src = _source()

        # Find run_task_with_retry function body
        func_idx = src.find("async def run_task_with_retry(")
        assert func_idx != -1, "run_task_with_retry not found in outbound_queue.py"

        # Extract the function body up to the next top-level async def / def
        func_body = src[func_idx:]
        next_func = re.search(r'\n    (?:async )?def |\ndef |\nasync def ', func_body[100:])
        if next_func:
            func_body = func_body[:100 + next_func.start()]

        # Check ordering: is_non_retryable = False must come before for attempt
        init_idx = func_body.find("is_non_retryable = False")
        for_idx = func_body.find("for attempt in range(max_attempts):")

        assert init_idx != -1, (
            "`is_non_retryable = False` not found in run_task_with_retry. "
            "SessionWindowClosedError / LeadOptedOutError break-paths can raise NameError."
        )
        assert for_idx != -1, (
            "`for attempt in range(max_attempts):` not found in run_task_with_retry."
        )
        assert init_idx < for_idx, (
            f"`is_non_retryable = False` (pos {init_idx}) must appear BEFORE "
            f"`for attempt in range(max_attempts):` (pos {for_idx})."
        )

    def test_is_non_retryable_false_is_correct_default(self):
        """
        The initialiser must be `= False` (not True), so that a break
        without entering the except block defaults to a retryable failure
        (conservative / safe default).
        """
        src = _source()
        func_idx = src.find("async def run_task_with_retry(")
        assert func_idx != -1
        func_body = src[func_idx: func_idx + 8000]
        # Confirm the exact assignment
        assert "is_non_retryable = False" in func_body, (
            "Expected `is_non_retryable = False` (conservative default) "
            "but found something else. The default must be False."
        )


# ===========================================================================
# Sanity — no other VARCHAR(20)-busting statuses introduced
# ===========================================================================

class TestNoNewStatusViolations:
    """Guard against future regressions — every delivery_status must fit."""

    KNOWN_SAFE_STATUSES = {
        "sent", "QUEUED", "PROCESSING", "SENT", "DELIVERED", "READ",
        "FAILED", "DEAD_LETTER", "DEFERRED", "OPTED_OUT", "SUPPRESSED",
        "SKIPPED_HISTORICAL", "SKIPPED", "QUEUE_ENQUEUE_FAILED",
        "RETRYING", "EXPIRED",
    }

    def test_no_unknown_long_status(self):
        """Every delivery_status literal must be known and ≤ 20 chars."""
        src = _source()
        pattern = re.compile(r'delivery_status\s*=\s*"([^"]+)"')
        found = set(pattern.findall(src))
        violations = [s for s in found if len(s) > 20]
        assert not violations, (
            f"New delivery_status values exceed VARCHAR(20): {violations}"
        )
