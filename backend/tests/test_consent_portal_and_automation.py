"""
test_consent_portal_and_automation.py — Isolated End-to-End Verification Suite

Tests all Section H requirements against an isolated SQLite database and mocked providers:
  1. Existing leads without consent (dry-run report, no fabricated consent, zero sends)
  2. Separate email and WhatsApp consent (independent opt-in & channel enforcement)
  3. Consent granted and revoked (self-service portal, revoke token, admin revoke)
  4. Expired consent links (410 Gone, no DB write)
  5. Forged/CSRF/unauthorized requests & duplicate consent submissions (403/401/409)
  6. Historical lead exclusion (dry-run report + queue blocking)
  7. Internal CRM group notifications (TeleCRM polling & webhook without custom fields)
  8. Meta template preflight & live WABA approval verification failures
  9. SMTP failures and retries
 10. Duplicate queue prevention across polling & webhook retries
 11. Webhook delivery status updates (acceptance vs delivered vs failed)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosmtplib
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import crud, models, schemas  # noqa: E402
from app.api import consent as consent_api  # noqa: E402
from app.api import webhooks as webhooks_api  # noqa: E402
from app.api import whatsapp_cloud as whatsapp_cloud_api  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.services.consent_service import ConsentService, evaluate_lead_consent  # noqa: E402
from app.services.email_service import EmailService, PermanentSMTPError  # noqa: E402
from app.services.lead_notification_scheduler import LeadNotificationScheduler  # noqa: E402
from app.services.lead_sync_scheduler import LeadSyncScheduler  # noqa: E402
from app.services.meta_template_registry import MetaTemplateRegistry  # noqa: E402
from app.services.telecrm_service import NormalisedLead  # noqa: E402
from app.services.whatsapp_client import (  # noqa: E402
    MetaTemplateNotFoundError,
    MetaTemplateParamCountMismatchError,
    WhatsAppClient,
)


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
    import app.api.consent as consent_mod
    import app.api.webhooks as wh_mod
    import app.api.whatsapp_cloud as wac_mod
    import app.services.email_service as es_mod
    import app.services.lead_notification_scheduler as lns_mod
    import app.services.lead_sync_scheduler as lss_mod
    import app.services.outbound_queue as oq_mod
    import app.services.whatsapp_client as wc_mod

    for mod in (db_mod, consent_mod, wh_mod, wac_mod, es_mod, lns_mod, lss_mod, oq_mod, wc_mod):
        if hasattr(mod, "SessionLocal"):
            monkeypatch.setattr(mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(wh_mod, "_get_fresh_db", TestingSessionLocal)
    monkeypatch.setattr(settings, "ADMIN_SECRET", "unit-test-admin-secret")
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-signing-secret")
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

    def _override_get_db():
        s = TestingSessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db
    session = TestingSessionLocal()
    try:
        yield session, TestingSessionLocal
    finally:
        session.close()
        app.dependency_overrides.clear()
        engine.dispose()


def _mk_lead(
    db,
    *,
    name: str = "Test Candidate",
    phone: str = "919876543210",
    email: str = "candidate@example.com",
    historical_import: bool = False,
    opted_out: bool = False,
) -> models.Lead:
    ext_id = f"tcrm_{uuid.uuid4().hex[:10]}"
    if historical_import:
        return crud.create_historical_lead(
            db,
            schemas.LeadCreate(
                lead_id=ext_id,
                name=name,
                phone=phone,
                email=email,
                status="new",
                source="telecrm_historical",
                data={"fields": {"name": name}},
            ),
        )
    return crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=ext_id,
            name=name,
            phone=phone,
            email=email,
            status="new",
            source="telecrm",
            data={"fields": {"name": name}},
        ),
    )


# ── 1 & 6. Existing Leads Without Consent + Historical Lead Exclusion ────────

def test_01_existing_leads_without_consent_and_historical_dry_run_report(isolated_db):
    db, _ = isolated_db
    l_no_consent = _mk_lead(db, phone="919800000001", email="noconsent@example.com")
    l_hist = _mk_lead(db, phone="919800000002", email="hist@example.com", historical_import=True)
    l_opted_out = _mk_lead(db, phone="919800000003", email="optout@example.com")
    l_opted_out.opted_out = True
    l_eligible = _mk_lead(db, phone="919800000004", email="ok@example.com")
    ConsentService.record_consent(
        db,
        lead_id=l_eligible.id,
        channel="email",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=datetime.now(timezone.utc),
        evidence_reference="ev_1",
    )
    db.commit()

    report = ConsentService.evaluate_existing_leads_dry_run(db)

    assert report["total_leads"] == 4
    assert report["historical_total"] == 1
    assert report["historical_excluded_without_consent"] == 1
    assert report["email"]["eligible"] == 1
    assert report["email"]["eligible_lead_ids"] == [l_eligible.id]
    assert report["whatsapp"]["eligible"] == 0
    assert report["whatsapp"]["eligible_lead_ids"] == []
    # Never fabricates LeadConsentRecord for leads without consent
    assert db.query(models.LeadConsentRecord).count() == 1
    assert evaluate_lead_consent(db, l_no_consent, "email").allowed is False
    assert evaluate_lead_consent(db, l_no_consent, "whatsapp").allowed is False
    assert evaluate_lead_consent(db, l_hist, "whatsapp").allowed is False


# ── 2. Separate Email & WhatsApp Consent via Standalone Portal ───────────────

@pytest.mark.asyncio
async def test_02_standalone_portal_renders_unchecked_and_records_independent_channels(isolated_db):
    db, _ = isolated_db
    lead = _mk_lead(db, phone="919811112222", email="portal@example.com")
    link = ConsentService.create_consent_capture_link(db, lead.id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        page = await client.get(link["path"])
        assert page.status_code == 200
        assert "Analytics Avenue" in page.text
        # Neither checkbox may be preselected
        assert 'type="checkbox" name="email_consent"' in page.text
        assert 'type="checkbox" name="whatsapp_consent"' in page.text
        assert "checked" not in page.text.lower().replace("unchecked", "")

        # Grant ONLY email consent, keep WhatsApp unchecked
        resp = await client.post(
            link["path"],
            data={"csrf_token": link["csrf_token"], "email_consent": "true"},
        )
        assert resp.status_code == 200
        assert "Email updates consented: <strong>Yes</strong>" in resp.text
        assert "WhatsApp updates consented: <strong>No</strong>" in resp.text

    db.expire_all()
    em = evaluate_lead_consent(db, lead, "email")
    wa = evaluate_lead_consent(db, lead, "whatsapp")
    assert em.allowed is True
    assert em.consent_source == "web_consent_portal"
    assert wa.allowed is False
    assert wa.status == "DENIED"


# ── 3. Consent Granted and Revoked (Self-Service & Admin) ────────────────────

@pytest.mark.asyncio
async def test_03_consent_granted_and_revoked_stops_pending_queues(isolated_db):
    db, _ = isolated_db
    lead = _mk_lead(db, phone="919822223333", email="rev@example.com")
    link = ConsentService.create_consent_capture_link(db, lead.id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.post(
            link["path"],
            json={
                "email_consent": True,
                "whatsapp_consent": True,
                "csrf_token": link["csrf_token"],
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["email_consent"] is True
        assert body["whatsapp_consent"] is True
        # Safety: OUTBOUND_AUTOMATION_ENABLED is False so zero queue dispatch occurs
        assert body["queue_summary"]["outbound_enabled"] is False
        assert body["queue_summary"]["email_queued"] is False
        assert body["queue_summary"]["whatsapp_queued"] is False
        revoke_path = body["revoke_path"]

        assert evaluate_lead_consent(db, lead, "email").allowed is True
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True

        # Seed a pending EmailPacingQueue entry and revoke ONLY WhatsApp first
        db.add(
            models.EmailPacingQueue(
                lead_id=lead.id,
                correlation_id="corr_em_1",
                status="QUEUED",
                scheduled_send_at=datetime.now(timezone.utc),
            )
        )
        db.add(models.LeadCommunicationQueue(lead_id=lead.id, correlation_id="corr_wa_1", status="PENDING"))
        db.commit()

        rev_wa = await client.post(revoke_path, json={"channel": "whatsapp"})
        assert rev_wa.status_code == 200
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
        assert evaluate_lead_consent(db, lead, "email").allowed is True

        comm_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
        assert comm_q.status == "SUPPRESSED"

        # Now admin revokes email as well (unauthorized without header -> 401; valid -> 200)
        unauth = await client.post(f"/consent/leads/{lead.id}/revoke", params={"channel": "email"})
        assert unauth.status_code == 401

        auth = await client.post(
            f"/consent/leads/{lead.id}/revoke",
            params={"channel": "email"},
            headers={"X-Admin-Secret": "unit-test-admin-secret"},
        )
        assert auth.status_code == 200
        assert evaluate_lead_consent(db, lead, "email").allowed is False
        em_q = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
        assert em_q.status == "CANCELLED"


# ── 4 & 5. Expired Links, Forged Tokens, CSRF & Duplicate Submissions ────────

@pytest.mark.asyncio
async def test_04_expired_forged_csrf_and_duplicate_submissions_rejected(isolated_db):
    db, _ = isolated_db
    lead = _mk_lead(db, phone="919833334444", email="sec@example.com")
    link = ConsentService.create_consent_capture_link(db, lead.id, ttl_hours=1)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Forged token rejected (403)
        forged = await client.post(
            "/api/consent/999.9999999999.badnonce.badsignature",
            json={"email_consent": True, "whatsapp_consent": True},
        )
        assert forged.status_code == 403

        # Wrong CSRF rejected (403)
        bad_csrf = await client.post(
            link["path"],
            data={"csrf_token": "wrong-csrf", "email_consent": "true"},
        )
        assert bad_csrf.status_code == 403
        assert db.query(models.LeadConsentRecord).count() == 0

        # Valid first submission succeeds
        ok = await client.post(
            link["path"],
            data={"csrf_token": link["csrf_token"], "whatsapp_consent": "true"},
        )
        assert ok.status_code == 200

        # Duplicate replay rejected (409)
        dup = await client.post(
            link["path"],
            json={"email_consent": True, "whatsapp_consent": True},
        )
        assert dup.status_code == 409
        assert dup.json()["status"] == "consumed"

        # Expired link rejected (410)
        exp_link = ConsentService.create_consent_capture_link(db, lead.id, ttl_hours=1)
        tok_row = db.query(models.ConsentCaptureToken).filter_by(id=exp_link["token_id"]).first()
        tok_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.commit()

        exp_get = await client.get(exp_link["path"])
        assert exp_get.status_code == 410
        exp_post = await client.post(
            exp_link["path"],
            json={"email_consent": True, "whatsapp_consent": False},
        )
        assert exp_post.status_code == 410


# ── 7 & 10. Internal Group Notifications & Duplicate Queue Prevention ─────────

@pytest.mark.asyncio
async def test_05_telecrm_intake_sends_group_notif_creates_consent_link_and_dedups(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "test-telecrm-token")
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)

    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()

    payload = {
        "eventName": "lead_created",
        "leadId": "telecrm_live_001",
        "fields": {
            "Name": "Priya Nair",
            "Phone": "+919844445555",
            "Email": "priya@example.com",
            "Lead Status": "Fresh Lead",
        },
    }

    with patch.object(webhooks_api, "_task_crm_notification", AsyncMock()) as mock_crm, \
         patch.object(webhooks_api, "manager") as mock_ws:
        mock_ws.send_new_lead_event = AsyncMock()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r1 = await client.post(
                "/webhooks/telecrm",
                json=payload,
                headers={"x-telecrm-token": "test-telecrm-token"},
            )
            assert r1.status_code == 200
            assert r1.json()["action"] == "created"
            assert mock_crm.await_count == 1

            # Webhook retry updates existing lead cleanly without resetting consent
            r2 = await client.post(
                "/webhooks/telecrm",
                json=payload,
                headers={"x-telecrm-token": "test-telecrm-token"},
            )
            assert r2.status_code == 200
            assert r2.json()["action"] == "updated"

    created = crud.get_lead_by_external_id(db, "telecrm_live_001")
    assert created is not None
    # Expiring consent link generated automatically without requiring TeleCRM custom fields
    assert db.query(models.ConsentCaptureToken).filter_by(lead_id=created.id).count() == 1
    # Zero consent fabricated
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=created.id).count() == 0

    # Polling duplicate protection on LeadNotificationScheduler
    notif_sched = LeadNotificationScheduler()
    q1 = notif_sched.enqueue_notification_in_tx(db, created, payload)
    db.commit()
    q2 = notif_sched.enqueue_notification_in_tx(db, created, payload)
    db.commit()
    assert q1.id == q2.id
    assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=created.id).count() == 1


# ── 8. Meta Template Preflight & Live WABA Approval Verification ─────────────

@pytest.mark.asyncio
async def test_06_meta_template_preflight_and_live_approval_checks(isolated_db, monkeypatch):
    db, _ = isolated_db
    lead = _mk_lead(db, phone="919855556666", email="wa@example.com")
    ConsentService.record_consent(
        db,
        lead_id=lead.id,
        channel="whatsapp",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=datetime.now(timezone.utc),
        evidence_reference="ev_wa_1",
    )
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "META_WABA_ID", "waba_test")
    monkeypatch.setattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "token_test")
    monkeypatch.setattr(settings, "META_VERIFY_TEMPLATE_APPROVAL_LIVE", True)

    wa = WhatsAppClient()
    wa.force_live_template_check = True

    # 1. Parameter count mismatch raises 132000 preflight error
    with pytest.raises(MetaTemplateParamCountMismatchError):
        await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            template_params=["OnlyOneParam"],
            language_code="en_US",
            lead_id=lead.id,
        )

    # 2. Rejected Meta template fails closed immediately
    with pytest.raises(MetaTemplateNotFoundError):
        await wa.send_template(
            to=lead.phone,
            template_name="aa_won_onboarding_v1",
            template_params=["A"] * 8,
            language_code="en_US",
            lead_id=lead.id,
        )

    # 3. Live WABA reports template NOT APPROVED -> fails closed with 132001
    MetaTemplateRegistry._LIVE_WABA_CACHE = {"fetched_at": 0.0, "details": {}}
    with patch.object(
        MetaTemplateRegistry,
        "verify_with_meta_waba",
        AsyncMock(
            return_value={
                "status": "SUCCESS",
                "catalog": {"aa_freshlead_welcome_v1": "PENDING"},
                "details": {
                    "aa_freshlead_welcome_v1": {
                        "status": "PENDING",
                        "language": "en_US",
                        "body_param_count": 2,
                    }
                },
            }
        ),
    ), patch.object(wa, "_post_meta_graph_api", AsyncMock()) as mock_send:
        with pytest.raises(MetaTemplateNotFoundError):
            await wa.send_template(
                to=lead.phone,
                template_name="aa_freshlead_welcome_v1",
                template_params=["Test Candidate", "Lokha"],
                language_code="en_US",
                lead_id=lead.id,
            )
        mock_send.assert_not_called()

    # 4. Live WABA APPROVED with matching language & param count succeeds
    MetaTemplateRegistry._LIVE_WABA_CACHE = {"fetched_at": 0.0, "details": {}}
    with patch.object(
        MetaTemplateRegistry,
        "verify_with_meta_waba",
        AsyncMock(
            return_value={
                "status": "SUCCESS",
                "catalog": {"aa_freshlead_welcome_v1": "APPROVED"},
                "details": {
                    "aa_freshlead_welcome_v1": {
                        "status": "APPROVED",
                        "language": "en_US",
                        "body_param_count": 2,
                    }
                },
            }
        ),
    ), patch.object(
        wa,
        "_post_meta_graph_api",
        AsyncMock(return_value={"success": True, "wamid": "wamid.live.1", "status": "accepted"}),
    ) as mock_send_ok:
        res = await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            template_params=["Test Candidate", "Lokha"],
            language_code="en_US",
            lead_id=lead.id,
        )
        assert res["success"] is True
        assert res["wamid"] == "wamid.live.1"
        mock_send_ok.assert_awaited_once()


# ── 9. SMTP Failures and Retries ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_07_smtp_transient_retry_and_permanent_failure(isolated_db, monkeypatch):
    db, _ = isolated_db
    lead = _mk_lead(db, phone="919866667777", email="smtp@example.com")
    ConsentService.record_consent(
        db,
        lead_id=lead.id,
        channel="email",
        consent_granted=True,
        consent_source="web_consent_portal",
        consent_timestamp=datetime.now(timezone.utc),
        evidence_reference="ev_em_1",
    )
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "sender@example.com")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "app-secret")

    es = EmailService()
    with patch("app.services.email_service.asyncio.sleep", AsyncMock()), \
         patch.object(
             es,
             "_smtp_send",
             AsyncMock(side_effect=[aiosmtplib.SMTPConnectError("temp fail"), {"250": "OK"}]),
         ) as mock_retry_smtp:
        ok_res = await es.send_welcome_email_detailed(
            name=lead.name,
            email=lead.email,
            lead_id=lead.id,
        )
        assert ok_res["success"] is True
        assert ok_res["status"] == "sent"
        assert mock_retry_smtp.await_count == 2

    with patch.object(
        es,
        "_smtp_send",
        AsyncMock(side_effect=PermanentSMTPError(535, "Authentication failed")),
    ) as mock_perm_smtp:
        perm_res = await es.send_welcome_email_detailed(
            name=lead.name,
            email=lead.email,
            lead_id=lead.id,
        )
        assert perm_res["success"] is False
        assert perm_res["is_permanent"] is True
        assert perm_res["status"] == "failed"
        assert mock_perm_smtp.await_count == 1


# ── 11. Webhook Delivery Status Updates (Acceptance vs Delivered vs Failed) ─

@pytest.mark.asyncio
async def test_08_webhook_delivery_status_transitions_never_fake_delivery(isolated_db, monkeypatch):
    db, _ = isolated_db
    lead = _mk_lead(db, phone="919877778888", email="whstatus@example.com")
    lead.welcome_whatsapp_sent = True
    lead.whatsapp_status = "SENT"
    db.commit()

    ev = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            delivery_status="SENT",
            whatsapp_status="SENT",
            wamid="wamid.track.1",
            template_name="aa_freshlead_welcome_v1",
        ),
    )

    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "")

    def _meta_status_payload(status_str: str, err_obj=None):
        st = {
            "id": "wamid.track.1",
            "status": status_str,
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "recipient_id": lead.phone,
        }
        if err_obj:
            st["errors"] = [err_obj]
        return {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "field": "messages",
                    "value": {
                        "metadata": {"phone_number_id": "12345"},
                        "statuses": [st],
                    },
                }]
            }],
        }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Provider "delivered" webhook confirms delivery
        r_del = await client.post("/webhook/whatsapp", json=_meta_status_payload("delivered"))
        assert r_del.status_code == 200
        db.expire_all()
        ev_del = db.query(models.CommunicationEvent).filter_by(id=ev.id).first()
        assert ev_del.delivery_status == "DELIVERED"
        assert ev_del.delivered_at is not None

        # Permanent failure webhook marks FAILED and clears welcome_whatsapp_sent
        r_fail = await client.post(
            "/webhook/whatsapp",
            json=_meta_status_payload(
                "failed",
                err_obj={"code": 131026, "title": "Message undeliverable", "message": "Not on WhatsApp"},
            ),
        )
        assert r_fail.status_code == 200
        db.expire_all()
        ev_fail = db.query(models.CommunicationEvent).filter_by(id=ev.id).first()
        lead_fail = crud.get_lead(db, lead.id)
        assert ev_fail.delivery_status == "FAILED"
        assert ev_fail.provider_error_code == 131026
        assert lead_fail.whatsapp_status == "FAILED"
        assert lead_fail.welcome_whatsapp_sent is False
        assert lead_fail.provider_retry_blocked is True
