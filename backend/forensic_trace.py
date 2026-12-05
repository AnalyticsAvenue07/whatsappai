"""
FORENSIC ANALYSIS SCRIPT — Step-by-step runtime trace.

Tests the LIVE running backend at http://localhost:8000.
Captures the actual HTTP response + infers what happened at each layer.

Run from backend/ directory:
    python forensic_trace.py

Each step is isolated. We stop and report the exact failure point.
"""

from __future__ import annotations

import asyncio
import json
import time
import sys
import os
import logging

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

sys.path.insert(0, os.path.dirname(__file__))

# ─────────────────────────────────────────────────────────────────
# Real test payload — mirrors what TeleCRM Async API actually sends
# ─────────────────────────────────────────────────────────────────
TELECRM_PAYLOAD = {
    "eventName": "lead_created",
    "lead": {
        "_id": f"forensic_test_{int(time.time())}",
        "name": "Forensic Test Lead",
        "phone": "9840809548",
        "email": "indconnect@analyticsavenue.in",
        "status": "new",
        "source": "forensic_test",
    }
}

BACKEND_URL = "http://localhost:8000"
BRIDGE_URL  = "http://localhost:3001"


def sep(title: str):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")


# ─────────────────────────────────────────────────────────────────
# STEP 1 — Read TELECRM_ACCESS_TOKEN from .env
# ─────────────────────────────────────────────────────────────────
def step1_read_token() -> str:
    sep("STEP 1 — Read TELECRM_ACCESS_TOKEN from .env")
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
    token = os.getenv("TELECRM_ACCESS_TOKEN", "")
    if not token:
        logger.error("TELECRM_ACCESS_TOKEN is EMPTY in .env — auth will fail!")
        sys.exit(1)
    logger.info(f"Token loaded | prefix={token[:20]}... | length={len(token)}")
    return token


# ─────────────────────────────────────────────────────────────────
# STEP 2 — POST webhook with full forensic logging
# ─────────────────────────────────────────────────────────────────
def step2_send_webhook(token: str) -> dict:
    sep("STEP 2 — POST /webhooks/telecrm with exact TeleCRM payload")
    import httpx

    headers = {
        "Content-Type": "application/json",
        "x-telecrm-token": token,
    }

    logger.info("REQUEST:")
    logger.info(f"  URL     : POST {BACKEND_URL}/webhooks/telecrm")
    logger.info(f"  headers : {json.dumps(headers, indent=4)}")
    logger.info(f"  payload : {json.dumps(TELECRM_PAYLOAD, indent=4)}")

    try:
        resp = httpx.post(
            f"{BACKEND_URL}/webhooks/telecrm",
            json=TELECRM_PAYLOAD,
            headers=headers,
            timeout=15.0,
        )
        logger.info(f"RESPONSE: status={resp.status_code}")
        try:
            body = resp.json()
            logger.info(f"  body={json.dumps(body, indent=4)}")
        except Exception:
            logger.info(f"  raw body={resp.text!r}")

        if resp.status_code == 401:
            logger.error("AUTH FAILED — token mismatch. Webhook rejected by backend.")
            logger.error("This means TeleCRM sends a token that doesn't match TELECRM_ACCESS_TOKEN.")
            logger.error("ACTION: Check the exact token TeleCRM sends in x-telecrm-token header.")
        elif resp.status_code == 200:
            body = resp.json()
            status = body.get("status")
            if status == "ignored":
                logger.error(f"WEBHOOK IGNORED by backend — reason={body.get('reason')}")
            elif status == "skipped":
                logger.error(f"WEBHOOK SKIPPED — reason={body.get('reason')} (likely no lead_id)")
            elif status == "error":
                logger.error(f"WEBHOOK ERROR — reason={body.get('reason')}")
            elif status == "success":
                logger.info(f"WEBHOOK ACCEPTED | event_type={body.get('event_type')} action={body.get('action')}")
                return body
        return resp.json()
    except httpx.ConnectError:
        logger.error("CANNOT CONNECT to backend at http://localhost:8000 — is it running?")
        sys.exit(1)
    except Exception as e:
        logger.error(f"HTTP error: {e}")
        return {}


