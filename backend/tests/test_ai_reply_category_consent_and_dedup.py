"""
test_ai_reply_category_consent_and_dedup.py
===========================================
Regression test suite for:
1. AI_REPLY / USER_REPLY category preservation across OutboundQueue lifecycle
2. Transactional live reply vs marketing consent enforcement in OutboundPolicy & ConsentService
3. Canonical phone normalization & duplicate lead resolution (+91-9025279547 vs 919025279547)
4. Ambiguous duplicate fail-safe & no automatic consent transfer
5. Group / operational message isolation & outbound idempotency
6. Canonical FAQ deterministic QA path (no spurious QA_LLM_FAILURE)
"""

from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import crud, models, schemas  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import Base  # noqa: E402
from app.services.agent_state import AnswerSource, create_initial_state  # noqa: E402
from app.services.canonical_lead_resolver import CanonicalLeadResolver  # noqa: E402
from app.services.consent_service import ConsentService  # noqa: E402
from app.services.langgraph_orchestrator import (  # noqa: E402
    formatter_agent,
    quality_assurance_agent,
    response_generation_agent,
    route_qa_decision,
)
from app.services.outbound_policy import (  # noqa: E402
    MessageCategory,
    OutboundPolicyManager,
    _RECIPIENT_RATE_LIMITS,
    _SENT_DEDUP_CACHE,
)
from app.services.outbound_queue import OutboundQueue, QueuePriority  # noqa: E402
from app.services.whatsapp_pacing_scheduler import WhatsAppPacingScheduler  # noqa: E402
from app.utils.comm_utils import format_e164_phone, normalize_phone  # noqa: E402


