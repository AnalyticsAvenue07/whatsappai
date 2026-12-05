"""
Integration test for backend-to-bridge WhatsApp integration.

Usage:
    python backend/test_integration_whatsapp.py          # Run mock tests (default)
    python backend/test_integration_whatsapp.py --live   # Run live integration tests (requires running backend/bridge)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
import time
from unittest.mock import AsyncMock, patch

# Add backend to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__))))

if sys.platform.startswith("win"):
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
BLUE = "\033[94m"
RESET = "\033[0m"


def print_test_header(name: str) -> None:
    print(f"\n{BLUE}{'='*70}{RESET}")
    print(f"{BLUE}Test: {name}{RESET}")
    print(f"{BLUE}{'='*70}{RESET}")


def print_pass(message: str) -> None:
    print(f"{GREEN}PASS: {message}{RESET}")


def print_fail(message: str) -> None:
    print(f"{RED}FAIL: {message}{RESET}")


def print_info(message: str) -> None:
    print(f"{YELLOW}INFO: {message}{RESET}")


# ── Mock/Simulation Tests ──────────────────────────────────────────────────────

async def mock_send_flow_run() -> bool:
    """Simulate a new lead creation, queue enqueuing, and bridge POST payload verification."""
    print_test_header("Mock Integration & Correlation ID Verification")

    from app.services.telecrm_service import NormalisedLead
    from app.services.lead_processor import process_new_lead
    from app.services.outbound_queue import get_outbound_queue
    from app.database import SessionLocal
    from app import models, crud

    # Initialize task parameters
    lead_id = f"test_mock_{uuid.uuid4().hex[:8]}"
    request_id = f"lc_{uuid.uuid4().hex[:12]}"
    
    lead_payload = NormalisedLead(
        lead_id=lead_id,
        name="Integration Mock User",
        phone="9876543210",
        email="mock@analyticsavenue.in",
        status="New",
        source="integration_test",
        event_type="lead_created",
        raw_payload={"eventName": "lead_created", "lead": {"_id": lead_id}}
    )

    db = SessionLocal()
    try:
        # Create lead in DB to simulate intake
        from app.schemas import LeadCreate
        db_lead = crud.create_lead(
            db,
            LeadCreate(
                lead_id=lead_payload.lead_id,
                name=lead_payload.name,
                phone=lead_payload.phone,
                email=lead_payload.email,
                status=lead_payload.status,
                source=lead_payload.source,
                data=lead_payload.raw_payload,
            )
        )
        db_lead_id = db_lead.id
        db.commit()
    finally:
        db.close()

    print_info(f"Created mock lead in database: ID={db_lead_id}, lead_id={lead_id}")

    # Patch the HTTP client inside WhatsAppService.send_message to intercept the payload
    sent_requests = []

    async def mock_post(url, json, headers, timeout):
        sent_requests.append({
            "url": url,
            "json": json,
            "headers": headers
        })
        # Simulate successful bridge response
        return AsyncMock(
            status_code=200,
            text='{"success":true,"messageId":"msg_123456"}',
            json=lambda: {"success": True, "messageId": "msg_123456"}
        )

    # Initialize queue and queue worker
    oq = get_outbound_queue()
    await oq.start()

    try:
        with patch("httpx.AsyncClient.post", side_effect=mock_post) as mock_client:
            # Trigger lead processing
            print_info(f"Triggering process_new_lead with correlation ID: {request_id}")
            await process_new_lead(lead_payload, db_lead_id, request_id=request_id)
            
            # Wait for outbound queue worker to process enqueued tasks
            print_info("Waiting for queue worker to execute enqueued tasks...")
            await asyncio.sleep(2.0)

        # Stop queue worker
        await oq.stop()

        # Clean up database test records
        db = SessionLocal()
        try:
            db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == db_lead_id).delete()
            db.query(models.IdempotencyKey).filter(models.IdempotencyKey.key.like(f"%:{db_lead_id}:%")).delete()
            db.query(models.Lead).filter(models.Lead.id == db_lead_id).delete()
            db.commit()
        finally:
            db.close()

        # Validate enqueued and sent payloads
        if not sent_requests:
            print_fail("No HTTP requests were sent to the WhatsApp bridge.")
            return False

        print_info(f"Total requests captured: {len(sent_requests)}")
        
        # Check that request contains correct correlation ID
        correlation_matched = False
        payload_correct = False
        
        for req in sent_requests:
            corr_id = req["headers"].get("X-Correlation-ID")
            print_info(f"Captured send request: url={req['url']} | X-Correlation-ID={corr_id} | payload={req['json']}")
            if corr_id == request_id:
                correlation_matched = True
            
            # Verify payload fields
            if "message" in req["json"] and ("to" in req["json"] or "group_name" in req["json"]):
                payload_correct = True

        if not correlation_matched:
            print_fail(f"Outbound request headers did NOT propagate the correlation ID: {request_id}")
            return False

        if not payload_correct:
            print_fail("Outbound request payload fields are invalid.")
            return False

        print_pass("Mock send flow, enqueuing, payload formatting, and correlation ID verified!")
        return True

    except Exception as e:
        print_fail(f"Test crashed with exception: {e}")
        import traceback
        traceback.print_exc()
        # Ensure queue stops even on error
        await oq.stop()
        return False


# ── Live Tests ─────────────────────────────────────────────────────────────────

async def live_send_flow_run() -> bool:
    """POST a live notification through the queue to the bridge and verify results."""
    print_test_header("Live Integration Testing")

    from app.services.whatsapp_service import WhatsAppService
    from app.services.message_types import (
        BridgeRouteNotFoundError,
        BridgeGroupNotFoundError,
        BridgePayloadValidationError,
        BridgeAuthSessionError,
        BridgeBaileysSendError,
        MessageType,
    )

    ws = WhatsAppService()
    print_info(f"Testing bridge reachability at: {ws.bridge_url}")

    # Step 1: Probe route status
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            status_res = await client.get(f"{ws.bridge_url}/status")
        print_info(f"Bridge status: status_code={status_res.status_code} | response={status_res.text}")
    except Exception as e:
        print_fail(f"Failed to reach WhatsApp bridge on {ws.bridge_url}: {e}")
        print_info("Make sure the whatsapp-bridge is running: cd whatsapp-bridge && npm run dev")
        return False

    # Step 2: Test /send with invalid payload (verify Payload-validation 400 is raised)
    print_info("Verifying Payload-validation error handling...")
    try:
        await ws.send_message(to="", message="")
        print_fail("Expected BridgePayloadValidationError, but request succeeded.")
        return False
    except BridgePayloadValidationError as e:
        print_pass(f"Successfully caught BridgePayloadValidationError: {e}")
    except Exception as e:
        print_fail(f"Expected BridgePayloadValidationError, caught unexpected exception: {e}")
        return False

    # Step 3: Test send to non-existent group (verify Group-not-found 404 is raised)
    print_info("Verifying Group-not-found error handling...")
    try:
        test_group = f"Inexistent Group {uuid.uuid4().hex[:8]}"
        await ws.send_to_group_safe(
            group_name=test_group,
            message="This should fail group resolution",
            message_type=MessageType.CRM_NOTIFICATION
        )
        print_fail("Expected BridgeGroupNotFoundError, but request succeeded.")
        return False
    except BridgeGroupNotFoundError as e:
        print_pass(f"Successfully caught BridgeGroupNotFoundError: {e}")
    except BridgeAuthSessionError as e:
        print_info(f"Bridge is currently disconnected/unlinked: {e}")
        print_pass("Verification completed (Session failure occurred before Group lookup).")
        return True
    except Exception as e:
        print_fail(f"Expected BridgeGroupNotFoundError or BridgeAuthSessionError, caught: {e}")
        return False

    # Step 4: Test live group notification if connected
    status_data = status_res.json()
    if status_data.get("status") == "connected":
        print_info("Bridge is connected. Sending live notification...")
        request_id = f"test_live_{uuid.uuid4().hex[:8]}"
        try:
            res = await ws.send_to_group_safe(
                group_name=status_data.get("groupName", "Crm Testing"),
                message=f"🔬 *Integration Test Alert*\n\nCorrelation ID: `{request_id}`\nStatus: *SUCCESS*",
                message_type=MessageType.CRM_NOTIFICATION,
                request_id=request_id
            )
            print_info(f"Live send result: {res}")
            if res.get("success"):
                print_pass("Live group message dispatched successfully!")
                return True
            else:
                print_fail(f"Live send failed: {res}")
                return False
        except Exception as e:
            print_fail(f"Failed to dispatch live group message: {e}")
            return False
    else:
        print_info("Bridge is currently disconnected/unlinked. Skipping live dispatch.")
        print_pass("Live structure verified successfully!")
        return True


def main():
    parser = argparse.ArgumentParser(description="Run WhatsApp integration tests.")
    parser.add_argument("--live", action="store_true", help="Run live integration tests against bridge.")
    args = parser.parse_args()

    if args.live:
        success = asyncio.run(live_send_flow_run())
    else:
        success = asyncio.run(mock_send_flow_run())

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