# ─────────────────────────────────────────────────────────────────
# STEP 3 — Verify lead in database
# ─────────────────────────────────────────────────────────────────
def step3_verify_db(lead_id: str) -> dict | None:
    sep("STEP 3 — Verify lead in PostgreSQL")
    from app.database import SessionLocal
    from app import crud

    db = SessionLocal()
    try:
        db_lead = crud.get_lead_by_external_id(db, lead_id)
        if db_lead is None:
            logger.error(f"LEAD NOT FOUND in DB | lead_id={lead_id}")
            logger.error("This means crud.create_lead() failed or was never called.")
            return None
        logger.info(f"LEAD FOUND IN DB:")
        logger.info(f"  db_id                 = {db_lead.id}")
        logger.info(f"  lead_id               = {db_lead.lead_id}")
        logger.info(f"  name                  = {db_lead.name!r}")
        logger.info(f"  phone                 = {db_lead.phone!r}")
        logger.info(f"  email                 = {db_lead.email!r}")
        logger.info(f"  welcome_email_sent    = {db_lead.welcome_email_sent}")
        logger.info(f"  welcome_whatsapp_sent = {db_lead.welcome_whatsapp_sent}")
        logger.info(f"  notification_sent     = {db_lead.notification_sent}")

        issues = []
        if not db_lead.phone:
            issues.append("PHONE IS NULL/EMPTY — WhatsApp greeting will be SKIPPED")
        if not db_lead.email:
            issues.append("EMAIL IS NULL/EMPTY — email greeting will be SKIPPED")
        if db_lead.welcome_email_sent:
            issues.append("welcome_email_sent=True ALREADY — email idempotency will SKIP send")
        if db_lead.welcome_whatsapp_sent:
            issues.append("welcome_whatsapp_sent=True ALREADY — WA idempotency will SKIP send")

        for issue in issues:
            logger.warning(f"  ⚠️  {issue}")

        return {
            "id": db_lead.id,
            "phone": db_lead.phone,
            "email": db_lead.email,
            "welcome_email_sent": db_lead.welcome_email_sent,
            "welcome_whatsapp_sent": db_lead.welcome_whatsapp_sent,
        }
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────
# STEP 4 — Directly test WhatsApp bridge connectivity
# ─────────────────────────────────────────────────────────────────
def step4_test_bridge() -> None:
    sep("STEP 4 — Direct WhatsApp bridge test (phone send)")
    import httpx

    status_resp = httpx.get(f"{BRIDGE_URL}/status", timeout=5.0)
    status_data = status_resp.json()
    logger.info(f"Bridge status response: {json.dumps(status_data, indent=4)}")
    logger.info(f"  connected = {status_data.get('connected') or status_data.get('status')}")
    logger.info(f"  groupId   = {status_data.get('groupId')}")
    logger.info(f"  groupName = {status_data.get('groupName')}")

    is_connected = status_data.get("status") == "connected" or status_data.get("connected") is True
    group_id = status_data.get("groupId")

    if not is_connected:
        logger.error("BRIDGE NOT CONNECTED — All WhatsApp sends will FAIL with 'WhatsApp not connected'")
        return

    if not group_id:
        logger.error("GROUP NOT FOUND — CRM notifications will FAIL (group lookup returns None)")
        logger.error(f"  searched_for: {status_data.get('groupName')}")
        return

    logger.info(f"Bridge CONNECTED | group found: {status_data.get('groupName')} ({group_id})")