@pytest.fixture()
def isolated_db(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import app.database as db_mod
    import app.services.followup_scheduler as fs_mod
    import app.services.outbound_queue as oq_mod
    import app.services.whatsapp_client as wc_mod
    import app.services.whatsapp_pacing_scheduler as wps_mod

    for mod in (db_mod, fs_mod, oq_mod, wc_mod, wps_mod):
        if hasattr(mod, "SessionLocal"):
            monkeypatch.setattr(mod, "SessionLocal", TestingSessionLocal)

    _SENT_DEDUP_CACHE.clear()
    _RECIPIENT_RATE_LIMITS.clear()

    db = TestingSessionLocal()
    try:
        yield db, TestingSessionLocal
    finally:
        db.close()
        engine.dispose()


async def _drain_background_tasks() -> None:
    """Allow short fire-and-forget tasks to settle, then cancel and await any stragglers."""
    await asyncio.sleep(0)
    current = asyncio.current_task()
    pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    if not pending:
        return
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def _create_raw_lead(
    db,
    *,
    phone: str,
    lead_id: str | None = None,
    name: str = "Test Candidate",
    email: str | None = None,
    opted_out: bool = False,
    marketing_opted_out: bool = False,
    historical_import: bool = False,
    last_customer_message_at: datetime | None = None,
    created_at: datetime | None = None,
) -> models.Lead:
    lead = models.Lead(
        lead_id=lead_id or f"tcrm_{uuid.uuid4().hex[:12]}",
        name=name,
        phone=phone,
        email=email,
        status="Fresh Lead",
        source="telecrm",
        opted_out=opted_out,
        marketing_opted_out=marketing_opted_out,
        historical_import=historical_import,
        last_customer_message_at=last_customer_message_at,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


# ── 1 & 2. AI_REPLY / USER_REPLY preservation & no silent CAMPAIGN inference ─

@pytest.mark.asyncio
async def test_01_and_02_ai_reply_preserved_across_queue_lifecycle_not_converted_to_campaign(
    isolated_db, monkeypatch, caplog
):
    db, TestingSessionLocal = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

    lead = _create_raw_lead(
        db,
        phone="919025279547",
        last_customer_message_at=datetime.now(timezone.utc),
    )
    # Intentionally NO marketing consent record — live inbound AI reply must NOT be reclassified as CAMPAIGN

    oq = OutboundQueue()
    payload = {
        "phone": lead.phone,
        "message": "Our Data Engineering & GenAI program runs for 6 months with live mentorship.",
        "lead_id": lead.id,
        "correlation_id": "wamid.inbound.001",
        "inbound_wamid": "wamid.inbound.001",
        "message_type": "text",  # even if caller passes transport type "text"
    }

    with caplog.at_level(logging.INFO):
        pushed = oq.push("whatsapp", payload, "req_ai_001", priority=QueuePriority.USER_REPLY)

    assert pushed is True
    assert len(oq._customer_queue) == 1
    prio, _, task_type, queued_payload, req_id, task_key = oq._customer_queue[0]
    assert prio == QueuePriority.USER_REPLY
    assert queued_payload["message_type"] == "text"  # Meta transport contract intact
    assert queued_payload["message_category"] == "AI_REPLY"
    assert task_key == f"whatsapp:{lead.id}:ai_reply:wamid.inbound.001"

    # DB CommunicationEvent retains semantic AI_REPLY
    ev = db.query(models.CommunicationEvent).filter_by(id=queued_payload["event_id"]).first()
    assert ev is not None
    assert ev.message_type == "AI_REPLY"

    # Worker execution restores AI_REPLY (NOT CAMPAIGN) and dispatches via send_text
    mock_send_text = AsyncMock(return_value={"success": True, "wamid": "wamid.out.001", "status": "accepted"})
    mock_client = MagicMock()
    mock_client.send_text = mock_send_text
    mock_client.is_session_window_open.return_value = True

    _SENT_DEDUP_CACHE.clear()
    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client), \
         patch("app.services.outbound_queue.SessionLocal", TestingSessionLocal):
        with caplog.at_level(logging.INFO):
            await oq.run_task_with_retry(task_type, queued_payload, req_id, task_key, prio)

    mock_send_text.assert_awaited_once()
    assert mock_send_text.await_args.kwargs["allow_live_ai_reply"] is True

    db.expire_all()
    ev_after = db.query(models.CommunicationEvent).filter_by(id=ev.id).first()
    assert ev_after.delivery_status == "SENT"
    assert ev_after.wamid == "wamid.out.001"

    log_text = "\n".join(rec.message for rec in caplog.records)
    assert "OUTBOUND_CATEGORY_BEFORE_PERSIST" in log_text
    assert "OUTBOUND_CATEGORY_AFTER_RETRIEVAL" in log_text
    assert "message_category=AI_REPLY" in log_text


def test_02_plain_text_without_campaign_signals_never_inferred_as_campaign():
    oq = OutboundQueue()
    cat_plain = oq.resolve_outbound_category({"phone": "919025279547", "message": "Hello", "message_type": "text"})
    assert cat_plain != MessageCategory.CAMPAIGN
    assert cat_plain == MessageCategory.MANUAL

    cat_user_reply = oq.resolve_outbound_category(
        {"phone": "919025279547", "message": "Reply", "message_type": "USER_REPLY", "inbound_wamid": "wamid.u1"}
    )
    assert cat_user_reply == MessageCategory.USER_REPLY

    cat_campaign = oq.resolve_outbound_category(
        {"phone": "919025279547", "is_campaign": True, "template_name": "aa_drip_day1", "message_type": "template"}
    )
    assert cat_campaign == MessageCategory.CAMPAIGN


@pytest.mark.asyncio
async def test_01_queue_recovery_and_pacing_scheduler_preserve_ai_reply(isolated_db, monkeypatch):
    db, TestingSessionLocal = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)

    lead = _create_raw_lead(
        db,
        phone="919025279547",
        last_customer_message_at=datetime.now(timezone.utc),
    )
    ev = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="AI_REPLY",
            recipient=lead.phone,
            message="Recovered AI reply",
            delivery_status="QUEUED",
            message_version="wamid.rec.1",
            priority=QueuePriority.USER_REPLY,
        ),
    )

    oq = OutboundQueue()
    await oq._recover_queued_tasks()
    assert len(oq._customer_queue) == 1
    prio, _, _, rec_payload, req_id, task_key = oq._customer_queue[0]
    assert prio == QueuePriority.USER_REPLY
    assert rec_payload["message_category"] == "AI_REPLY"
    assert rec_payload["message_type"] == "text"
    assert oq.resolve_outbound_category(rec_payload, priority=prio) == MessageCategory.AI_REPLY

    # Also verify WhatsAppPacingScheduler restores AI_REPLY rather than CAMPAIGN
    pacer = WhatsAppPacingScheduler()
    with patch.object(oq, "_send_whatsapp", AsyncMock()) as mock_send, \
         patch.object(oq, "complete_whatsapp_task"), \
         patch.object(oq, "_record_success_in_db", AsyncMock()):
        ok, outcome = await pacer._dispatch_whatsapp_task(oq, rec_payload, req_id, task_key)
    assert ok is True
    assert outcome == "SUCCESS"
    mock_send.assert_awaited_once()


