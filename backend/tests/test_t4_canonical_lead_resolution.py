"""
test_t4_canonical_lead_resolution.py — Unit Tests for Canonical Lead Resolution & Deduplication (Task T4)

Verifies:
1. Three leads sharing one phone number deterministically resolve to the single active canonical lead.
2. Duplicate leads are explicitly marked with is_duplicate=True and canonical_lead_id.
3. Both whatsapp_cloud and message_handler entrypoints resolve to the exact same canonical lead.
4. Memory and conversation history from duplicate leads are safely unified under the canonical lead.
5. Pending follow-ups on duplicate leads are cancelled.
"""

import pytest
from datetime import datetime, timezone, timedelta
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.database import SessionLocal
from app.services.canonical_lead_resolver import CanonicalLeadResolver


@pytest.fixture
def db_session():
    db = SessionLocal()
    yield db
    db.close()


@pytest.fixture
def clean_test_leads(db_session: Session):
    test_phones = ["919876500001", "919876500002", "919876500003", "919876500004"]
    for p in test_phones:
        variants = CanonicalLeadResolver.get_candidate_phone_variants(p)
        leads = db_session.query(models.Lead).filter(models.Lead.phone.in_(variants)).all()
        for lead in leads:
            db_session.query(models.Conversation).filter(models.Conversation.lead_id == lead.id).delete()
            db_session.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).delete()
            db_session.delete(lead)
    db_session.commit()
    yield
    for p in test_phones:
        variants = CanonicalLeadResolver.get_candidate_phone_variants(p)
        leads = db_session.query(models.Lead).filter(models.Lead.phone.in_(variants)).all()
        for lead in leads:
            db_session.query(models.Conversation).filter(models.Conversation.lead_id == lead.id).delete()
            db_session.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).delete()
            db_session.delete(lead)
    db_session.commit()


def test_t4_three_leads_one_phone_deterministic_canonical_resolution(db_session: Session, clean_test_leads):
    """
    Test T4 Requirement:
    Three leads with one phone (e.g. historical duplicates) -> single canonical lead chosen
    deterministically (latest active / engaged lead), duplicate leads marked.
    """
    phone = "919876500001"
    now = datetime.now(timezone.utc)

    # Lead 1: Historical import, 3 days ago, inactive
    lead1 = models.Lead(
        lead_id=f"test_lead_hist_{phone}",
        phone=phone,
        name="Lead One (Historical)",
        historical_import=True,
        conversation_state="HISTORICAL",
        created_at=now - timedelta(days=3),
        updated_at=now - timedelta(days=3),
    )
    db_session.add(lead1)

    # Lead 2: Form lead, 2 days ago, idle
    lead2 = models.Lead(
        lead_id=f"test_lead_web_{phone}",
        phone=phone,
        name="Lead Two (Web Form)",
        historical_import=False,
        conversation_state="IDLE",
        created_at=now - timedelta(days=2),
        updated_at=now - timedelta(days=2),
    )
    db_session.add(lead2)

    # Lead 3: Active WhatsApp lead, 1 day ago, actively conversing with recent message
    lead3 = models.Lead(
        lead_id=f"test_lead_active_{phone}",
        phone=phone,
        name="Lead Three (Active WhatsApp)",
        historical_import=False,
        welcome_whatsapp_sent=True,
        conversation_state="ACTIVE_CONVERSATION",
        last_customer_message_at=now - timedelta(minutes=10),
        last_seen_at=now - timedelta(minutes=5),
        created_at=now - timedelta(days=1),
        updated_at=now - timedelta(minutes=5),
    )
    db_session.add(lead3)
    db_session.commit()

    # Resolve using phone number
    canonical = CanonicalLeadResolver.resolve(db_session, phone, request_id="req_t4_test_1")
    assert canonical is not None
    # Lead 3 must be selected deterministically
    assert canonical.id == lead3.id
    assert canonical.name == "Lead Three (Active WhatsApp)"
    assert not getattr(canonical, "is_duplicate", False)

    # Refresh duplicate leads and verify marking
    db_session.refresh(lead1)
    db_session.refresh(lead2)

    assert lead1.is_duplicate is True
    assert lead1.canonical_lead_id == lead3.id
    assert lead1.data.get("is_duplicate") is True
    assert lead1.data.get("canonical_lead_id") == lead3.id

    assert lead2.is_duplicate is True
    assert lead2.canonical_lead_id == lead3.id
    assert lead2.data.get("is_duplicate") is True
    assert lead2.data.get("canonical_lead_id") == lead3.id


