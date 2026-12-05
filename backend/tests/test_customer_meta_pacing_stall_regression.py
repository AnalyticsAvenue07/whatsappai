import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock, AsyncMock
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models, crud
from app.database import Base
from app.config import settings
from app.services.outbound_queue import (
    OutboundQueue,
    QueuePriority,
    QueueLane,
)


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture(scope="function")
def in_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return TestingSession


def _create_test_lead(db, lead_id: int = 1, name: str = "Test Lead", phone: str = "919876543210"):
    lead = models.Lead(
        id=lead_id,
        name=name,
        phone=phone,
        status="Fresh",
        opted_out=False,
        historical_import=False,
        welcome_whatsapp_sent=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


# ── Test 1: Queue one task, dispatch it ─────────────────────────────────────────
@pytest.mark.anyio
async def test_queue_one_task_and_dispatch(in_memory_db, caplog):
    """
    REGRESSION TEST 1:
    Queue one task and verify it is selected and dispatched successfully,
    decreasing queue depth to 0.
    """
    db = in_memory_db()
    lead = _create_test_lead(db, lead_id=101)
    lead_id = lead.id
    lead_phone = lead.phone
    db.close()

    oq = OutboundQueue()
    oq.running = True

    payload = {
        "lead_id": lead_id,
        "event_id": 801,
        "phone": lead_phone,
        "message": "Welcome greeting",
        "template_name": "aa_freshlead_welcome_v1",
        "message_type": "template",
    }
    oq._customer_queue.append((QueuePriority.WELCOME_WHATSAPP, 1, "whatsapp", payload, "req_101", "key_101"))
    oq._customer_event.set()

    with caplog.at_level(logging.INFO), \
         patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
         patch.object(oq, "_bounded_run", new_callable=AsyncMock) as mock_run:

        worker_task = asyncio.create_task(oq._customer_worker())
        await asyncio.sleep(0.5)

        oq.running = False
        oq._customer_event.set()
        await worker_task

    assert mock_run.await_count == 1
    assert len(oq._customer_queue) == 0

    logs = [r.message for r in caplog.records]
    assert any("CUSTOMER_META_TASK_SELECTED" in m for m in logs)
    assert any("CUSTOMER_META_WORKER_STATE | state=DISPATCHING" in m for m in logs)


# ── Test 2: Reproduction of Production Stall Bug ────────────────────────────────
@pytest.mark.anyio
async def test_reproduce_stall_when_queue_nonempty_and_cooldown_zero(in_memory_db, caplog):
    """
    REPRODUCTION TEST:
    reproducing:
      queue_depth > 0
      cooldown_remaining = 0
      CUSTOMER_META_TASK_SELECTED produced without requiring another enqueue.

    In the unpatched code:
    The worker is stuck in `await asyncio.wait_for(self._customer_event.wait(), timeout=2.0)`.
    Even though queue_depth > 0 and cooldown_remaining = 0, because no new enqueue occurred,
    the worker timed out every 2 seconds, bypassing the queue loop completely.
    """
    db = in_memory_db()
    lead = _create_test_lead(db, lead_id=501)

    pstate = models.WhatsAppPacingState(
        id=1,
        last_send_at=datetime.now(timezone.utc) - timedelta(seconds=600),
        hourly_send_count=1
    )
    db.add(pstate)

    ev = models.CommunicationEvent(
        id=901,
        lead_id=lead.id,
        channel="whatsapp",
        recipient=lead.phone,
        message="Test message",
        delivery_status="QUEUED",
        retry_count=0,
        message_type="template",
        template_name="aa_freshlead_welcome_v1",
        created_at=datetime.now(timezone.utc)
    )
    db.add(ev)
    db.commit()
    lead_id = lead.id
    lead_phone = lead.phone
    db.close()

    oq = OutboundQueue()
    oq.running = True

    payload = {
        "lead_id": lead_id,
        "event_id": 901,
        "phone": lead_phone,
        "message": "Test message",
        "template_name": "aa_freshlead_welcome_v1",
        "message_type": "template",
    }
    oq._customer_queue.append((QueuePriority.WELCOME_WHATSAPP, 1, "whatsapp", payload, "req_repro_501", "key_repro_501"))
    oq._customer_event.clear()

    assert len(oq._customer_queue) == 1

    with caplog.at_level(logging.INFO), \
         patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
         patch.object(oq, "_bounded_run", new_callable=AsyncMock) as mock_run:

        worker_task = asyncio.create_task(oq._customer_worker())
        await asyncio.sleep(2.5)

        oq.running = False
        oq._customer_event.set()
        await worker_task

    task_selected_logs = [rec.message for rec in caplog.records if "CUSTOMER_META_TASK_SELECTED" in rec.message]
    pacing_ready_logs = [rec.message for rec in caplog.records if "CUSTOMER_META_PACING_READY" in rec.message]

    assert len(pacing_ready_logs) > 0, "Expected CUSTOMER_META_PACING_READY when cooldown is 0"
    assert len(task_selected_logs) > 0, "Expected CUSTOMER_META_TASK_SELECTED when cooldown is 0 without new enqueue"
    assert len(oq._customer_queue) == 0


# ── Test 3: Queue 34 tasks, pacing blocks next task, advance time wakes it ───────
@pytest.mark.anyio
async def test_queue_34_tasks_pacing_and_automatic_wakeup_advancing_time(in_memory_db, caplog):
    """
    REGRESSION TEST:
    1. Queue 34 tasks.
    2. After first send, pacing blocks next task.
    3. Advance time beyond 5 minutes.
    4. Worker automatically wakes.
    5. Exactly one next task is selected.
    6. It dispatches successfully.
    7. Queue decreases from 34 to 33.
    8. Next pacing interval is established.
    """
    db = in_memory_db()
    lead = _create_test_lead(db, lead_id=601)
    lead_id = lead.id
    lead_phone = lead.phone

    # Initially last send was 600s ago so first task can dispatch immediately
    pstate = models.WhatsAppPacingState(
        id=1,
        last_send_at=datetime.now(timezone.utc) - timedelta(seconds=600),
        hourly_send_count=0
    )
    db.add(pstate)
    db.commit()
    db.close()

    oq = OutboundQueue()
    oq.running = True

    # Enqueue 34 tasks
    for i in range(1, 35):
        payload = {
            "lead_id": lead_id,
            "event_id": 1000 + i,
            "phone": lead_phone,
            "message": f"Message {i}",
            "template_name": "aa_freshlead_welcome_v1",
            "message_type": "template",
        }
        oq._customer_queue.append((QueuePriority.WELCOME_WHATSAPP, i, "whatsapp", payload, f"req_34_{i}", f"key_34_{i}"))

    assert len(oq._customer_queue) == 34

    real_sleep = asyncio.sleep
    simulated_sleep_calls = []

    async def mock_sleep_step(seconds, *args, **kwargs):
        simulated_sleep_calls.append(seconds)
        # Advance the DB timestamp to simulate 5 minutes having passed!
        db_adv = in_memory_db()
        st = db_adv.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
        if st:
            st.last_send_at = datetime.now(timezone.utc) - timedelta(seconds=350)
            db_adv.commit()
        db_adv.close()
        # Fast-forward sleep
        await real_sleep(0.01)

    with caplog.at_level(logging.INFO), \
         patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
         patch("asyncio.sleep", side_effect=mock_sleep_step), \
         patch.object(oq, "_bounded_run", new_callable=AsyncMock) as mock_run:

        worker_task = asyncio.create_task(oq._customer_worker())

        # Allow time for:
        # 1. Dispatch 1st task (queue -> 33)
        # 2. Hit pacing gate (cooldown ~300s), sleep called
        # 3. mock_sleep advances DB state
        # 4. Worker wakes automatically, selects 2nd task (queue -> 32)
        # 5. Hit pacing gate for 3rd task
        for _ in range(30):
            if mock_run.await_count >= 2:
                break
            await real_sleep(0.05)

        oq.running = False
        oq._customer_event.set()
        await worker_task

    # Exactly 2 tasks dispatched across the 2 pacing windows
    assert mock_run.await_count == 2
    assert len(oq._customer_queue) == 32

    logs = [r.message for r in caplog.records]
    waiting_logs = [m for m in logs if "CUSTOMER_META_WAITING_FOR_PACING" in m]
    pacing_ready_logs = [m for m in logs if "CUSTOMER_META_PACING_READY" in m]
    task_selected_logs = [m for m in logs if "CUSTOMER_META_TASK_SELECTED" in m]

    assert len(waiting_logs) >= 1, "Expected worker to enter WAITING_FOR_PACING"
    assert len(pacing_ready_logs) >= 2, "Expected CUSTOMER_META_PACING_READY for both dispatches"
    assert len(task_selected_logs) >= 2, "Expected CUSTOMER_META_TASK_SELECTED for both dispatches"


# ── Test 4: No Concurrent Customer Sends (Sequential Dispatch) ──────────────────
@pytest.mark.anyio
async def test_no_concurrent_customer_sends(in_memory_db):
    """
    REGRESSION TEST:
    Verify that customer tasks are never dispatched concurrently.
    Only one dispatch execution is active at any time.
    """
    db = in_memory_db()
    lead = _create_test_lead(db, lead_id=701)
    lead_id = lead.id
    lead_phone = lead.phone
    db.close()

    oq = OutboundQueue()
    oq.running = True

    concurrent_count = 0
    max_concurrent = 0

    async def mock_bounded_run_tracking(task_type, payload, request_id, task_key):
        nonlocal concurrent_count, max_concurrent
        concurrent_count += 1
        max_concurrent = max(max_concurrent, concurrent_count)
        await asyncio.sleep(0.05)
        concurrent_count -= 1

    # Queue 2 P0 tasks (both eligible immediately)
    payload1 = {"lead_id": lead_id, "event_id": 701, "phone": lead_phone, "message": "Reply 1", "message_type": "text"}
    payload2 = {"lead_id": lead_id, "event_id": 702, "phone": lead_phone, "message": "Reply 2", "message_type": "text"}

    oq._customer_queue.append((QueuePriority.USER_REPLY, 1, "whatsapp", payload1, "req_p0_1", "key_p0_1"))
    oq._customer_queue.append((QueuePriority.USER_REPLY, 2, "whatsapp", payload2, "req_p0_2", "key_p0_2"))
    oq._customer_event.set()

    with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
         patch.object(oq, "_bounded_run", side_effect=mock_bounded_run_tracking):

        worker_task = asyncio.create_task(oq._customer_worker())
        await asyncio.sleep(0.25)

        oq.running = False
        oq._customer_event.set()
        await worker_task

    assert max_concurrent == 1, f"Concurrency violation: max concurrent customer dispatches was {max_concurrent}"
    assert len(oq._customer_queue) == 0


# ── Test 5: Worker Restart with Queued Tasks Resumes Automatically ──────────────
@pytest.mark.anyio
async def test_worker_restart_with_queued_tasks_resumes_automatically(in_memory_db, caplog):
    """
    REGRESSION TEST:
    Verify that when worker restarts with queued tasks already in DB,
    tasks are restored and worker resumes processing automatically when eligible.
    """
    db = in_memory_db()
    lead = _create_test_lead(db, lead_id=801)

    # Cooldown is 0 (last send was 10 mins ago)
    pstate = models.WhatsAppPacingState(
        id=1,
        last_send_at=datetime.now(timezone.utc) - timedelta(seconds=600),
        hourly_send_count=1
    )
    db.add(pstate)

    # 3 pending events in DB before restart
    for i in range(1, 4):
        ev = models.CommunicationEvent(
            id=8000 + i,
            lead_id=lead.id,
            channel="whatsapp",
            recipient=lead.phone,
            message=f"Restart test {i}",
            delivery_status="QUEUED",
            retry_count=0,
            message_type="template",
            template_name="aa_freshlead_welcome_v1",
            created_at=datetime.now(timezone.utc) - timedelta(seconds=100 - i)
        )
        db.add(ev)
    db.commit()
    db.close()

    # Simulate fresh OutboundQueue on worker restart
    oq = OutboundQueue()

    with caplog.at_level(logging.INFO), \
         patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
         patch.object(oq, "_bounded_run", new_callable=AsyncMock) as mock_run:

        # Call start() which triggers _recover_queued_tasks and starts _customer_worker
        await oq.start()
        await asyncio.sleep(0.5)

        await oq.stop()

    assert mock_run.await_count >= 1, "Worker restart failed to resume and dispatch eligible queued task"
    logs = [r.message for r in caplog.records]
    assert any("CUSTOMER_META_TASK_SELECTED" in m for m in logs)


# ── Test 6: New Enqueue While Worker Waits Wakes It Appropriately ───────────────
@pytest.mark.anyio
async def test_new_enqueue_while_worker_waits_wakes_it_appropriately(in_memory_db, caplog):
    """
    REGRESSION TEST:
    While worker is waiting in pacing cooldown for non-P0 tasks,
    a new incoming P0 task arrives and immediately wakes the worker to dispatch with zero delay.
    """
    db = in_memory_db()
    lead = _create_test_lead(db, lead_id=901)
    lead_id = lead.id
    lead_phone = lead.phone

    # Pacing active: last send was 10s ago, cooldown ~290s
    pstate = models.WhatsAppPacingState(
        id=1,
        last_send_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        hourly_send_count=1
    )
    db.add(pstate)
    db.commit()
    db.close()

    oq = OutboundQueue()
    oq.running = True

    # Put a non-P0 task in queue
    non_p0_payload = {
        "lead_id": lead_id,
        "event_id": 9001,
        "phone": lead_phone,
        "message": "Campaign message",
        "template_name": "aa_freshlead_welcome_v1",
        "message_type": "template",
    }
    oq._customer_queue.append((QueuePriority.CAMPAIGN, 1, "whatsapp", non_p0_payload, "req_cam_1", "key_cam_1"))

    with caplog.at_level(logging.INFO), \
         patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
         patch.object(oq, "_bounded_run", new_callable=AsyncMock) as mock_run:

        worker_task = asyncio.create_task(oq._customer_worker())
        # Let worker enter WAITING_FOR_PACING
        await asyncio.sleep(0.2)

        # Worker is waiting. Now enqueue an urgent P0 AI reply
        p0_payload = {
            "lead_id": lead_id,
            "event_id": 9002,
            "phone": lead_phone,
            "message": "AI Candidate reply",
            "message_type": "text",
            "priority": QueuePriority.USER_REPLY,
        }
        oq.push("whatsapp", p0_payload, priority=QueuePriority.USER_REPLY, request_id="req_urgent_p0")

        # Give worker a moment to wake and dispatch P0
        await asyncio.sleep(0.5)

        oq.running = False
        oq._customer_event.set()
        await worker_task

    # P0 task must have been dispatched immediately
    assert mock_run.await_count == 1
    # Check that the dispatched task was indeed the P0 task
    called_payload = mock_run.call_args[0][1]
    assert called_payload.get("event_id") == 9002
    assert called_payload.get("message_type") == "text"

    # Non-P0 task remains in queue respecting pacing
    assert len(oq._customer_queue) == 1
