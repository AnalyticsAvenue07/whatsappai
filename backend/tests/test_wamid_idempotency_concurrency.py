import pytest
import uuid
import random
import unittest.mock as mock
from sqlalchemy import text
from app.database import SessionLocal, Base, engine
from app.models import Lead, CommunicationEvent, IdempotencyKey, Conversation
from app.services.outbound_queue import OutboundQueue, QueuePriority
import app.crud as crud
import app.schemas as schemas

def _clean_test_records():
    db = SessionLocal()
    try:
        # Ensure column size in DB is VARCHAR(255)
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE communication_events ALTER COLUMN message_version TYPE VARCHAR(255);"))
            conn.commit()
    except Exception:
        pass

    try:
        test_lead_ids = [l.id for l in db.query(Lead).filter(Lead.lead_id.like("test_lead_%")).all()]
        if test_lead_ids:
            db.query(Conversation).filter(Conversation.lead_id.in_(test_lead_ids)).delete(synchronize_session=False)
            db.query(CommunicationEvent).filter(CommunicationEvent.lead_id.in_(test_lead_ids)).delete(synchronize_session=False)
            db.query(Lead).filter(Lead.id.in_(test_lead_ids)).delete(synchronize_session=False)
        db.query(IdempotencyKey).delete()
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()

@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=engine)
    _clean_test_records()
    yield
    _clean_test_records()

def test_push_with_inbound_wamid_persists_event_id():
    """Verify that push() successfully uses inbound_wamid and creates CommunicationEvent with event_id."""
    suffix = str(random.randint(10000, 99999))
    lead_id_str = f"test_lead_wamid_{suffix}"
    phone_str = f"+9199999{suffix}"
    db = SessionLocal()
    try:
        lead = crud.create_lead(db, schemas.LeadCreate(lead_id=lead_id_str, phone=phone_str, name="Test Lead WAMID"))
        lead_pk = lead.id
    finally:
        db.close()

    queue = OutboundQueue()
    inbound_wamid = f"wamid.HBgLMzk5OTk5MDAwMRUCABEYEjE_{suffix}"
    req_id = f"req_test_wamid_{suffix}"
    
    payload = {
        "lead_id": lead_pk,
        "phone": phone_str,
        "message": "Test AI reply grounded in curriculum",
        "inbound_wamid": inbound_wamid,
        "message_type": "AI_REPLY",
    }

    enqueued = queue.push(
        task_type="whatsapp",
        payload=payload,
        request_id=req_id,
        priority=QueuePriority.USER_REPLY
    )

    assert enqueued is True
    assert "event_id" in payload
    assert payload["event_id"] is not None
    assert payload["event_id"] > 0

    # Verify persisted in database
    db = SessionLocal()
    try:
        event = db.query(CommunicationEvent).filter(CommunicationEvent.id == payload["event_id"]).first()
        assert event is not None
        assert event.lead_id == lead_pk
        assert event.message_version == inbound_wamid
        assert event.delivery_status == "QUEUED"
    finally:
        db.close()

def test_push_crm_notification_with_inbound_wamid():
    """Verify CRM notification enqueuing creates CommunicationEvent with unique inbound_wamid idempotency."""
    suffix = str(random.randint(10000, 99999))
    lead_id_str = f"test_lead_crm_{suffix}"
    phone_str = f"+9199998{suffix}"
    db = SessionLocal()
    try:
        lead = crud.create_lead(db, schemas.LeadCreate(lead_id=lead_id_str, phone=phone_str, name="CRM Lead WAMID"))
        lead_pk = lead.id
    finally:
        db.close()

    queue = OutboundQueue()
    inbound_wamid = f"wamid.HBgLMzk5OTk5MDAwMhUCABEYEjI_{suffix}"
    req_id = f"req_test_crm_wamid_{suffix}"
    
    payload = {
        "lead_id": lead_pk,
        "group_name": "Crm Updates",
        "message": "🔥 HOT LEAD / CONSULTATION REQUEST\n👤 Lead: CRM Lead WAMID",
        "inbound_wamid": inbound_wamid,
        "crm_notification": True,
        "message_type": "CRM_NOTIFICATION",
    }

    enqueued = queue.push(
        task_type="whatsapp",
        payload=payload,
        request_id=req_id,
        priority=QueuePriority.CRM_NOTIFICATION
    )

    assert enqueued is True
    assert payload.get("event_id") is not None

    # Verify duplicate same WAMID is suppressed
    payload_dup = payload.copy()
    enqueued_dup = queue.push(
        task_type="whatsapp",
        payload=payload_dup,
        request_id=f"req_test_crm_wamid_dup_{suffix}",
        priority=QueuePriority.CRM_NOTIFICATION
    )
    assert enqueued_dup is False, "Duplicate same inbound_wamid must be suppressed"

def test_different_wamids_same_lead_not_suppressed():
    """Verify different inbound WAMIDs for the same lead are processed independently without collision."""
    suffix = str(random.randint(10000, 99999))
    lead_id_str = f"test_lead_multi_{suffix}"
    phone_str = f"+9199997{suffix}"
    db = SessionLocal()
    try:
        lead = crud.create_lead(db, schemas.LeadCreate(lead_id=lead_id_str, phone=phone_str, name="Multi WAMID Lead"))
        lead_pk = lead.id
    finally:
        db.close()

    queue = OutboundQueue()
    wamid_1 = f"wamid.MSG_1_{suffix}"
    wamid_2 = f"wamid.MSG_2_{suffix}"

    payload_1 = {
        "lead_id": lead_pk,
        "phone": phone_str,
        "message": "Response 1",
        "inbound_wamid": wamid_1,
        "message_type": "AI_REPLY",
    }
    payload_2 = {
        "lead_id": lead_pk,
        "phone": phone_str,
        "message": "Response 2",
        "inbound_wamid": wamid_2,
        "message_type": "AI_REPLY",
    }

    res_1 = queue.push("whatsapp", payload_1, f"req_1_{suffix}", QueuePriority.USER_REPLY)
    res_2 = queue.push("whatsapp", payload_2, f"req_2_{suffix}", QueuePriority.USER_REPLY)

    assert res_1 is True
    assert res_2 is True
    assert payload_1["event_id"] != payload_2["event_id"]

def test_db_persistence_failure_aborts_cleanly_without_none_event_id():
    """Verify that if DB fails during push(), it does not enqueue with event_id=None."""
    queue = OutboundQueue()
    payload = {
        "lead_id": 999999,
        "phone": "+919999600000",
        "message": "Failure injection test",
        "inbound_wamid": "wamid.FAIL_TEST",
        "message_type": "AI_REPLY",
    }

    # Mock SessionLocal to throw an exception
    with mock.patch("app.services.outbound_queue.SessionLocal", side_effect=Exception("Database connection timeout")):
        enqueued = queue.push("whatsapp", payload, "req_fail_01", QueuePriority.USER_REPLY)
        assert enqueued is False
        assert payload.get("event_id") is None
        assert queue.get_queue_depth() == 0