# ─────────────────────────────────────────────────────────────────
# STEP 5 — Direct phone send test via WhatsApp service
# ─────────────────────────────────────────────────────────────────
async def step5_test_whatsapp_direct() -> None:
    sep("STEP 5 — Direct WhatsApp send (phone number test)")
    from app.services.whatsapp_service import WhatsAppService

    svc = WhatsAppService()
    test_phone = TELECRM_PAYLOAD["lead"]["phone"]
    test_msg = "🧪 FORENSIC TEST: WhatsApp direct send working correctly. Ignore this message."

    logger.info(f"WHATSAPP_SEND_ATTEMPT | to={test_phone} | bridge={svc.bridge_url}")
    try:
        result = await svc.send_to_phone(test_phone, test_msg)
        logger.info(f"WHATSAPP_SEND_SUCCESS | result={result}")
    except Exception as e:
        logger.error(f"WHATSAPP_SEND_FAILED | error={e!r}")
        import traceback
        logger.error(traceback.format_exc())


# ─────────────────────────────────────────────────────────────────
# STEP 6 — Direct email send test via EmailService
# ─────────────────────────────────────────────────────────────────
async def step6_test_email_direct() -> None:
    sep("STEP 6 — Direct email send test")
    from app.services.email_service import EmailService
    from app.config import settings

    logger.info(f"EMAIL_CONFIG:")
    logger.info(f"  SMTP_HOST      = {settings.SMTP_HOST!r}")
    logger.info(f"  SMTP_PORT      = {settings.SMTP_PORT}")
    logger.info(f"  SMTP_USERNAME  = {settings.SMTP_USERNAME!r}")
    logger.info(f"  SMTP_PASSWORD  = {'*'*len(settings.SMTP_PASSWORD) if settings.SMTP_PASSWORD else 'EMPTY'}")
    logger.info(f"  SMTP_TLS       = {settings.SMTP_TLS}")
    logger.info(f"  SMTP_FROM      = {settings.SMTP_FROM_NAME} <{settings.SMTP_FROM_EMAIL}>")

    if not settings.SMTP_HOST or not settings.SMTP_USERNAME:
        logger.error("EMAIL_SKIPPED — SMTP not configured")
        return

    svc = EmailService()
    test_email = TELECRM_PAYLOAD["lead"]["email"]
    test_name  = TELECRM_PAYLOAD["lead"]["name"]

    logger.info(f"EMAIL_SEND_ATTEMPT | to={test_email} | name={test_name!r}")
    try:
        result = await svc.send_welcome_email(name=test_name, email=test_email)
        if result:
            logger.info(f"EMAIL_SEND_SUCCESS | delivered to {test_email}")
        else:
            logger.error(f"EMAIL_SEND_FAILED | service returned False")
    except Exception as e:
        logger.error(f"EMAIL_SEND_FAILED | error={e!r}")
        import traceback
        logger.error(traceback.format_exc())


# ─────────────────────────────────────────────────────────────────
# STEP 7 — Direct CRM group notification test
# ─────────────────────────────────────────────────────────────────
async def step7_test_crm_notification() -> None:
    sep("STEP 7 — Direct CRM group notification test")
    from app.services.telecrm_service import TeleCRMService, NormalisedLead
    from app.config import settings

    logger.info(f"CRM_GROUP = {settings.CRM_UPDATES_GROUP_NAME!r}")

    lead = NormalisedLead(
        lead_id=TELECRM_PAYLOAD["lead"]["_id"],
        name=TELECRM_PAYLOAD["lead"]["name"],
        phone=TELECRM_PAYLOAD["lead"]["phone"],
        email=TELECRM_PAYLOAD["lead"]["email"],
        status="new",
        source="forensic_test",
        event_type="lead_created",
    )

    svc = TeleCRMService()
    logger.info(f"CRM_NOTIFICATION_ATTEMPT | lead_id={lead.lead_id} | group={settings.CRM_UPDATES_GROUP_NAME!r}")
    try:
        result = await svc.send_whatsapp_notification(lead)
        logger.info(f"CRM_NOTIFICATION_RESULT | success={result}")
    except Exception as e:
        logger.error(f"CRM_NOTIFICATION_FAILED | error={e!r}")
        import traceback
        logger.error(traceback.format_exc())