# ── 3, 4, 5. Marketing consent remains strict & fail-closed ──────────────────

def test_03_04_05_marketing_requires_valid_unrevoked_whatsapp_consent(isolated_db):
    db, _ = isolated_db
    lead = _create_raw_lead(db, phone="919025279547", email="c@example.com")

    # 5. Missing consent evidence -> fail-closed
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead.phone,
        message="Promo campaign",
        category=MessageCategory.CAMPAIGN,
        originating_module="campaign_scheduler",
        request_id="req_mkt_missing",
        lead_id=lead.id,
    )
    assert valid is False
    assert "CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW" in reason

    # Grant ONLY email consent — WhatsApp campaign must STILL fail closed
    ConsentService.record_consent(
        db,
        lead_id=lead.id,
        channel="email",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=datetime.now(timezone.utc),
        evidence_reference="web_consent_portal:aa_comm_consent_v1:sub_email_only",
        recorded_by="lead_self_service",
    )
    valid_wa_only, reason_wa = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead.phone,
        message="Promo campaign",
        category=MessageCategory.CAMPAIGN,
        originating_module="campaign_scheduler",
        request_id="req_mkt_email_only",
        lead_id=lead.id,
    )
    assert valid_wa_only is False

    # Grant WhatsApp consent -> campaign allowed
    ConsentService.record_consent(
        db,
        lead_id=lead.id,
        channel="whatsapp",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=datetime.now(timezone.utc),
        evidence_reference="web_consent_portal:aa_comm_consent_v1:sub_wa_1",
        recorded_by="lead_self_service",
    )
    valid_granted, _ = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead.phone,
        message="Promo campaign",
        category=MessageCategory.CAMPAIGN,
        originating_module="campaign_scheduler",
        request_id="req_mkt_granted",
        lead_id=lead.id,
    )
    assert valid_granted is True

    # 4. Revoke WhatsApp consent -> campaign immediately blocked
    ConsentService.revoke_consent(db, lead.id, channel="whatsapp", reason="user_revoked")
    _SENT_DEDUP_CACHE.clear()
    valid_revoked, reason_revoked = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead.phone,
        message="Promo campaign 2",
        category=MessageCategory.CAMPAIGN,
        originating_module="campaign_scheduler",
        request_id="req_mkt_revoked",
        lead_id=lead.id,
    )
    assert valid_revoked is False
    assert "CONSENT_REVOKED_OR_DENIED" in reason_revoked


# ── 6. Live conversational reply policy & guardrails ─────────────────────────

