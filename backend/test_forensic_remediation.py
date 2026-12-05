import sys
import os
import uuid
from datetime import datetime, timezone

# Add backend directory to sys.path
backend_dir = os.path.dirname(os.path.abspath(__file__))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

from app.database import SessionLocal, engine
from app.database_migration import apply_migrations
from app import models, crud, schemas
import asyncio
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.whatsapp_templates import META_GREETING_TEMPLATE_NAME

def run_tests():
    print("=== STARTING CRM WHATSAPP INTEGRATION FORENSIC REMEDIATION VERIFICATION ===")
    apply_migrations(engine)
    
    # 1. DB Column Verification
    print("\n--- TEST 1: Database Column Check on CommunicationEvent ---")
    db = SessionLocal()
    try:
        from sqlalchemy import inspect
        inspector = inspect(engine)
        columns = [c["name"] for c in inspector.get_columns("communication_events")]
        print(f"CommunicationEvent columns: {columns}")
        assert "wamid" in columns, "Column 'wamid' missing from communication_events"
        assert "failure_reason" in columns, "Column 'failure_reason' missing from communication_events"
        assert "sent_at" in columns, "Column 'sent_at' missing from communication_events"
        print("[OK] Test 1 Passed: wamid, failure_reason, sent_at columns are verified in DB.")
    finally:
        db.close()

    # 2. Authoritative Outreach Status & Timeline Truthfulness
    print("\n--- TEST 2: Authoritative Outreach Status & Timeline Truthfulness ---")
    db = SessionLocal()
    try:
        # Create a test lead
        test_lead = models.Lead(
            name="Forensic Test Candidate",
            email=f"forensic_test_{uuid.uuid4().hex[:6]}@example.com",
            phone=f"+919999{uuid.uuid4().hex[:6]}",
            source="Forensic Test",
            status="New",
            welcome_whatsapp_sent=False,
            welcome_email_sent=False,
            notification_sent=False,
        )
        db.add(test_lead)
        db.commit()
        db.refresh(test_lead)
        lead_id = test_lead.id
        print(f"Created test lead with ID: {lead_id}")

        # Check initial outreach status
        outreach = crud.get_lead_authoritative_outreach_status(db, lead_id)
        print(f"Initial outreach status: {outreach}")
        assert outreach["welcome_whatsapp"]["status"] == "NOT_SENT"
        assert outreach["welcome_email"]["status"] == "NOT_SENT"
        assert outreach["crm_notification"]["status"] == "NOT_SENT"
        print("[OK] Test 2.1 Passed: Initial status is NOT_SENT.")

        # Simulate FAILED WhatsApp event (e.g. Session window closed or API error)
        event_wa = models.CommunicationEvent(
            lead_id=lead_id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            template_name="aa_freshlead_welcome_v1",
            recipient=test_lead.phone,
            delivery_status="FAILED",
            failure_reason="MetaCloudApiError: Error 131047: Re-engagement message",
            message="Welcome to AA Forensic Test",
            retry_count=1,
            created_at=datetime.now(tz=timezone.utc),
        )
        # Simulate FAILED Email event
        event_em = models.CommunicationEvent(
            lead_id=lead_id,
            channel="email",
            message_type="WELCOME_EMAIL",
            recipient=test_lead.email,
            delivery_status="FAILED",
            failure_reason="SMTP connection timed out",
            message="Welcome Email Content",
            retry_count=0,
            created_at=datetime.now(tz=timezone.utc),
        )
        # Simulate SUCCESSFUL CRM Notification
        event_crm = models.CommunicationEvent(
            lead_id=lead_id,
            channel="crm_group",
            message_type="CRM_NOTIFICATION",
            recipient="Crm Testing",
            delivery_status="SENT",
            wamid="baileys_msg_12345",
            message="New Lead Ingested: Forensic Test",
            retry_count=0,
            sent_at=datetime.now(tz=timezone.utc),
            created_at=datetime.now(tz=timezone.utc),
        )
        db.add_all([event_wa, event_em, event_crm])
        db.commit()

        # Re-check authoritative status
        outreach_after_fail = crud.get_lead_authoritative_outreach_status(db, lead_id)
        print(f"Authoritative outreach status after failure: {outreach_after_fail}")
        assert outreach_after_fail["welcome_whatsapp"]["status"] == "FAILED", f"Expected FAILED, got {outreach_after_fail['welcome_whatsapp']['status']}"
        assert outreach_after_fail["welcome_email"]["status"] == "FAILED", f"Expected FAILED, got {outreach_after_fail['welcome_email']['status']}"
        assert outreach_after_fail["crm_notification"]["status"] == "SENT", f"Expected SENT, got {outreach_after_fail['crm_notification']['status']}"
        assert test_lead.welcome_whatsapp_sent is False, "welcome_whatsapp_sent must remain False on failure"
        print("[OK] Test 2.2 Passed: FAILED WhatsApp/Email correctly reflected in authoritative outreach status without masking!")

        # Verify Timeline Items include all required fields
        timeline = crud.get_lead_timeline(db, lead_id)
        print(f"Timeline items count: {len(timeline)}")
        for item in timeline:
            print(f"  Timeline item [{item.item_type}]: status={item.delivery_status}, template={item.template_name}, wamid={item.wamid}, failure_reason={item.failure_reason}")
            if item.item_type == "WELCOME_WHATSAPP":
                assert item.failure_reason == "MetaCloudApiError: Error 131047: Re-engagement message"
                assert item.template_name == "aa_freshlead_welcome_v1"
            elif item.item_type == "CRM_NOTIFICATION":
                assert item.wamid == "baileys_msg_12345"
                assert item.delivery_status == "SENT"
        print("[OK] Test 2.3 Passed: Timeline items accurately expose wamid, failure_reason, and template_name.")

        # Simulate SUCCESSFUL WhatsApp event
        event_wa_success = models.CommunicationEvent(
            lead_id=lead_id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            template_name="aa_freshlead_welcome_v1",
            recipient=test_lead.phone,
            delivery_status="SENT",
            wamid="wamid.HBgNNzk4OTg2ODgxMzAVAgARGBI1NjY0Mzg4OUU5MzI4OEQwMkQA",
            message="Welcome to AA Forensic Test",
            sent_at=datetime.now(tz=timezone.utc),
            created_at=datetime.now(tz=timezone.utc),
        )
        test_lead.welcome_whatsapp_sent = True
        db.add(event_wa_success)
        db.commit()

        outreach_success = crud.get_lead_authoritative_outreach_status(db, lead_id)
        print(f"Authoritative outreach status after success: {outreach_success}")
        assert outreach_success["welcome_whatsapp"]["status"] == "SENT"
        print("[OK] Test 2.4 Passed: Successful WhatsApp dispatch correctly sets SENT.")

    finally:
        db.close()

    # 3. Follow-Up Generation Check (Zero Obsolete Template Dependencies)
    print("\n--- TEST 3: Initial Follow-Up Generator Validation ---")
    mock_lead = models.Lead(
        id=99999,
        name="Rahul Sharma",
        phone="+919876543210",
        email="rahul@example.com",
        source="Website",
        data={"interested_course": "Data Science with GenAI", "experience": "2 years"},
        memory_v2={"episodic": {"background": "IT Professional"}},
    )
    
    stages = ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]
    for stage in stages:
        # Window closed
        msg_closed = asyncio.run(InitialFollowupMessageGenerator.generate_message(
            lead=mock_lead,
            followup_type=stage,
            request_id="test_req_closed",
            is_window_open=False,
        ))
        print(f"Stage {stage} (Window Closed) -> Transport: {msg_closed['transport_mode']}, Template: {msg_closed.get('template_name')}")
        assert msg_closed["transport_mode"] == "text", f"Expected text mode for closed window in {stage}"
        assert msg_closed["template_name"] is None, f"Expected None template, got {msg_closed.get('template_name')}"
        assert msg_closed.get("message") and len(msg_closed["message"]) > 10, f"Expected non-empty dynamic text for {stage}"
        
        # Window open
        msg_open = asyncio.run(InitialFollowupMessageGenerator.generate_message(
            lead=mock_lead,
            followup_type=stage,
            request_id="test_req_open",
            is_window_open=True,
        ))
        print(f"Stage {stage} (Window Open) -> Transport: {msg_open['transport_mode']}, Text: {msg_open.get('message')[:60]}...")
        assert msg_open["transport_mode"] == "text", f"Expected text mode for open window in {stage}"
        assert msg_open["template_name"] is None, f"Expected None template, got {msg_open.get('template_name')}"
        assert msg_open.get("message") and len(msg_open["message"]) > 10, f"Expected non-empty dynamic text for {stage}"
        assert "aa_followup_5m" not in msg_open.get("message", "")
        assert "aa_followup_30m" not in msg_open.get("message", "")

    print("[OK] Test 3 Passed: All initial follow-up stages generated as pure plain text without templates.")

    print("\n=================================================================")
    print("ALL FORENSIC REMEDIATION TESTS PASSED SUCCESSFULLY (100% GREEN)!")
    print("=================================================================")

if __name__ == "__main__":
    run_tests()