# ─────────────────────────────────────────────────────────────────
# STEP 8 — Token match verification
# ─────────────────────────────────────────────────────────────────
def step8_token_match(token: str) -> None:
    sep("STEP 8 — Token validation logic audit")
    from app.services.telecrm_service import TeleCRMService
    from app.config import settings
    import hmac

    svc = TeleCRMService()
    stored = settings.TELECRM_ACCESS_TOKEN
    stored_prefix = stored.split(":")[0]

    logger.info(f"Stored token  : {stored[:30]}...  (len={len(stored)})")
    logger.info(f"Stored prefix : {stored_prefix[:20]}...  (len={len(stored_prefix)})")

    # Simulate what TeleCRM might send as the token
    # TeleCRM Async API sends the FULL composite token: {uuid}{enterpriseId}:{userId}
    test_cases = [
        ("full composite token", stored),
        ("UUID prefix only",     stored_prefix),
    ]

    for label, test_token in test_cases:
        headers_sim = {settings.TELECRM_AUTH_HEADER_NAME: test_token}
        result = svc.validate_webhook_token(headers_sim)
        logger.info(f"  [{label}] → validate_webhook_token = {result}")


# ─────────────────────────────────────────────────────────────────
# STEP 9 — Summary report
# ─────────────────────────────────────────────────────────────────
def step9_summary(webhook_ok: bool, lead_in_db: dict | None,
                   bridge_connected: bool, group_found: bool) -> None:
    sep("STEP 9 — EXECUTION TRACE SUMMARY")

    rows = [
        ("Webhook Received by backend",    webhook_ok),
        ("Lead Saved in DB",               lead_in_db is not None),
        ("Phone present in lead",          bool(lead_in_db and lead_in_db.get("phone"))),
        ("Email present in lead",          bool(lead_in_db and lead_in_db.get("email"))),
        ("WhatsApp bridge connected",      bridge_connected),
        ("CRM group found in bridge",      group_found),
    ]

    for label, ok in rows:
        icon = "✅" if ok else "❌"
        print(f"  {icon}  {label}")


# ─────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────
async def main():
    print("\n" + "="*60)
    print("  FORENSIC RUNTIME ANALYSIS")
    print("  CRM WhatsApp Integration")
    print("="*60)

    # Step 1 — Read token
    token = step1_read_token()

    # Step 8 — Token match audit (before sending)
    step8_token_match(token)

    # Step 2 — Send webhook
    webhook_result = step2_send_webhook(token)
    webhook_ok = webhook_result.get("status") == "success"
    lead_id = TELECRM_PAYLOAD["lead"]["_id"]

    # Wait briefly for background tasks to execute
    if webhook_ok:
        logger.info("\nWaiting 5s for background tasks to complete...")
        await asyncio.sleep(5)

    # Step 3 — Verify DB
    lead_in_db = step3_verify_db(lead_id)

    # Step 4 — Bridge status
    import httpx as _httpx
    bridge_resp = _httpx.get(f"{BRIDGE_URL}/status", timeout=5.0).json()
    bridge_connected = bridge_resp.get("status") == "connected"
    group_found = bool(bridge_resp.get("groupId"))

    step4_test_bridge()

    # Step 5 — Direct WhatsApp send
    await step5_test_whatsapp_direct()

    # Step 6 — Direct email send
    await step6_test_email_direct()

    # Step 7 — Direct CRM notification
    await step7_test_crm_notification()

    # Step 9 — Summary
    step9_summary(webhook_ok, lead_in_db, bridge_connected, group_found)

    print("\n" + "="*60)
    print("  FORENSIC ANALYSIS COMPLETE")
    print("  Review results above for root cause.")
    print("="*60 + "\n")


if __name__ == "__main__":
    asyncio.run(main())