def test_06_live_reply_policy_not_blindly_whitelisted(isolated_db):
    db, _ = isolated_db
    lead_active = _create_raw_lead(
        db,
        phone="919025279547",
        last_customer_message_at=datetime.now(timezone.utc),
    )
    lead_opted_out = _create_raw_lead(
        db,
        phone="919025279548",
        opted_out=True,
        last_customer_message_at=datetime.now(timezone.utc),
    )

    # Valid inbound reply -> allowed even without marketing consent
    ok, _ = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead_active.phone,
        message="Here are the fee details.",
        category=MessageCategory.AI_REPLY,
        originating_module="outbound_queue",
        request_id="req_live_ok",
        lead_id=lead_active.id,
        inbound_wamid="wamid.in.10",
        has_inbound_context=True,
    )
    assert ok is True

    # Cannot originate from campaign_scheduler
    ok_camp, reason_camp = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead_active.phone,
        message="Disguised promo",
        category=MessageCategory.AI_REPLY,
        originating_module="campaign_scheduler",
        request_id="req_live_bad_mod",
        lead_id=lead_active.id,
        has_inbound_context=True,
    )
    assert ok_camp is False
    assert "proactive/campaign module" in reason_camp

    # Rejected if not backed by an inbound conversation (has_inbound_context=False)
    ok_no_inb, reason_no_inb = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead_active.phone,
        message="Unsolicited message tagged AI_REPLY",
        category=MessageCategory.AI_REPLY,
        originating_module="outbound_queue",
        request_id="req_live_no_inb",
        lead_id=lead_active.id,
        has_inbound_context=False,
    )
    assert ok_no_inb is False
    assert "LIVE_REPLY_REQUIRES_INBOUND_CONVERSATION" in reason_no_inb

    # Rejected if lead globally opted out
    ok_opt, reason_opt = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead_opted_out.phone,
        message="Reply after STOP",
        category=MessageCategory.AI_REPLY,
        originating_module="outbound_queue",
        request_id="req_live_optout",
        lead_id=lead_opted_out.id,
        inbound_wamid="wamid.in.11",
        has_inbound_context=True,
    )
    assert ok_opt is False
    assert "RECIPIENT_OPTED_OUT" in reason_opt


# ── 7, 8, 9. Phone normalization, deduplication, no consent transfer, ambiguity ─

def test_07_phone_normalization_and_exact_matching_across_formats(isolated_db):
    db, _ = isolated_db
    assert normalize_phone("+91-9025279547") == "919025279547"
    assert normalize_phone("919025279547") == "919025279547"
    assert normalize_phone("9025279547") == "919025279547"
    assert normalize_phone("09025279547") == "919025279547"
    assert normalize_phone("00919025279547") == "919025279547"
    assert format_e164_phone("9025279547") == "+919025279547"

    # Existing lead stored with "+91-9025279547" (exact production incident format)
    lead19 = _create_raw_lead(db, phone="+91-9025279547", lead_id="telecrm_19", name="Existing Lead")
    # Unrelated superstring/partial phone must NEVER match via substring matching
    _other = _create_raw_lead(db, phone="190252795470", lead_id="telecrm_other", name="Other Lead")

    for fmt in ("919025279547", "+91-9025279547", "9025279547", "+91 90252 79547", "09025279547"):
        resolved = crud.get_lead_by_phone(db, fmt, request_id="test_fmt")
        assert resolved is not None
        assert resolved.id == lead19.id


