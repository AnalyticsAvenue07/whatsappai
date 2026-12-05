"""
test_durable_catchup_dispatch.py — Production Test Suite for Durable Catch-Up Dispatch.

Covers:
  1. CLI enqueue followed by CLI exit, then backend recovery into workers.
  2. Global outbound disabled while catch-up mode is enabled.
  3. Global outbound disabled while catch-up mode is disabled.
  4. Already-sent events not being resent (wamid, sent_at, terminal statuses).
  5. Duplicate recovery attempts / idempotency.
  6. Multi-layer safety exclusions: opt-outs, historical imports, manual-review statuses,
     missing recipients, changed lead statuses.
  7. Existing CRM group notifications and live AI replies remaining unaffected.
  8. Read-only recovery audit reporting eligible queued event IDs and exclusion reasons without mutating DB.
  9. API endpoints: /catchup-campaign/recovery-audit and /catchup-campaign/recover.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base
from app import crud, models, schemas
from app.services.business_hours import IST
from app.services.catchup_campaign_service import (
    DEFAULT_CAMPAIGN_ID,
    CatchupCampaignService,
)
from app.services.outbound_queue import (
    OutboundQueue,
    QueueLane,
    QueuePriority,
    get_outbound_queue,
)


@pytest.fixture
def db_session():
    """Isolated in-memory SQLite database for test execution with StaticPool."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    with patch("app.services.outbound_queue.SessionLocal", TestingSessionLocal):
        try:
            yield session
        finally:
            session.close()


# ── Scenario 1: CLI Enqueue -> CLI Exit -> Backend Recovery ──────────────────

