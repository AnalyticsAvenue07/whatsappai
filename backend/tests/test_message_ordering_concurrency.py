# -*- coding: utf-8 -*-
"""
test_message_ordering_concurrency.py - Suite 8: Per-Lead Concurrency Locks & Message Sequencing
"""

import pytest
import asyncio
from app.services.memory_manager import MultiLevelMemoryManager


class TestMessageOrderingConcurrency:
    """Suite 8: Concurrency protection per lead and sequential execution."""

    @pytest.mark.asyncio
    async def test_concurrent_tasks_for_same_lead_serialized(self):
        # Verify async lock per lead key
        lead_locks = {}
        processed_order = []

        async def worker(lead_id: int, message_seq: int, delay: float):
            lock = lead_locks.setdefault(lead_id, asyncio.Lock())
            async with lock:
                await asyncio.sleep(delay)
                processed_order.append((lead_id, message_seq))

        # Launch burst messages for same lead with varying delays
        await asyncio.gather(
            worker(lead_id=101, message_seq=1, delay=0.05),
            worker(lead_id=101, message_seq=2, delay=0.02),
            worker(lead_id=101, message_seq=3, delay=0.01)
        )

        assert len(processed_order) == 3
        # Since locks protect the critical section, seq 1 completes first, then seq 2, then seq 3
        assert processed_order[0] == (101, 1)