def test_07_and_08_duplicate_leads_prefer_consented_canonical_without_transferring_consent(
    isolated_db, monkeypatch
):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "AUTO_MERGE_DUPLICATE_LEADS", False)

    now = datetime.now(timezone.utc)
    # Lead 19: "+91-9025279547" with legitimate web_consent_portal consent
    lead19 = _create_raw_lead(
        db,
        phone="+91-9025279547",
        lead_id="telecrm_19_consented",
        name="Candidate 19",
        email="c19@example.com",
        created_at=now - timedelta(days=2),
    )
    ConsentService.record_consent(
        db,
        lead_id=lead19.id,
        channel="email",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=now - timedelta(days=1),
        evidence_reference="web_consent_portal:aa_comm_consent_v1:sub_a3e8f9c72dd536e489783ffc",
        recorded_by="lead_self_service",
    )
    ConsentService.record_consent(
        db,
        lead_id=lead19.id,
        channel="whatsapp",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=now - timedelta(days=1),
        evidence_reference="web_consent_portal:aa_comm_consent_v1:sub_a3e8f9c72dd536e489783ffc",
        recorded_by="lead_self_service",
    )

    # Lead 28: auto-created inbound duplicate "919025279547" with newer inbound activity and NO consent
    lead28 = _create_raw_lead(
        db,
        phone="919025279547",
        lead_id="inbound_919025279547_1700000000",
        name="WhatsApp Lead",
        last_customer_message_at=now,
        created_at=now,
    )
    lead28.welcome_whatsapp_sent = True
    lead28.conversation_state = "ACTIVE_CONVERSATION"
    db.commit()

    # Resolution deterministically selects Lead 19 without deleting Lead 28 or transferring consent
    resolved = CanonicalLeadResolver.resolve(db, "919025279547", request_id="test_19_vs_28")
    assert resolved is not None
    assert resolved.id == lead19.id

    # Lead 28 still exists and did NOT receive transferred LeadConsentRecord rows
    assert db.query(models.Lead).filter_by(id=lead28.id).first() is not None
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead28.id).count() == 0

    # Evaluating marketing consent directly on lead_id=28 remains fail-closed
    ev28 = ConsentService.evaluate_for_recipient(db, channel="whatsapp", lead_id=lead28.id)
    assert ev28.granted is False
    assert ev28.exclusion_reason == "CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW"


def test_09_ambiguous_duplicate_leads_fail_safely_and_surface_for_review(isolated_db, caplog):
    db, _ = isolated_db
    # Two distinct identities/emails sharing the same normalized phone, one opted out
    lead_a = _create_raw_lead(
        db,
        phone="+91-9025279547",
        lead_id="65966e44f8b6a894c6840001",
        name="Person A",
        email="a@example.com",
        opted_out=False,
    )
    ConsentService.record_consent(
        db,
        lead_id=lead_a.id,
        channel="whatsapp",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=datetime.now(timezone.utc),
        evidence_reference="web_consent_portal:aa_comm_consent_v1:sub_amb_a",
    )
    lead_b = _create_raw_lead(
        db,
        phone="919025279547",
        lead_id="65966e44f8b6a894c6840002",
        name="Person B",
        email="b@example.com",
        opted_out=True,
    )

    with caplog.at_level(logging.WARNING):
        CanonicalLeadResolver.resolve(db, "919025279547", request_id="test_ambig")

    # Must NOT auto-merge or delete ambiguous records
    db.expire_all()
    assert db.query(models.Lead).filter_by(id=lead_a.id).first().is_duplicate is False
    assert db.query(models.Lead).filter_by(id=lead_b.id).first().is_duplicate is False

    # Surfaced in logs and AuditLog for review
    assert any("AMBIGUOUS_DUPLICATE_LEADS_REVIEW_REQUIRED" in r.message for r in caplog.records)
    audit = (
        db.query(models.AuditLog)
        .filter_by(event_type="AMBIGUOUS_DUPLICATE_LEADS_REVIEW_REQUIRED")
        .first()
    )
    assert audit is not None

    # Marketing consent lookup by phone fails closed!
    eval_res = ConsentService.evaluate_for_recipient(db, channel="whatsapp", phone="919025279547")
    assert eval_res.granted is False


# ── 10 & 11. Operational restrictions & outbound idempotency preserved ─────────

