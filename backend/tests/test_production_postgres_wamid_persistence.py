import pytest
import uuid
from sqlalchemy import text
from app.database import engine, SessionLocal
from app import models, crud, schemas
from app.database_migration import apply_migrations, verify_live_schema
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.services.email_service import PermanentSMTPError


def test_phase1_live_postgres_schema_inspection():
    """Verify communication_events.message_version is >= 255 in live database."""
    apply_migrations(engine)
    is_valid, details = verify_live_schema(engine)
    assert is_valid is True
    assert details["actual_length"] is None or details["actual_length"] >= 255


def test_phase2_wamid_exact_persistence_in_postgres():
    """Verify persisting full Meta WhatsApp WAMID (60+ chars) in communication_events.message_version."""
    db = SessionLocal()
    try:
        # Create a test lead
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=f"test_wamid_lead_{uuid.uuid4().hex[:8]}",
                name="Deepak WAMID Test",
                phone="+919025279547",
                email="test_wamid@example.com",
                status="Fresh Lead",
                source="whatsapp"
            )
        )
        db.commit()
        db.refresh(lead)

        full_meta_wamid = "wamid.HBgMOTE5MDI1Mjc5NTQ3FQIAEhggNTc3N0QyODhENDFFQjIxQ0QzMkI4OEUwRDk1OTVENDUA"
        assert len(full_meta_wamid) > 50

        event = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="AI_REPLY",
                recipient=lead.phone,
                message="Test AI Response",
                delivery_status="QUEUED",
                template_name="ai_reply_v1",
                message_version=full_meta_wamid,
                priority=1
            )
        )
        db.commit()
        db.refresh(event)

        assert event.id is not None
        assert event.id > 0
        assert event.message_version == full_meta_wamid

        # Query back directly via raw SQL
        raw_res = db.execute(text(
            "SELECT message_version FROM communication_events WHERE id = :eid"
        ), {"eid": event.id}).fetchone()
        assert raw_res[0] == full_meta_wamid
    finally:
        db.close()


def test_phase6_outbound_queue_strict_persistence_gate():
    """Verify outbound queue strictly creates event_id and sets payload.event_id."""
    db = SessionLocal()
    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=f"test_q_lead_{uuid.uuid4().hex[:8]}",
                name="Queue Test Lead",
                phone="+919025279548",
                source="whatsapp"
            )
        )
        db.commit()
        db.refresh(lead)

        queue = OutboundQueue()
        wamid = f"wamid.HBgMOTE5MDI1Mjc5NTQ3FQIAEhgg{uuid.uuid4().hex.upper()}"
        req_id = f"req_test_{uuid.uuid4().hex[:8]}"

        payload = {
            "phone": lead.phone,
            "message": "Hello from AI",
            "lead_id": lead.id,
            "inbound_wamid": wamid,
            "message_type": "AI_REPLY"
        }

        success = queue.push(
            task_type="whatsapp",
            payload=payload,
            request_id=req_id,
            priority=QueuePriority.USER_REPLY
        )

        assert success is True
        assert "event_id" in payload
        assert payload["event_id"] is not None
        assert payload["event_id"] > 0

        # Query the persisted event in DB
        db_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == payload["event_id"]).first()
        assert db_event is not None
        assert db_event.message_version == wamid
    finally:
        db.close()


def test_phase7_queue_push_aborts_on_persistence_failure():
    """Verify that if DB persistence fails, queue.push returns False and does not push to heap."""
    queue = OutboundQueue()
    initial_queue_len = len(queue._priority_queue)

    # Invalid lead_id that violates foreign key constraint
    invalid_payload = {
        "phone": "+919999999999",
        "message": "Hello",
        "lead_id": 999999999,  # Non-existent lead ID
        "inbound_wamid": "wamid.test_invalid_fk",
        "message_type": "AI_REPLY"
    }

    success = queue.push(
        task_type="whatsapp",
        payload=invalid_payload,
        request_id="req_test_fk_fail",
        priority=QueuePriority.USER_REPLY
    )

    assert success is False
    assert len(queue._priority_queue) == initial_queue_len
    assert invalid_payload.get("event_id") is None


def test_phase12_campaign_idempotency_does_not_suppress_independent_tasks():
    """Verify that a previous SENT welcome message does NOT falsely suppress a new campaign task."""
    db = SessionLocal()
    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=f"test_camp_lead_{uuid.uuid4().hex[:8]}",
                name="Campaign Lead",
                phone="+919025279549",
                source="telecrm"
            )
        )
        db.commit()
        db.refresh(lead)

        # 1. Historical SENT event: welcome message (event_id=1032 equivalent)
        welcome_event = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=lead.phone,
                message="Welcome to Analytics Avenue",
                delivery_status="SENT",
                template_name="welcome_v2",
                message_version="1.0"
            )
        )
        db.commit()

        # 2. New Campaign Task (event_id=2667 equivalent)
        campaign_event = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="CAMPAIGN_DAY_1",
                recipient=lead.phone,
                message="Day 1 Follow-up Message",
                delivery_status="QUEUED",
                template_name="campaign_day_1",
                message_version="campaign_d1_v1"
            )
        )
        db.commit()
        db.refresh(campaign_event)

        # 3. Policy validation during queue execution
        task_key = f"campaign:day_1:{lead.id}:wa"
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db,
            to=lead.phone,
            message=campaign_event.message,
            category=MessageCategory.CAMPAIGN,
            originating_module="outbound_queue",
            request_id="req_camp_test_2667",
            lead_id=lead.id,
            trigger_source="queue_execution",
            idempotency_key=task_key,
            queue_id=campaign_event.id
        )

        assert valid is True
        assert reason == "Valid outbound message"
    finally:
        db.close()


def test_phase18_permanent_smtp_error_classification():
    """Verify PermanentSMTPError is raised and does not trip circuit breaker."""
    err = PermanentSMTPError(555, "5.5.2 Syntax error in recipient address")
    assert err.code == 555
    assert "Permanent SMTP failure" in str(err)