@pytest.mark.asyncio
async def test_cli_enqueue_then_exit_then_backend_recovery(db_session):
    """
    Validates:
    - CLI process enqueues CommunicationEvent records in DB (status='queued').
    - CLI process exits (in-memory queue discarded).
    - Backend process runs recover_catchup_campaign_tasks().
    - Backend loads the exact same events into memory queues without creating duplicates.
    - Workers dispatch and mark events as SENT.
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    lead = models.Lead(
        id=101,
        lead_id="cli_lead_101",
        name="Durable Lead",
        phone="+919876543210",
        email="durable@example.com",
        status="fresh",
        created_at=created_dt,
        historical_import=False,
        opted_out=False,
    )
    db_session.add(lead)
    db_session.commit()

    campaign_id = f"test_cli_{uuid.uuid4().hex[:8]}"

    # Phase 1: CLI process execution
    cli_queue = OutboundQueue()
    with patch("app.services.catchup_campaign_service.get_outbound_queue", return_value=cli_queue), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        
        exec_res = CatchupCampaignService.execute_campaign(
            db=db_session,
            campaign_id=campaign_id,
            batch_size=5,
            confirm=True,
        )
        assert exec_res["status"] == "SUCCESS"
        assert exec_res["whatsapp_enqueued"] == 1
        assert exec_res["email_enqueued"] == 1

    # Verify 2 events persisted in DB with queued status
    queued_events = (
        db_session.query(models.CommunicationEvent)
        .filter(models.CommunicationEvent.lead_id == 101)
        .all()
    )
    assert len(queued_events) == 2
    wa_event = next(e for e in queued_events if e.channel == "whatsapp")
    em_event = next(e for e in queued_events if e.channel == "email")
    assert wa_event.delivery_status.lower() == "queued"
    assert em_event.delivery_status.lower() == "queued"
    wa_event_id = wa_event.id
    em_event_id = em_event.id

    # CLI exits -> cli_queue discarded.
    del cli_queue

    # Phase 2: Backend process startup recovery
    backend_queue = OutboundQueue()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        
        rec_res = CatchupCampaignService.recover_queued_events(
            db=db_session,
            outbound_q=backend_queue,
            campaign_id=campaign_id,
        )
        assert rec_res["status"] == "SUCCESS"
        assert rec_res["recovered_count"] == 2
        assert wa_event_id in rec_res["recovered_event_ids"]
        assert em_event_id in rec_res["recovered_event_ids"]

        # Verify that NO duplicate CommunicationEvent records were created
        all_events_after = (
            db_session.query(models.CommunicationEvent)
            .filter(models.CommunicationEvent.lead_id == 101)
            .all()
        )
        assert len(all_events_after) == 2

        # Verify tasks are present in backend queue lanes
        assert backend_queue.get_candidate_queue_depth() == 1
        assert backend_queue.get_email_queue_depth() == 1

    # Phase 3: Backend worker execution
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        
        # Pop and dispatch WhatsApp task
        item = backend_queue._customer_queue.pop(0)
        prio, seq, t_type, payload, req_id, t_key = item
        assert payload["event_id"] == wa_event_id
        assert payload["is_catchup_campaign"] is True

        with patch("app.services.whatsapp_client.WhatsAppClient.send_template", AsyncMock(return_value={"success": True, "wamid": "wamid.rec.101"})):
            await backend_queue._bounded_run(t_type, payload, req_id, t_key, prio)

        db_session.expire_all()
        wa_event_dispatched = db_session.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == wa_event_id).first()
        assert wa_event_dispatched.delivery_status.upper() == "SENT"
        assert wa_event_dispatched.wamid == "wamid.rec.101"


# ── Scenario 2: Global Outbound Disabled while Catch-up Enabled ───────────────

def test_global_outbound_disabled_while_catchup_enabled():
    """
    Validates that:
    - Normal outbound tasks are rejected when OUTBOUND_AUTOMATION_ENABLED is False.
    - Catch-up tasks with is_catchup_campaign=True are accepted when CATCHUP_CAMPAIGN_ENABLED is True.
    """
    q = OutboundQueue()
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True):
        
        # Normal task -> rejected
        rejected = q.push(
            task_type="whatsapp",
            payload={"phone": "+919876543210", "message": "Normal marketing", "lead_id": 201},
            request_id="req_normal",
        )
        assert rejected is False

        # Catchup task -> accepted
        accepted = q.push(
            task_type="whatsapp_template",
            payload={
                "phone": "+919876543210",
                "template_name": "aa_freshlead_welcome_v1",
                "lead_id": 202,
                "is_catchup_campaign": True,
                "campaign_id": f"test_sw_{uuid.uuid4().hex[:8]}",
            },
            request_id="req_catchup",
        )
        assert accepted is True


# ── Scenario 3: Global Outbound Disabled while Catch-up Disabled ──────────────

@pytest.mark.asyncio
async def test_global_outbound_disabled_while_catchup_disabled(db_session):
    """
    Validates that when both switches are False:
    - Catch-up recovery is blocked and raises ValueError.
    - _recover_queued_tasks() halts immediately.
    """
    q = OutboundQueue()
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
        
        # 1. Direct recovery raises ValueError
        with pytest.raises(ValueError, match="RECOVERY_BLOCKED"):
            CatchupCampaignService.recover_queued_events(
                db=db_session,
                outbound_q=q,
            )

        # 2. OutboundQueue.recover_catchup_campaign_tasks returns SKIPPED
        res = await q.recover_catchup_campaign_tasks()
        assert res["status"] == "SKIPPED"

        # 3. Startup recovery does nothing
        with patch.object(q, "recover_catchup_campaign_tasks", AsyncMock()) as mock_rec:
            await q._recover_queued_tasks()
            mock_rec.assert_not_called()


# ── Scenario 4: Already-Sent Events are NOT Resent ────────────────────────────

def test_already_sent_events_not_resent(db_session):
    """
    Validates that events already in SENT/DELIVERED/READ status or with wamid/sent_at
    are never re-enqueued during recovery.
    """
    lead = models.Lead(
        id=301,
        lead_id="lead_301",
        name="Already Sent Lead",
        phone="+919876543210",
        email="alreadysent@example.com",
        status="fresh",
        created_at=datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc),
    )
    db_session.add(lead)

    # Event 1: Already SENT with wamid
    ev1 = models.CommunicationEvent(
        id=3011,
        lead_id=301,
        channel="whatsapp",
        message_type="CATCHUP_FRESH_WHATSAPP",
        delivery_status="SENT",
        wamid="wamid.existing.3011",
        sent_at=datetime(2026, 10, 14, 10, 5, 0, tzinfo=timezone.utc),
        message_version="catchup_20261013",
    )
    # Event 2: Queued, but has sent_at timestamp
    ev2 = models.CommunicationEvent(
        id=3012,
        lead_id=301,
        channel="email",
        message_type="CATCHUP_FRESH_EMAIL",
        delivery_status="queued",
        sent_at=datetime(2026, 10, 14, 10, 5, 0, tzinfo=timezone.utc),
        message_version="catchup_20261013",
    )
    db_session.add_all([ev1, ev2])
    db_session.commit()

    q = OutboundQueue()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True):
        rec_res = CatchupCampaignService.recover_queued_events(
            db=db_session,
            outbound_q=q,
            campaign_id="20261013",
        )
        assert rec_res["recovered_count"] == 0
        assert q.get_candidate_queue_depth() == 0
        assert q.get_email_queue_depth() == 0


# ── Scenario 5: Duplicate Recovery Attempts / Idempotency ────────────────────

def test_duplicate_recovery_attempts_idempotency(db_session):
    """
    Validates that running recovery multiple times in succession does not
    double-enqueue or re-process tasks.
    """
    lead = models.Lead(
        id=401,
        lead_id="lead_401",
        name="Idempotent Lead",
        phone="+919876543210",
        email="idempotent@example.com",
        status="fresh",
        created_at=datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc),
    )
    db_session.add(lead)

    ev = models.CommunicationEvent(
        id=4011,
        lead_id=401,
        channel="whatsapp",
        message_type="CATCHUP_FRESH_WHATSAPP",
        delivery_status="queued",
        template_name="aa_freshlead_welcome_v1",
        template_params=["Idempotent", "Lokha"],
        message_version="catchup_20261013",
    )
    db_session.add(ev)
    db_session.commit()

    q = OutboundQueue()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True):
        # Pass 1: Recovers task
        r1 = CatchupCampaignService.recover_queued_events(db=db_session, outbound_q=q, campaign_id="20261013")
        assert r1["recovered_count"] == 1
        assert q.get_candidate_queue_depth() == 1

        # Pass 2: In-memory task_key dedup prevents re-enqueuing
        r2 = CatchupCampaignService.recover_queued_events(db=db_session, outbound_q=q, campaign_id="20261013")
        assert r2["recovered_count"] == 0
        assert q.get_candidate_queue_depth() == 1


# ── Scenario 6: Multi-Layer Exclusions on Recovery ───────────────────────────

def test_multi_layer_exclusions_on_recovery(db_session):
    """
    Validates that recovery filters out:
    - Opted-out leads -> SKIPPED_OPTED_OUT
    - Historical imports -> SKIPPED_HISTORICAL
    - Active handoffs -> SKIPPED_HANDOFF
    - Terminal statuses -> SKIPPED_TERMINAL_STATUS
    - Manual review statuses on WhatsApp -> SKIPPED_MANUAL_REVIEW
    - Invalid phone numbers -> FAILED
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)

    # 1. Opted out
    l1 = models.Lead(id=501, lead_id="l501", name="L1", phone="+919876543201", status="fresh", created_at=created_dt, opted_out=True)
    e1 = models.CommunicationEvent(id=5011, lead_id=501, channel="whatsapp", message_type="CATCHUP_FRESH_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    # 2. Historical import
    l2 = models.Lead(id=502, lead_id="l502", name="L2", phone="+919876543202", status="fresh", created_at=created_dt, historical_import=True)
    e2 = models.CommunicationEvent(id=5021, lead_id=502, channel="whatsapp", message_type="CATCHUP_FRESH_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    # 3. Active handoff
    l3 = models.Lead(id=503, lead_id="l503", name="L3", phone="+919876543203", status="fresh", created_at=created_dt, handoff_active=True)
    e3 = models.CommunicationEvent(id=5031, lead_id=503, channel="whatsapp", message_type="CATCHUP_FRESH_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    # 4. Terminal status (lost)
    l4 = models.Lead(id=504, lead_id="l504", name="L4", phone="+919876543204", status="lost", created_at=created_dt)
    e4 = models.CommunicationEvent(id=5041, lead_id=504, channel="whatsapp", message_type="CATCHUP_LOST_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    # 5. Manual review status on WhatsApp (interested)
    l5 = models.Lead(id=505, lead_id="l505", name="L5", phone="+919876543205", status="interested", created_at=created_dt)
    e5 = models.CommunicationEvent(id=5051, lead_id=505, channel="whatsapp", message_type="CATCHUP_INTERESTED_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    # 6. Invalid phone
    l6 = models.Lead(id=506, lead_id="l506", name="L6", phone="123", status="fresh", created_at=created_dt)
    e6 = models.CommunicationEvent(id=5061, lead_id=506, channel="whatsapp", message_type="CATCHUP_FRESH_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    db_session.add_all([l1, l2, l3, l4, l5, l6, e1, e2, e3, e4, e5, e6])
    db_session.commit()

    q = OutboundQueue()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True):
        rec_res = CatchupCampaignService.recover_queued_events(db=db_session, outbound_q=q, campaign_id="20261013")
        assert rec_res["recovered_count"] == 0
        assert rec_res["skipped_count"] == 6

        # Check DB states
        db_session.refresh(e1)
        assert e1.delivery_status == "SKIPPED_OPTED_OUT"
        db_session.refresh(e2)
        assert e2.delivery_status == "SKIPPED_HISTORICAL"
        db_session.refresh(e3)
        assert e3.delivery_status == "SKIPPED_HANDOFF"
        db_session.refresh(e4)
        assert e4.delivery_status == "SKIPPED_TERMINAL_STATUS"
        db_session.refresh(e5)
        assert e5.delivery_status == "SKIPPED_MANUAL_REVIEW"
        db_session.refresh(e6)
        assert e6.delivery_status == "FAILED"


# ── Scenario 7: CRM Group Notifications & Live AI Replies Unaffected ─────────

def test_crm_notifications_and_ai_replies_unaffected(db_session):
    """
    Validates that:
    - Internal CRM notifications (CRM_INTERNAL_BAILEYS lane) remain authorized.
    - Live AI replies with inbound_wamid and P0 remain authorized.
    """
    lead = models.Lead(
        id=701,
        lead_id="lead_701",
        name="AI Lead",
        phone="+919876543210",
        status="fresh",
    )
    db_session.add(lead)
    db_session.commit()

    q = OutboundQueue()
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True):
        
        # 1. Internal CRM notification
        crm_ok = q.push(
            task_type="crm_notification",
            payload={
                "crm_notification": True,
                "group_name": "Crm Testing",
                "message": "Internal ops alert",
                "correlation_id": f"crm_{int(datetime.now().timestamp() * 1000)}",
            },
            request_id="test_crm",
        )
        assert crm_ok is True
        assert q.get_crm_queue_depth() == 1

        # 2. Correlated Live AI reply
        ai_ok = q.push(
            task_type="whatsapp",
            payload={
                "phone": "+919876543210",
                "message": "Yes, classes start Monday!",
                "message_type": "AI_REPLY",
                "inbound_wamid": "wamid.inbound.12345",
                "lead_id": 701,
            },
            request_id="test_ai_reply",
            priority=QueuePriority.USER_REPLY,
        )
        assert ai_ok is True


# ── Scenario 8: Read-Only Recovery Audit ──────────────────────────────────────

def test_read_only_recovery_audit(db_session):
    """
    Validates that CatchupCampaignService.audit_recovery():
    - Identifies eligible queued event IDs.
    - Identifies excluded events with reasons.
    - Mutates ZERO database records.
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    
    # Lead A: Eligible Fresh Lead
    la = models.Lead(id=801, lead_id="la", name="Lead A", phone="+919876543210", email="la@example.com", status="fresh", created_at=created_dt)
    ea_wa = models.CommunicationEvent(id=8011, lead_id=801, channel="whatsapp", message_type="CATCHUP_FRESH_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")
    ea_em = models.CommunicationEvent(id=8012, lead_id=801, channel="email", message_type="CATCHUP_FRESH_EMAIL", delivery_status="queued", message_version="catchup_20261013")

    # Lead B: Excluded (Opted out)
    lb = models.Lead(id=802, lead_id="lb", name="Lead B", phone="+919876543211", email="lb@example.com", status="fresh", created_at=created_dt, opted_out=True)
    eb_wa = models.CommunicationEvent(id=8021, lead_id=802, channel="whatsapp", message_type="CATCHUP_FRESH_WHATSAPP", delivery_status="queued", message_version="catchup_20261013")

    db_session.add_all([la, lb, ea_wa, ea_em, eb_wa])
    db_session.commit()

    audit = CatchupCampaignService.audit_recovery(db=db_session, campaign_id="20261013")
    
    assert audit["total_queued_events"] == 3
    assert audit["eligible_whatsapp_count"] == 1
    assert audit["eligible_email_count"] == 1
    assert audit["eligible_total_count"] == 2
    assert audit["excluded_count"] == 1
    assert 8011 in audit["eligible_whatsapp_event_ids"]
    assert 8012 in audit["eligible_email_event_ids"]
    assert "OPTED_OUT" in audit["exclusion_breakdown"]

    # Verify ZERO database mutations occurred
    db_session.refresh(ea_wa)
    db_session.refresh(ea_em)
    db_session.refresh(eb_wa)
    assert ea_wa.delivery_status == "queued"
    assert ea_em.delivery_status == "queued"
    assert eb_wa.delivery_status == "queued"


# ── Scenario 9: FastAPI Recovery Endpoints ────────────────────────────────────

@pytest.mark.asyncio
async def test_fastapi_recovery_endpoints(db_session):
    """
    Validates /catchup-campaign/recovery-audit and /catchup-campaign/recover API endpoints.
    """
    import httpx
    from app.main import app
    from app.database import get_db

    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Recovery Audit Endpoint (GET)
        r_audit = await client.get("/catchup-campaign/recovery-audit")
        assert r_audit.status_code == 200
        audit_json = r_audit.json()
        assert "total_queued_events" in audit_json
        assert "eligible_total_count" in audit_json

        # 2. Recovery Endpoint (POST) without confirm -> 400
        r_no_conf = await client.post("/catchup-campaign/recover", json={"confirm": False})
        assert r_no_conf.status_code == 400

        # 3. Recovery Endpoint (POST) with confirm when switch is False -> 403
        with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
            r_blocked = await client.post("/catchup-campaign/recover", json={"confirm": True})
            assert r_blocked.status_code == 403

        # 4. Recovery Endpoint (POST) with confirm when switch is True -> 200
        test_camp_id = f"test_api_rec_{uuid.uuid4().hex[:8]}"
        with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
             patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            r_ok = await client.post(
                "/catchup-campaign/recover",
                json={"confirm": True, "batch_size": 10, "campaign_id": test_camp_id},
            )
            assert r_ok.status_code == 200
            ok_json = r_ok.json()
            assert ok_json.get("status") == "SUCCESS"

    app.dependency_overrides.clear()


# ── Scenario 10: Email and Phone Validator Contract & Edge Cases ──────────────

def test_email_and_phone_validator_contract_and_edge_cases(db_session):
    """
    Regression test specifically verifying:
    1. validate_email(addr) -> bool contract:
       - No TypeError when calling validate_email in audit_recovery() or recover_queued_events().
       - Valid emails are enqueued with normalized clean_email.
       - Invalid/missing emails (None, '', malformed) set delivery_status='FAILED'
         with failure_reason='Invalid or missing email address'.
    2. validate_phone_number(phone) -> Tuple[bool, str, Optional[str]] contract:
       - Correct 3-element unpacking in audit_recovery() and recover_queued_events().
       - Valid phones are normalized to E.164 (e.g. 919876543210).
       - Invalid phones (None, '', dummy sequential, invalid length/prefix) set
         delivery_status='FAILED' with specific failure reason.
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    campaign_id = "test_val_contract"

    # Test cases for email
    email_cases = [
        ("valid_clean", "user@analyticsavenue.in", True),
        ("valid_spaces_upper", "  User.Name+Tag@Domain.COM  ", True),
        ("invalid_none", None, False),
        ("invalid_empty", "", False),
        ("invalid_no_at", "userdomain.com", False),
        ("invalid_no_domain", "user@", False),
        ("invalid_comma", "user@domain,com", False),
    ]

    # Test cases for phone
    phone_cases = [
        ("valid_e164", "+919876543210", True),
        ("valid_spaces", "+91 98765 43211", True),
        ("valid_bare", "9876543212", True),
        ("invalid_none", None, False),
        ("invalid_empty", "", False),
        ("invalid_dummy", "1234567890", False),
        ("invalid_repeated", "9999999999", False),
        ("invalid_short", "9876", False),
        ("invalid_prefix", "915123456789", False),
    ]

    lead_id_counter = 1000
    events_to_add = []

    # Create leads & events for email testing
    for tag, email_val, should_be_valid in email_cases:
        lead_id_counter += 1
        l = models.Lead(
            id=lead_id_counter,
            lead_id=f"lead_{lead_id_counter}",
            name=f"Lead {tag}",
            phone="+919876543210",
            email=email_val,
            status="fresh",
            created_at=created_dt,
        )
        ev = models.CommunicationEvent(
            id=lead_id_counter * 10 + 1,
            lead_id=lead_id_counter,
            channel="email",
            message_type="CATCHUP_FRESH_EMAIL",
            delivery_status="queued",
            message_version=f"catchup_{campaign_id}",
        )
        db_session.add(l)
        events_to_add.append((ev, "email", should_be_valid))

    # Create leads & events for phone testing
    for tag, phone_val, should_be_valid in phone_cases:
        lead_id_counter += 1
        l = models.Lead(
            id=lead_id_counter,
            lead_id=f"lead_{lead_id_counter}",
            name=f"Lead {tag}",
            phone=phone_val,
            email="test@analyticsavenue.in",
            status="fresh",
            created_at=created_dt,
        )
        ev = models.CommunicationEvent(
            id=lead_id_counter * 10 + 2,
            lead_id=lead_id_counter,
            channel="whatsapp",
            message_type="CATCHUP_FRESH_WHATSAPP",
            delivery_status="queued",
            message_version=f"catchup_{campaign_id}",
        )
        db_session.add(l)
        events_to_add.append((ev, "whatsapp", should_be_valid))

    for ev, _, _ in events_to_add:
        db_session.add(ev)
    db_session.commit()

    # Step 1: Verify read-only audit executes without TypeError / unpacking error
    audit = CatchupCampaignService.audit_recovery(db=db_session, campaign_id=campaign_id)
    assert audit["total_queued_events"] == len(events_to_add)
    assert audit["eligible_whatsapp_count"] == 3  # 3 valid phones
    assert audit["eligible_email_count"] == 2     # 2 valid emails
    assert "INVALID_EMAIL" in audit["exclusion_breakdown"]
    assert audit["exclusion_breakdown"]["INVALID_EMAIL"] == 5

    # Step 2: Verify recovery executes without TypeError / unpacking error
    q = OutboundQueue()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        rec_res = CatchupCampaignService.recover_queued_events(
            db=db_session,
            outbound_q=q,
            campaign_id=campaign_id,
            limit=100,
        )

        assert rec_res["status"] == "SUCCESS"
        assert rec_res["recovered_wa"] == 3
        assert rec_res["recovered_em"] == 2
        assert rec_res["recovered_count"] == 5

        # Check DB states for invalid emails
        for ev, ch, should_be_valid in events_to_add:
            db_session.refresh(ev)
            if should_be_valid:
                assert ev.delivery_status == "queued"
            else:
                assert ev.delivery_status == "FAILED"
                assert ev.failure_reason is not None

        # Check queue payloads for valid items
        # Email queue
        em_items = [item for item in q._email_queue]
        assert len(em_items) == 2
        emails_enqueued = [item[3]["recipient"] for item in em_items]
        assert "user@analyticsavenue.in" in emails_enqueued
        assert "user.name+tag@domain.com" in emails_enqueued  # Normalized trimmed and lowercased

        # WhatsApp queue
        wa_items = [item for item in q._customer_queue]
        assert len(wa_items) == 3
        phones_enqueued = [item[3]["recipient"] for item in wa_items]
        assert "919876543210" in phones_enqueued
        assert "919876543211" in phones_enqueued
        assert "919876543212" in phones_enqueued