def test_10_and_11_operational_restrictions_and_idempotency_preserved(isolated_db):
    db, _ = isolated_db
    lead = _create_raw_lead(
        db,
        phone="919025279547",
        last_customer_message_at=datetime.now(timezone.utc),
    )

    # Internal operational categories blocked from personal customer phone
    for cat in (
        MessageCategory.CRM_NOTIFICATION,
        MessageCategory.HUMAN_HANDOFF_ALERT,
        MessageCategory.PIPELINE_FAILURE_ALERT,
    ):
        ok, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db,
            to=lead.phone,
            message="Internal alert",
            category=cat,
            originating_module="handoff_lifecycle",
            request_id=f"req_int_{cat.value}",
            lead_id=lead.id,
        )
        assert ok is False
        assert "internal operational category" in reason

    # AI_REPLY blocked from CRM group
    ok_grp, reason_grp = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=settings.CRM_TESTING_GROUP_JID,
        message="Customer AI reply",
        category=MessageCategory.AI_REPLY,
        originating_module="ai_gateway",
        request_id="req_grp_block",
        lead_id=lead.id,
    )
    assert ok_grp is False
    assert "non-operational category" in reason_grp

    # Outbound queue idempotency: identical inbound_wamid cannot be queued twice
    oq = OutboundQueue()
    p = {
        "phone": lead.phone,
        "message": "Deterministic reply",
        "lead_id": lead.id,
        "correlation_id": "wamid.idem.1",
        "inbound_wamid": "wamid.idem.1",
        "message_type": "AI_REPLY",
    }
    assert oq.push("whatsapp", dict(p), "req_idem_1", priority=QueuePriority.USER_REPLY) is True
    assert oq.push("whatsapp", dict(p), "req_idem_2", priority=QueuePriority.USER_REPLY) is False


# ── Task 5: Canonical FAQ deterministic QA path ──────────────────────────────

@pytest.mark.asyncio
async def test_task5_canonical_faq_does_not_emit_qa_llm_failure(caplog):
    state = create_initial_state("req_canon_qa_1", "919025279547", "What is the program fee?")
    state["hit_type"] = "CANONICAL_FAQ"
    state["canonical_faq_id"] = "AA_Q3_PROGRAM_FEE"
    state["canonical_answer"] = "The program fee is INR 49,999 with flexible EMI options."
    state["evidence_sufficient"] = True
    state["answer_source"] = AnswerSource.CANONICAL_FAQ.value
    config = {"configurable": {"db": None, "lead": None}}

    with caplog.at_level(logging.WARNING):
        gen_state = await response_generation_agent(state, config)
        assert gen_state["response"]
        assert gen_state["generation_skipped"] is True

        qa_state = await quality_assurance_agent(gen_state, config)
        assert qa_state["quality_passed"] is True
        assert qa_state["grounding_passed"] is True
        assert route_qa_decision(qa_state) == "end"

        fmt_state = await formatter_agent(qa_state, config)
        assert fmt_state["customer_response_valid"] is True
        assert fmt_state["answer_status"] == "ANSWERED"

    qa_llm_warnings = [r.message for r in caplog.records if "QA_LLM_FAILURE" in r.message]
    assert qa_llm_warnings == []