def test_t4_both_entrypoints_resolve_identical_canonical_lead(db_session: Session, clean_test_leads):
    """
    Verify both whatsapp_cloud and message_handler (via crud.get_lead_by_phone)
    resolve to the exact same lead across phone format variations (+91 vs 91 vs 10-digit).
    """
    phone = "919876500002"
    now = datetime.now(timezone.utc)

    # Create one verified CRM lead with 24-character ObjectId and 10-digit phone
    lead_crm = models.Lead(
        lead_id="65966e44f8b6a894c684072e",
        phone="9876500002", # 10-digit
        name="CRM Synced Lead",
        historical_import=False,
        conversation_state="ACTIVE_CONVERSATION",
        created_at=now,
    )
    # Create duplicate lead with +91 format
    lead_inbound = models.Lead(
        lead_id=f"inbound_{phone}_12345",
        phone="+919876500002", # +91 format
        name="Inbound WhatsApp",
        historical_import=False,
        conversation_state="NEW",
        created_at=now - timedelta(hours=1),
    )
    db_session.add(lead_crm)
    db_session.add(lead_inbound)
    db_session.commit()

    # whatsapp_cloud style lookup (with +91 or clean digits)
    res_cloud = CanonicalLeadResolver.resolve(db_session, "+919876500002", request_id="cloud_test")
    # message_handler style lookup
    res_handler = crud.get_lead_by_phone(db_session, "9876500002", request_id="handler_test")

    assert res_cloud is not None
    assert res_handler is not None
    assert res_cloud.id == res_handler.id
    # Verified CRM lead (24-char ObjectId) preferred
    assert res_cloud.id == lead_crm.id


def test_t4_conversation_and_memory_migration_on_deduplication(db_session: Session, clean_test_leads):
    """
    Verify conversations and memory from duplicate leads are automatically
    consolidated under the canonical lead.
    """
    phone = "919876500003"
    now = datetime.now(timezone.utc)

    # Lead A (earlier lead with conversation and episodic memory)
    lead_a = models.Lead(
        lead_id=f"lead_a_{phone}",
        phone=phone,
        name="Lead A Old",
        historical_import=False,
        conversation_state="IDLE",
        memory_v2={"episodic": {"background": "finance", "career_goal": "data_science"}},
        created_at=now - timedelta(days=2),
    )
    db_session.add(lead_a)
    db_session.commit()

    conv1 = models.Conversation(
        lead_id=lead_a.id,
        direction="incoming",
        message="What is the curriculum?",
        timestamp=now - timedelta(days=2),
    )
    db_session.add(conv1)
    db_session.commit()

    # Lead B (newer active lead without memory)
    lead_b = models.Lead(
        lead_id=f"lead_b_{phone}",
        phone=phone,
        name="Lead B Active",
        historical_import=False,
        conversation_state="ACTIVE_CONVERSATION",
        last_customer_message_at=now - timedelta(minutes=5),
        created_at=now - timedelta(hours=1),
    )
    db_session.add(lead_b)
    db_session.commit()

    # Resolve -> Lead B is canonical
    canonical = CanonicalLeadResolver.resolve(db_session, phone, request_id="test_merge")
    assert canonical.id == lead_b.id

    # Verify conversation is migrated to Lead B
    db_session.refresh(conv1)
    assert conv1.lead_id == lead_b.id

    # Verify memory was merged into Lead B
    assert canonical.memory_v2 is not None
    assert canonical.memory_v2.get("episodic", {}).get("background") == "finance"


def test_t4_duplicate_lead_pending_followups_cancelled(db_session: Session, clean_test_leads):
    """
    Verify pending follow-ups scheduled for duplicate leads are automatically cancelled
    so duplicate messages are never dispatched.
    """
    phone = "919876500004"
    now = datetime.now(timezone.utc)

    lead_dup = models.Lead(
        lead_id=f"lead_dup_{phone}",
        phone=phone,
        name="Duplicate Lead",
        historical_import=False,
        conversation_state="IDLE",
        created_at=now - timedelta(days=3),
    )
    db_session.add(lead_dup)
    db_session.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=lead_dup.id,
        followup_type="INITIAL_30M",
        scheduled_at=now + timedelta(minutes=10),
        status="PENDING",
        idempotency_key=f"followup:{lead_dup.id}:initial_30m",
    )
    db_session.add(schedule)
    db_session.commit()

    lead_active = models.Lead(
        lead_id=f"lead_act_{phone}",
        phone=phone,
        name="Active Canonical Lead",
        historical_import=False,
        conversation_state="ACTIVE_CONVERSATION",
        last_customer_message_at=now - timedelta(minutes=2),
        created_at=now - timedelta(hours=2),
    )
    db_session.add(lead_active)
    db_session.commit()

    # Resolve
    canonical = CanonicalLeadResolver.resolve(db_session, phone, request_id="test_cancel_dup_followup")
    assert canonical.id == lead_active.id

    # Verify duplicate's followup was cancelled
    db_session.refresh(schedule)
    assert schedule.status == "CANCELLED"
    assert f"DUPLICATE_LEAD_OF_{lead_active.id}" in schedule.cancel_reason