@pytest.mark.asyncio
async def test_message_handler_e2e_no_duplicate_lead_and_preserves_ai_reply(isolated_db, monkeypatch):
    """
    End-to-end production reproduction:
    Existing lead with phone '+91-9025279547' receives inbound WhatsApp from '919025279547'.
    Must NOT create a duplicate lead, and must preserve AI_REPLY through queue push -> worker -> Meta send_text.
    """
    db, TestingSessionLocal = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

    existing_lead = _create_raw_lead(
        db,
        phone="+91-9025279547",
        lead_id="telecrm_19_prod",
        name="Candidate 19",
    )
    existing_lead.welcome_whatsapp_sent = True
    existing_lead.conversation_state = "ACTIVE_CONVERSATION"
    db.commit()

    from app.services.message_handler import MessageHandler

    oq = OutboundQueue()
    mock_ai_resp = MagicMock()
    mock_ai_resp.response = "Our Data Engineering program covers Python, SQL, Spark, and GenAI."
    mock_ai_resp.sentiment = "neutral"

    mock_qm = MagicMock()
    mock_qm.is_latest_request.return_value = True

    mock_client = MagicMock()
    mock_client.send_typing_indicator = AsyncMock(return_value=True)
    mock_client.send_text = AsyncMock(return_value={"success": True, "wamid": "wamid.out.mh1", "status": "accepted"})
    mock_client.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.tmpl.mh1", "status": "accepted"})
    mock_client.send_message = AsyncMock(return_value={"success": True, "wamid": "wamid.msg.mh1", "status": "accepted"})
    mock_client.typing_start = AsyncMock(return_value=True)
    mock_client.typing_stop = AsyncMock(return_value=True)
    mock_client.is_session_window_open.return_value = True

    mock_followup_scheduler = MagicMock()
    mock_followup_scheduler.wake = MagicMock()
    mock_eval_followups = AsyncMock(return_value=0)
    mock_ws_broadcast = AsyncMock(return_value=None)
    mock_telecrm_lookup = AsyncMock(return_value=None)

    try:
        with patch("app.database.SessionLocal", TestingSessionLocal), \
             patch("app.services.followup_scheduler.SessionLocal", TestingSessionLocal), \
             patch("app.services.outbound_queue.SessionLocal", TestingSessionLocal), \
             patch("app.services.outbound_queue.get_outbound_queue", return_value=oq), \
             patch("app.services.ai_gateway.AIGateway.process_message", AsyncMock(return_value=mock_ai_resp)), \
             patch("app.api.webhooks.get_user_queue_manager", return_value=mock_qm), \
             patch("app.services.whatsapp_client.WhatsAppClient", return_value=mock_client), \
             patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client), \
             patch("app.services.followup_scheduler.get_followup_scheduler", return_value=mock_followup_scheduler), \
             patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", mock_eval_followups), \
             patch("app.websocket_manager.manager.broadcast", mock_ws_broadcast), \
             patch("app.services.telecrm_service.TeleCRMService.get_lead_by_phone", mock_telecrm_lookup), \
             patch.object(MessageHandler, "_notify_conversation_started", AsyncMock(return_value=False)):
            await MessageHandler.process_incoming_message(
                from_number="919025279547",
                phone="919025279547",
                message="What is covered in the Data Engineering program?",
                is_group=False,
                message_id="wamid.in.mh1",
                request_id="req_mh_e2e_1",
            )
            # Let fire-and-forget tasks settle inside the patched context
            await asyncio.sleep(0)

        # Verify background tasks were isolated (no real scheduler, WS, or typing network calls)
        mock_followup_scheduler.wake.assert_called_once()
        mock_eval_followups.assert_awaited_once_with(existing_lead.id)
        mock_ws_broadcast.assert_awaited_once()
        mock_client.send_typing_indicator.assert_awaited()

        # 1. Must NOT create a duplicate lead
        assert db.query(models.Lead).count() == 1
        assert len(oq._customer_queue) == 1

        # 2. Enqueued payload preserves AI_REPLY metadata & P0 priority
        prio, _, task_type, queued_payload, req_id, task_key = oq._customer_queue[0]
        assert queued_payload["lead_id"] == existing_lead.id
        assert queued_payload["message_category"] == "AI_REPLY"
        assert queued_payload["message_type"] == "text"
        assert prio == QueuePriority.USER_REPLY

        # 3. Queue worker dispatches as live AI reply without marketing suppression
        _SENT_DEDUP_CACHE.clear()
        with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client), \
             patch("app.services.outbound_queue.SessionLocal", TestingSessionLocal):
            await oq.run_task_with_retry(task_type, queued_payload, req_id, task_key, prio)

        mock_client.send_text.assert_awaited_once()
        assert mock_client.send_text.await_args.kwargs["allow_live_ai_reply"] is True
    finally:
        await _drain_background_tasks()

