"""
WhatsApp Cloud API Webhook Receiver.

Meta's production webhook integration requires two endpoints on the same path:

  GET  /webhook/whatsapp  — One-time verification handshake performed by Meta
                            when you save the Callback URL in the Business dashboard.
  POST /webhook/whatsapp  — Ongoing delivery of inbound messages and delivery-status
                            events from Meta's Cloud API.

Design principles
-----------------
* This module is ADDITIVE — it does NOT modify or disable the Baileys bridge path
  (POST /webhooks/whatsapp/incoming in webhooks.py).  Both paths can coexist.

* All heavy work (LangGraph / AIGateway invocation) is dispatched through the
  same _user_queue_manager that the Baileys path uses, so serialization, dedup,
  and lifecycle tracking are shared automatically.

* Status updates (sent / delivered / read / failed) are looked up by
  whatsapp_message_id on the Conversation table and reflected in
  CommunicationEvent.delivery_status — no new tables needed.

* Meta requires a 200 response within ~20 seconds.  The POST handler reads
  and validates the payload synchronously, then schedules AI work via
  asyncio background task, exactly matching the pattern in webhooks.py.

HMAC verification
-----------------
Every POST from Meta carries an X-Hub-Signature-256 header:
  sha256=<hex of HMAC-SHA256(raw_body, app_secret)>

We compute the same HMAC and compare with hmac.compare_digest() to prevent
timing attacks.  If the header is absent or the signature does not match we
return 403 immediately, before touching any payload.

If WHATSAPP_APP_SECRET is not configured (e.g. development), HMAC verification
is skipped with a warning.  Set it in production.

Auth exemption
--------------
The GET handler is intentionally public (no auth).  Meta's infrastructure sends
the challenge request from a server that has no knowledge of our internal
auth headers.  The verify_token parameter acts as the shared secret.

The POST handler uses HMAC-SHA256 (X-Hub-Signature-256) as its auth mechanism,
which is entirely different from the TeleCRM access-token header scheme.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.responses import PlainTextResponse

from app import crud, models
from app.config import settings
from app.database import SessionLocal
from app.utils.comm_utils import mask_phone

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Router — note: /webhook (singular) to match Meta's documented URL scheme.
# This is DISTINCT from the existing /webhooks (plural) prefix for TeleCRM.
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/webhook", tags=["whatsapp-cloud"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _verify_meta_signature(raw_body: bytes, signature_header: str) -> bool:
    """
    Verify X-Hub-Signature-256 header against the raw request body.

    Meta sends:  X-Hub-Signature-256: sha256=<hex_digest>
    We compute:  hmac.new(WHATSAPP_APP_SECRET, raw_body, sha256).hexdigest()
    and compare with constant-time hmac.compare_digest() to prevent timing attacks.
    """
    from app.services.guardrails_service import GuardrailsService
    return GuardrailsService.verify_webhook_hmac(raw_body, signature_header)


def _extract_text_message(msg: Dict[str, Any]) -> Optional[str]:
    """
    Extract plain text from a Meta Cloud API message object.
    Handles: text, interactive (button_reply / list_reply), button.
    Returns None for unsupported types (image, audio, document, sticker, etc.).
    """
    msg_type: str = msg.get("type", "")

    if msg_type == "text":
        return msg.get("text", {}).get("body", "").strip() or None

    if msg_type == "interactive":
        interactive = msg.get("interactive", {})
        int_type = interactive.get("type", "")
        if int_type == "button_reply":
            return interactive.get("button_reply", {}).get("title", "").strip() or None
        if int_type == "list_reply":
            return interactive.get("list_reply", {}).get("title", "").strip() or None

    if msg_type == "button":
        return msg.get("button", {}).get("text", "").strip() or None

    # Unsupported type — log and skip AI pipeline
    logger.info(f"CLOUD_API_UNSUPPORTED_MSG_TYPE | type={msg_type}")
    return None


# ---------------------------------------------------------------------------
# GET /webhook/whatsapp  — Meta verification handshake
# ---------------------------------------------------------------------------

@router.get(
    "/whatsapp",
    summary="Meta WhatsApp Cloud API — Webhook Verification",
    description=(
        "Public endpoint for Meta's one-time GET verification handshake. "
        "Meta sends hub.mode=subscribe, hub.verify_token, and hub.challenge. "
        "Returns hub.challenge as plain text with 200 if verify_token matches; "
        "403 otherwise. No internal auth headers required."
    ),
    response_class=PlainTextResponse,
    tags=["whatsapp-cloud"],
)
async def whatsapp_cloud_verify(request: Request) -> PlainTextResponse:
    """
    GET /webhook/whatsapp

    Meta's verification handshake.  Called once when you register the
    Callback URL in the Meta Business dashboard.

    Query params:
      hub.mode         — must be "subscribe"
      hub.verify_token — compared against WHATSAPP_VERIFY_TOKEN in settings
      hub.challenge    — opaque token; echoed back on success
    """
    params = request.query_params
    mode = params.get("hub.mode", "")
    token = params.get("hub.verify_token", "")
    challenge = params.get("hub.challenge", "")

    logger.info(
        "CLOUD_API_VERIFY_ATTEMPT | "
        f"mode={mode!r} | "
        f"token_present={bool(token)} | "
        f"challenge_present={bool(challenge)}"
    )

    expected_token = settings.WHATSAPP_VERIFY_TOKEN

    if not expected_token:
        logger.error(
            "CLOUD_API_VERIFY_ERROR | WHATSAPP_VERIFY_TOKEN is not configured. "
            "Set it in .env and the Meta dashboard."
        )
        return PlainTextResponse("Server misconfigured", status_code=500)

    if mode == "subscribe" and token == expected_token:
        logger.info("CLOUD_API_VERIFY_SUCCESS | Meta webhook verification passed ✅")
        return PlainTextResponse(challenge, status_code=200)

    logger.warning(
        "CLOUD_API_VERIFY_FAILED | "
        f"mode={mode!r} expected='subscribe' | "
        f"token_match={token == expected_token}"
    )
    return PlainTextResponse("Forbidden", status_code=403)


# ---------------------------------------------------------------------------
# POST /webhook/whatsapp  — inbound messages + delivery status events
# ---------------------------------------------------------------------------

@router.post(
    "/whatsapp",
    summary="Meta WhatsApp Cloud API — Inbound Messages & Status Events",
    description=(
        "Receives inbound WhatsApp messages and delivery/read receipts from "
        "Meta's Cloud API.  Verifies X-Hub-Signature-256 before processing. "
        "Hands inbound messages off to the same MessageHandler pipeline that "
        "the Baileys bridge uses.  Returns 200 immediately; AI processing runs "
        "asynchronously in background to meet Meta's fast-acknowledgement requirement."
    ),
    tags=["whatsapp-cloud"],
)
async def whatsapp_cloud_webhook(request: Request) -> Dict[str, Any]:
    """
    POST /webhook/whatsapp

    Meta Cloud API event payload structure:
      {
        "object": "whatsapp_business_account",
        "entry": [{
          "id": "<WABA_ID>",
          "changes": [{
            "value": {
              "messaging_product": "whatsapp",
              "metadata": { "phone_number_id": "...", "display_phone_number": "..." },
              "contacts": [{ "profile": { "name": "..." }, "wa_id": "..." }],
              "messages": [{ "id": "...", "from": "...", "timestamp": "...",
                             "type": "text", "text": { "body": "..." } }],
              "statuses": [{ "id": "...", "status": "delivered", "timestamp": "...",
                             "recipient_id": "..." }]
            },
            "field": "messages"
          }]
        }]
      }
    """
    import uuid
    request_id = f"cwa_{uuid.uuid4().hex[:12]}"
    recv_ts = datetime.now(tz=timezone.utc).isoformat()

    # ── 1. Read raw body FIRST (needed for HMAC before JSON parsing) ─────────
    raw_body: bytes = await request.body()
    signature_header: str = request.headers.get("x-hub-signature-256", "")

    logger.info(
        f"[{request_id}] CLOUD_API_WEBHOOK_HIT | "
        f"timestamp={recv_ts} | "
        f"bytes={len(raw_body)} | "
        f"sig_present={bool(signature_header)}"
    )

    # ── 2. HMAC verification — reject unsigned / tampered payloads ────────────
    if not _verify_meta_signature(raw_body, signature_header):
        logger.warning(f"[{request_id}] CLOUD_API_HMAC_REJECT | returning 403")
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=403,
            content={"error": "Invalid signature", "request_id": request_id},
        )

    # ── 3. Parse JSON payload ─────────────────────────────────────────────────
    import json as _json
    try:
        payload: Dict[str, Any] = _json.loads(raw_body)
    except Exception:
        logger.error(
            f"[{request_id}] CLOUD_API_JSON_ERROR | "
            "failed to parse body as JSON:\n" + traceback.format_exc()
        )
        # Return 200 to prevent Meta retry loops on permanently invalid payloads
        return {"status": "error_acknowledged", "reason": "invalid_json"}

    # ── 4. Top-level object check ─────────────────────────────────────────────
    if payload.get("object") != "whatsapp_business_account":
        logger.info(
            f"[{request_id}] CLOUD_API_IGNORED | "
            f"object={payload.get('object')!r} (not whatsapp_business_account)"
        )
        return {"status": "ignored", "reason": "non_whatsapp_object"}

    logger.debug(f"[{request_id}] CLOUD_API_PAYLOAD | {_json.dumps(payload)[:1000]}")

    # ── 5. Walk entry[].changes[] ────────────────────────────────────────────
    processed_messages: int = 0
    processed_statuses: int = 0

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            field = change.get("field")

            # ── 5a. Process Account Quality / Messaging Tier Updates ──────────
            if field == "account_update":
                _dispatch_account_update(change.get("value", {}), request_id)
                continue

            if field != "messages":
                continue

            value: Dict[str, Any] = change.get("value", {})

            # ── 5b. Process inbound messages ─────────────────────────────────
            for msg in value.get("messages", []):
                _dispatch_inbound_message(
                    value=value,
                    msg=msg,
                    request_id=request_id,
                    recv_ts=recv_ts,
                )
                processed_messages += 1

            # ── 5c. Process delivery / read status updates ────────────────────
            for status_event in value.get("statuses", []):
                _dispatch_status_update(
                    status_event=status_event,
                    request_id=request_id,
                )
                processed_statuses += 1

    logger.info(
        f"[{request_id}] CLOUD_API_PROCESSED | "
        f"messages={processed_messages} | "
        f"statuses={processed_statuses} | "
        f"elapsed_ms={(datetime.now(tz=timezone.utc) - datetime.fromisoformat(recv_ts)).total_seconds() * 1000:.1f}"
    )

    # Always return 200 quickly — Meta will retry on any non-2xx
    return {"status": "received", "request_id": request_id}



# ---------------------------------------------------------------------------
# Account Update Dispatch — tracks Meta quality rating & messaging tier
# ---------------------------------------------------------------------------

def _dispatch_account_update(value: Dict[str, Any], request_id: str) -> None:
    """
    Handle Meta account_update webhook events (quality_rating & messaging_tier).
    """
    event_type = value.get("event", "")
    phone_number = value.get("phone_number", "")
    quality_rating = value.get("current_limit", "") or value.get("quality_rating", "GREEN")
    messaging_tier = value.get("messaging_tier", "")

    logger.info(
        f"[{request_id}] META_ACCOUNT_UPDATE | event={event_type} | phone={phone_number} | "
        f"quality={quality_rating} | tier={messaging_tier}"
    )

    from app.database import SessionLocal
    from app.models import MetaAccountState

    db = SessionLocal()
    try:
        state = db.query(MetaAccountState).filter(MetaAccountState.id == 1).first()
        if not state:
            state = MetaAccountState(id=1, quality_rating="GREEN", messaging_tier="TIER_250")
            db.add(state)

        if "quality" in event_type.lower() or quality_rating:
            state.quality_rating = str(quality_rating).upper()
        if messaging_tier:
            state.messaging_tier = str(messaging_tier).upper()

        db.commit()
        logger.info(f"[{request_id}] META_ACCOUNT_STATE_SAVED | quality={state.quality_rating} | tier={state.messaging_tier}")
    except Exception as err:
        logger.error(f"[{request_id}] META_ACCOUNT_UPDATE_DB_ERROR | error={err}")
        db.rollback()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Inbound message dispatch — normalizes and hands off to existing pipeline
# ---------------------------------------------------------------------------

def _dispatch_inbound_message(
    value: Dict[str, Any],
    msg: Dict[str, Any],
    request_id: str,
    recv_ts: str,
) -> None:
    """
    Normalize a Meta Cloud API message object into the same field set that
    MessageHandler.process_incoming_message() expects, then schedule it through
    the existing _user_queue_manager (same serialization / dedup / lifecycle).
    """
    # ── Extract fields from Meta payload ─────────────────────────────────────
    wamid: str = msg.get("id", "")  # Meta's WhatsApp message ID (wamid)
    from_number: str = msg.get("from", "")  # Sender's WhatsApp ID (E.164 digits, no +)
    ts_unix: str = msg.get("timestamp", "")

    # Resolve display name from the parallel contacts[] array
    contacts: List[Dict] = value.get("contacts", [])
    contact_name: str = ""
    if contacts:
        contact_name = contacts[0].get("profile", {}).get("name", "")

    phone: str = from_number  # E.164 digits from Meta

    # Extract message text (supports text, interactive reply, button)
    message_text: Optional[str] = _extract_text_message(msg)

    logger.info(
        f"[{request_id}] META_INBOUND_RECEIVED | "
        f"wamid={wamid} | "
        f"from={from_number} | "
        f"phone={phone} | "
        f"name={contact_name!r} | "
        f"transport=cloud_api | "
        f"type={msg.get('type', '?')} | "
        f"ts={ts_unix} | "
        f"text_len={len(message_text) if message_text else 0}"
    )
    logger.info(
        f"[{request_id}] INBOUND_WHATSAPP_RECEIVED | "
        f"wamid={wamid} | "
        f"from={from_number} | "
        f"phone={phone} | "
        f"name={contact_name!r} | "
        f"transport=cloud_api | "
        f"type={msg.get('type', '?')} | "
        f"ts={ts_unix} | "
        f"text_len={len(message_text) if message_text else 0}"
    )

    if not from_number:
        logger.warning(f"[{request_id}] CLOUD_API_MSG_NO_SENDER | wamid={wamid} — dropping")
        return

    if not message_text:
        logger.info(
            f"[{request_id}] CLOUD_API_MSG_SKIPPED | "
            f"wamid={wamid} | from={from_number} | "
            f"type={msg.get('type', '?')} | reason=no_extractable_text"
        )
        return

    # PART 17: Inbound Deduplication Check
    from app.database import SessionLocal
    from app import crud, models
    from app.utils.comm_utils import normalize_phone
    user_key = normalize_phone(phone) if phone else from_number

    logger.info(f"[{request_id}] META_INBOUND_DEDUP_CHECK | wamid={wamid} | user_key={user_key}")
    if wamid:
        db_dedup = SessionLocal()
        try:
            existing_msg = db_dedup.query(models.MessageLifecycle).filter(models.MessageLifecycle.message_id == wamid).first()
            if existing_msg:
                logger.info(f"[{request_id}] INBOUND_DUPLICATE_SUPPRESSED | wamid={wamid} | phone={mask_phone(user_key)}")
                return
        finally:
            db_dedup.close()

    logger.info(f"[{request_id}] INBOUND_MESSAGE_RECEIVED | wamid={wamid} | phone={mask_phone(user_key)}")
    logger.info(f"[{request_id}] META_INBOUND_ACCEPTED | wamid={wamid} | phone={mask_phone(user_key)}")

    # ── 1. Update 24h Customer Service Window & Opt-Out DB Flags ─────────────
    db_win = SessionLocal()
    try:
        from datetime import timedelta
        from app.services.canonical_lead_resolver import CanonicalLeadResolver
        lead = CanonicalLeadResolver.resolve(db_win, user_key, request_id=request_id)
        if lead:
            logger.info(f"[{request_id}] LEAD_RESOLVED | lead_id={lead.id} | phone={mask_phone(user_key)}")
            logger.info(f"[{request_id}] CONVERSATION_RESOLVED | lead_id={lead.id} | state={lead.conversation_state}")
        now_utc = datetime.now(tz=timezone.utc)
        if lead:
            lead.last_customer_message_at = now_utc
            db_win.commit()

            # Session window is now OPEN
            logger.info(f"[{request_id}] SESSION_WINDOW_OPEN | lead_id={lead.id} | phone={mask_phone(user_key)} | expires_at={(now_utc + timedelta(hours=24)).isoformat()}")
            logger.info(f"[{request_id}] WHATSAPP_SESSION_WINDOW_OPENED | lead_id={lead.id} | phone={mask_phone(user_key)} | correlation_id={request_id}")
            logger.info(f"[{request_id}] FOLLOWUP_SESSION_WINDOW_REOPENED | lead_id={lead.id} | session_window=OPEN | correlation_id={request_id}")
            logger.info(f"[{request_id}] FOLLOWUP_WAKE_REQUESTED | lead_id={lead.id} | trigger=inbound_message | evaluate_nurture=False")

            # Wake scheduler for background loops without evaluating pending nurture sends
            try:
                from app.services.followup_scheduler import get_followup_scheduler, FollowupScheduler
                get_followup_scheduler().wake()
                # Must NOT evaluate pending nurture sends on inbound message (Task T3 / E3 fix)
                asyncio.create_task(FollowupScheduler.evaluate_lead_followups(lead.id, allow_nurture=False))
            except Exception as wake_err:
                logger.warning(f"[{request_id}] Failed to wake followup scheduler on session open: {wake_err}")

            # Broadcast live update to connected WebSocket clients immediately
            try:
                from app.websocket_manager import manager
                asyncio.create_task(
                    manager.broadcast({
                        "type": "lead_update",
                        "event": "STATUS_UPDATE",
                        "data": {
                            "lead_id": lead.id,
                            "phone": user_key,
                            "session_window": "OPEN",
                        }
                    })
                )
            except Exception as ws_err:
                logger.warning(f"[{request_id}] Error broadcasting WebSocket session open: {ws_err}")

            text_upper = message_text.strip().upper()

            # Opt-out keywords
            opt_out_keywords = {"STOP", "UNSUBSCRIBE", "QUIT", "CANCEL", "OPT OUT", "OPTOUT", "REMOVE ME", "DO NOT MESSAGE", "DO NOT CONTACT", "DONT CONTACT"}
            if text_upper in opt_out_keywords:
                lead.opted_out = True
                lead.opted_out_at = now_utc
                lead.marketing_opted_out = True
                lead.marketing_opted_out_at = now_utc
                try:
                    from app.services.followup_scheduler import FollowupScheduler
                    from app.services.consent_service import ConsentService
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    ConsentService.record_opt_out(
                        db_win,
                        lead.id,
                        opt_out_type="global",
                        reason=f"candidate_replied_{text_upper.lower()}",
                    )
                    FollowupScheduler.cancel_initial_followups(db_win, lead.id, reason="candidate_opted_out")
                    FollowupScheduler.cancel_post_conversation_followups(db_win, lead.id, reason="candidate_opted_out")
                    FollowupScheduler.cancel_memory_followup(db_win, lead.id, reason="candidate_opted_out")
                    crud.cancel_all_lead_followup_sequences(db_win, lead.id, reason="candidate_opted_out")
                    OnboardingWorkflow.on_followups_stopped_or_completed(
                        db_win, lead, reason="candidate_opted_out", channel="whatsapp", request_id=request_id
                    )
                except Exception as _opt_err:
                    logger.warning(f"[{request_id}] OPT_OUT_CANCEL_WARN | lead_id={lead.id} | error={_opt_err}")
                db_win.commit()
                logger.info(f"[{request_id}] LEAD_OPTED_OUT | phone={mask_phone(user_key)} | lead_id={lead.id}")

                # Send opt-out confirmation via Meta Cloud API directly
                from app.services.whatsapp_client import get_whatsapp_client
                asyncio.create_task(
                    get_whatsapp_client().send_message(
                        to=user_key,
                        message="You have unsubscribed from automated WhatsApp updates. Reply START to resubscribe.",
                        request_id=request_id,
                        lead_id=lead.id,
                        bypass_opt_out_check=True,
                    )
                )

                return  # Do not trigger AI pipeline for opt-out messages

            # Opt-in keywords (do NOT fabricate marketing consent without explicit source/timestamp)
            elif text_upper in ("START", "SUBSCRIBE"):
                lead.opted_out = False
                db_win.commit()
                logger.info(f"[{request_id}] LEAD_OPTED_IN_TRANSACTIONAL | phone={mask_phone(user_key)} | lead_id={lead.id}")

            # Non-opt-out inbound reply immediately stops pending initial/proactive follow-ups
            else:
                try:
                    from app.services.followup_scheduler import FollowupScheduler
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    FollowupScheduler.cancel_initial_followups(db_win, lead.id, reason="candidate_replied")
                    FollowupScheduler.cancel_post_conversation_followups(db_win, lead.id, reason="candidate_replied")
                    FollowupScheduler.cancel_memory_followup(db_win, lead.id, reason="candidate_replied")
                    crud.mark_awareness_replied(db_win, lead.id)
                    OnboardingWorkflow.on_followups_stopped_or_completed(
                        db_win, lead, reason="candidate_replied", channel="whatsapp", request_id=request_id
                    )
                except Exception as _rep_err:
                    logger.warning(f"[{request_id}] INBOUND_CANCEL_INITIAL_WARN | lead_id={lead.id} | error={_rep_err}")

            db_win.commit()
    except Exception as win_err:
        logger.warning(f"[{request_id}] CLOUD_API_WINDOW_UPDATE_WARN | {win_err}")
        db_win.rollback()
    finally:
        db_win.close()

    # ── 2. Create message lifecycle record ────────────────────────────────────
    db_lc = SessionLocal()
    try:
        from app.services.lifecycle import MessageLifecycleTracker
        MessageLifecycleTracker.create_lifecycle(
            db_lc,
            message_id=wamid,
            phone=user_key,
            request_id=request_id,
            status="RECEIVED",
        )
        MessageLifecycleTracker.update_lifecycle(db_lc, request_id, "NORMALIZED")
        MessageLifecycleTracker.update_lifecycle(db_lc, request_id, "IDENTIFIED")
        MessageLifecycleTracker.update_lifecycle(db_lc, request_id, "QUEUED")
    except Exception as lc_err:
        logger.warning(f"[{request_id}] CLOUD_API_LIFECYCLE_WARN | {lc_err}")
    finally:
        db_lc.close()

    # ── 3. Enqueue to shared queue manager ────────────────────────────────────
    from app.api.webhooks import get_user_queue_manager
    from app.services.message_handler import MessageHandler

    queue_mgr = get_user_queue_manager()
    seq = queue_mgr.register_inbound(user_key, request_id)

    queue_mgr.enqueue_message(
        user_key=user_key,
        message_coro=MessageHandler.process_incoming_message(
            from_number=from_number,
            message=message_text,
            is_group=False,
            phone=user_key,
            message_id=wamid,
            request_id=request_id,
            sequence=seq,
        ),
        request_id=request_id,
    )

    logger.info(
        f"[{request_id}] CLOUD_API_MSG_ENQUEUED | "
        f"user_key={user_key} | wamid={wamid} | seq={seq}"
    )



# ---------------------------------------------------------------------------
# Status update dispatch — reflects Cloud API receipts into Conversation rows
# ---------------------------------------------------------------------------

def _dispatch_status_update(
    status_event: Dict[str, Any],
    request_id: str,
) -> None:
    """
    Handle a delivery/read/failed status update from Meta Cloud API.

    Meta status payload:
      {
        "id": "<wamid>",          # The message's WhatsApp message ID
        "status": "delivered",    # sent | delivered | read | failed
        "timestamp": "1234567890",
        "recipient_id": "919840809548",
        "errors": [               # Present when status == "failed"
          {
            "code": 131026,
            "title": "Message undeliverable",
            "message": "Message Undeliverable.",
            "error_data": {"details": "Recipient phone number not on WhatsApp"}
          }
        ]
      }

    Authoritative provider correlation is performed strictly via WAMID to prevent
    status corruption of unrelated events.
    """
    from app.services.provider_error_classifier import MetaErrorClassifier, ProviderErrorCategory
    from app.database import SessionLocal
    from app.models import Conversation, CommunicationEvent, Lead

    wamid: str = status_event.get("id", "")
    raw_status: str = status_event.get("status", "")
    status_val: str = raw_status.lower().strip() if raw_status else ""
    recipient: str = status_event.get("recipient_id", "")
    timestamp_raw = status_event.get("timestamp", "")
    errors_list = status_event.get("errors", [])

    logger.info(
        f"[{request_id}] CLOUD_API_STATUS | "
        f"wamid={wamid} | status={status_val} | recipient={recipient} | "
        f"has_errors={bool(errors_list)}"
    )

    if not wamid or not status_val:
        logger.warning(f"[{request_id}] CLOUD_API_STATUS_INCOMPLETE | skipping | wamid={wamid} | status={status_val}")
        return

    # Parse timestamp safely
    provider_dt = None
    if timestamp_raw:
        try:
            provider_dt = datetime.fromtimestamp(int(timestamp_raw), tz=timezone.utc)
        except Exception:
            provider_dt = datetime.now(tz=timezone.utc)
    else:
        provider_dt = datetime.now(tz=timezone.utc)

    # Extract all available Meta error fields
    err_code: Optional[int] = None
    err_title: str = ""
    err_msg: str = ""
    err_details: str = ""
    if errors_list and isinstance(errors_list, list):
        first_err = errors_list[0] if isinstance(errors_list[0], dict) else {}
        err_code = first_err.get("code")
        err_title = first_err.get("title", "")
        err_msg = first_err.get("message", "")
        err_data = first_err.get("error_data", {})
        if isinstance(err_data, dict):
            err_details = err_data.get("details", "")
        elif err_data:
            err_details = str(err_data)

    classification = MetaErrorClassifier.classify(
        code=err_code,
        title=err_title,
        message=err_msg,
        details=err_details,
    )
    sanitized_event = MetaErrorClassifier.sanitize_payload(status_event)

    db = SessionLocal()
    try:
        # PRIMARY authoritative correlation via WAMID on communication_events
        comm_event = (
            db.query(CommunicationEvent)
            .filter(CommunicationEvent.wamid == wamid)
            .first()
        )

        # Secondary correlation via Conversation.whatsapp_message_id
        conv = (
            db.query(Conversation)
            .filter(Conversation.whatsapp_message_id == wamid)
            .first()
        )

        lead_id = None
        if comm_event:
            lead_id = comm_event.lead_id
        elif conv:
            lead_id = conv.lead_id

        # If NO matching record exists with this WAMID in either table:
        if not comm_event and not conv:
            logger.warning(
                f"[{request_id}] ORPHANED_META_STATUS\n"
                f"wamid={wamid}\n"
                f"recipient={recipient}\n"
                f"status={status_val}\n"
                f"error={err_msg or err_title or 'none'}"
            )
            logger.warning(
                f"[{request_id}] ORPHANED_META_STATUS | wamid={wamid} | recipient={recipient} | "
                f"status={status_val} | error_code={err_code} | error_title={err_title} | "
                f"error_message={err_msg} | error_details={err_details}"
            )
            return

        # ── Handle Status Transitions ──
        if status_val == "failed":
            # Out-of-order protection: a delayed failure webhook older than DELIVERED/READ
            # (or any failure arriving after READ) must NEVER regress confirmed status.
            if comm_event and str(comm_event.delivery_status or "").upper() in ("DELIVERED", "READ"):
                existing_dt = comm_event.read_at or comm_event.delivered_at or comm_event.provider_timestamp
                if existing_dt and existing_dt.tzinfo is None:
                    existing_dt = existing_dt.replace(tzinfo=timezone.utc)
                is_older_failure = (
                    existing_dt is not None
                    and provider_dt is not None
                    and int(provider_dt.timestamp()) < int(existing_dt.timestamp())
                )
                if str(comm_event.delivery_status or "").upper() == "READ" or is_older_failure:
                    logger.warning(
                        f"[{request_id}] META_OUT_OF_ORDER_FAILURE_IGNORED | lead_id={lead_id} | "
                        f"wamid={wamid} | current_status={comm_event.delivery_status} | "
                        f"incoming_error_code={err_code}"
                    )
                    return

            # Duplicate failure webhook protection: avoid repeating side effects for identical error
            if (
                comm_event
                and str(comm_event.delivery_status or "").upper() == "FAILED"
                and comm_event.provider_error_code == err_code
                and comm_event.provider_timestamp is not None
            ):
                logger.info(
                    f"[{request_id}] META_DUPLICATE_FAILURE_IGNORED | lead_id={lead_id} | "
                    f"wamid={wamid} | error_code={err_code}"
                )
                return

            # Exact Root-Cause Logging (multi-line exact format and structured line)
            logger.error(
                f"[{request_id}] META_DELIVERY_FAILED\n"
                f"lead_id={lead_id}\n"
                f"wamid={wamid}\n"
                f"recipient={recipient}\n"
                f"error_code={err_code}\n"
                f"error_title={err_title}\n"
                f"error_message={err_msg}\n"
                f"error_details={err_details}"
            )
            logger.error(
                f"[{request_id}] META_DELIVERY_FAILED | lead_id={lead_id} | wamid={wamid} | "
                f"recipient={recipient} | error_code={err_code} | error_title={err_title} | "
                f"error_message={err_msg} | error_details={err_details} | "
                f"category={classification.category.value} | retryable={classification.is_retryable}"
            )

            if comm_event and (str(comm_event.message_type or "").startswith("INITIAL_") or comm_event.message_type == "FOLLOW_UP"):
                base_fu_type = comm_event.message_type.replace("_TEXT", "") if comm_event.message_type else "INITIAL_5M"
                fu_row = (
                    db.query(models.LeadFollowupSchedule)
                    .filter(
                        models.LeadFollowupSchedule.lead_id == lead_id,
                        models.LeadFollowupSchedule.followup_type == base_fu_type,
                    )
                    .order_by(models.LeadFollowupSchedule.id.desc())
                    .first()
                )
                sched_id = fu_row.id if fu_row else "N/A"
                cycle_num = getattr(fu_row, "cycle", 1) if fu_row else 1
                logger.error(
                    f"[{request_id}] FOLLOWUP_META_FAILED | lead_id={lead_id} | "
                    f"followup_type={base_fu_type} | schedule_id={sched_id} | cycle={cycle_num} | "
                    f"correlation_id={request_id} | event_id={comm_event.id} | wamid={wamid} | "
                    f"error_code={err_code} | error_message={err_msg}"
                )

            if comm_event:
                comm_event.delivery_status = "FAILED"
                comm_event.whatsapp_status = "FAILED"
                comm_event.provider_status = "failed"
                comm_event.provider_error_code = err_code
                comm_event.provider_error_title = err_title
                comm_event.provider_error_message = err_msg
                comm_event.provider_error_details = err_details
                comm_event.provider_error_raw_sanitized = sanitized_event
                comm_event.provider_recipient_id = recipient
                comm_event.provider_timestamp = provider_dt
                comm_event.failure_timestamp = provider_dt
                comm_event.failure_reason = classification.user_friendly_summary

            if comm_event and comm_event.message_type == "WELCOME_WHATSAPP":
                logger.error(
                    f"[{request_id}] GREETING_RESEND_FAILED | lead_id={lead_id} | "
                    f"event_id={comm_event.id} | wamid={wamid} | error_code={err_code} | "
                    f"error_title={err_title} | error_message={err_msg}"
                )
                if lead_id:
                    try:
                        from app.services.followup_scheduler import FollowupScheduler
                        FollowupScheduler.cancel_initial_followups(
                            db,
                            lead_id,
                            reason=f"PROVIDER_{err_code}" if err_code else "PROVIDER_FAILURE",
                        )
                    except Exception as fu_cancel_err:
                        logger.warning(f"[{request_id}] Error cancelling initial followups on greeting failure: {fu_cancel_err}")

            if lead_id:
                lead = db.query(Lead).filter(Lead.id == lead_id).first()
                if lead:
                    lead.whatsapp_status = "FAILED"
                    if comm_event and comm_event.message_type == "WELCOME_WHATSAPP":
                        lead.welcome_whatsapp_sent = False
                        logger.warning(
                            f"[{request_id}] GREETING_FAILED | lead_id={lead_id} | "
                            f"event_id={comm_event.id} | error_code={err_code} | "
                            f"reason={comm_event.failure_reason or err_title}"
                        )
                    if err_code == 131049:
                        # 131049: Ecosystem policy cooldown (24-hour backoff)
                        from datetime import timedelta
                        cooldown_hours = getattr(settings, "WHATSAPP_131049_RETRY_COOLDOWN_HOURS", 24)
                        lead.last_provider_failure_at = provider_dt
                        lead.next_retry_at = provider_dt + timedelta(hours=cooldown_hours)
                        lead.provider_retry_blocked = True
                        logger.info(
                            f"[{request_id}] GREETING_RESEND_COOLDOWN | lead_id={lead_id} | "
                            f"next_retry_at={lead.next_retry_at.isoformat()} | cooldown_hours={cooldown_hours}"
                        )
                    elif err_code == 130472 or "part of an experiment" in f"{err_msg} {err_details}".lower():
                        # 130472: Recipient phone number is part of a Meta experiment (never auto-retry)
                        lead.provider_retry_blocked = True
                        lead.next_retry_at = None
                        lead.last_provider_failure_at = provider_dt
                        logger.warning(
                            f"[{request_id}] RECIPIENT_EXPERIMENT_RESTRICTED | lead_id={lead_id} | "
                            f"phone={lead.phone} | error_code={err_code or 130472} | action=mark_permanent_no_auto_retry"
                        )
                    elif err_code == 131026:
                        # 131026: Recipient not on WhatsApp / undeliverable (Permanent, zero spam retry)
                        lead.provider_retry_blocked = True
                        lead.next_retry_at = None  # No cooldown retry for invalid numbers
                        lead.last_provider_failure_at = provider_dt
                        if hasattr(lead, "phone_has_whatsapp"):
                            lead.phone_has_whatsapp = False
                        logger.warning(
                            f"[{request_id}] RECIPIENT_NOT_ON_WHATSAPP | lead_id={lead_id} | "
                            f"phone={lead.phone} | error_code=131026 | action=mark_permanent_failure_no_retry"
                        )
                    elif err_code == 132001:
                        # 132001: Template configuration issue (Do NOT blame recipient or set cooldown)
                        logger.error(
                            f"[{request_id}] META_TEMPLATE_CONFIG_ERROR | lead_id={lead_id} | "
                            f"template={comm_event.template_name if comm_event else 'unknown'} | "
                            f"error_code=132001 | action=preserve_failed_event_requires_template_fix"
                        )


            # If this was linked to a follow-up schedule and error is NOT retryable, dead-letter it
            if comm_event and not classification.is_retryable and lead_id:
                try:
                    from app.models import LeadFollowupSchedule
                    fu_schedule = (
                        db.query(LeadFollowupSchedule)
                        .filter(
                            LeadFollowupSchedule.lead_id == lead_id,
                            LeadFollowupSchedule.status.in_(["PROCESSING", "PENDING", "SENT"]),
                        )
                        .order_by(LeadFollowupSchedule.scheduled_at.desc())
                        .first()
                    )
                    if fu_schedule:
                        fu_schedule.status = "DEAD_LETTER"
                        fu_schedule.last_error = f"Meta permanent failure: {classification.user_friendly_summary}"
                        logger.info(
                            f"[{request_id}] FOLLOWUP_SCHEDULE_DEAD_LETTERED | schedule_id={fu_schedule.id} | "
                            f"reason={fu_schedule.last_error}"
                        )
                except Exception as fu_err:
                    logger.warning(f"[{request_id}] Error dead-lettering followup schedule: {fu_err}")

        elif status_val in ("sent", "delivered", "read"):
            logger.info(
                f"[{request_id}] META_DELIVERY_STATUS | lead_id={lead_id} | wamid={wamid} | "
                f"recipient={recipient} | status={status_val}"
            )

            status_rank = {
                "QUEUED": 0,
                "PENDING": 0,
                "PROCESSING": 0,
                "SCHEDULED": 0,
                "RETRY_QUEUED": 0,
                "UNCERTAIN_TIMEOUT": 0,
                "ACCEPTED": 1,
                "HELD_FOR_QUALITY_ASSESSMENT": 1,
                "SENT": 2,
                "DELIVERED": 3,
                "READ": 4,
            }
            incoming_rank = status_rank.get(status_val.upper(), 0)
            prev_ev_status = str(comm_event.delivery_status or "").upper() if comm_event else ""
            prev_ev_rank = status_rank.get(prev_ev_status, -1)
            is_duplicate_or_stale = bool(comm_event and prev_ev_rank >= incoming_rank)

            if comm_event:
                if incoming_rank > prev_ev_rank:
                    comm_event.provider_status = status_val
                    comm_event.provider_recipient_id = recipient
                    comm_event.provider_timestamp = provider_dt

                if status_val == "sent":
                    if prev_ev_rank < 2:
                        was_held = prev_ev_status == "HELD_FOR_QUALITY_ASSESSMENT"
                        comm_event.delivery_status = "SENT"
                        comm_event.whatsapp_status = "SENT"
                        comm_event.sent_at = comm_event.sent_at or provider_dt
                        if was_held:
                            logger.info(
                                f"[{request_id}] META_QUALITY_HOLD_RELEASED_SENT | lead_id={lead_id} | "
                                f"event_id={comm_event.id} | wamid={wamid} | timestamp={provider_dt.isoformat()}"
                            )
                elif status_val == "delivered":
                    if prev_ev_rank < 3:
                        comm_event.delivery_status = "DELIVERED"
                        comm_event.whatsapp_status = "DELIVERED"
                        comm_event.sent_at = comm_event.sent_at or provider_dt
                        comm_event.delivered_at = comm_event.delivered_at or provider_dt
                    if str(comm_event.message_type or "").startswith("INITIAL_") or comm_event.message_type == "FOLLOW_UP":
                        base_fu_type = comm_event.message_type.replace("_TEXT", "") if comm_event.message_type else "INITIAL_5M"
                        fu_row = (
                            db.query(models.LeadFollowupSchedule)
                            .filter(
                                models.LeadFollowupSchedule.lead_id == lead_id,
                                models.LeadFollowupSchedule.followup_type == base_fu_type,
                            )
                            .order_by(models.LeadFollowupSchedule.id.desc())
                            .first()
                        )
                        sched_id = fu_row.id if fu_row else "N/A"
                        cycle_num = getattr(fu_row, "cycle", 1) if fu_row else 1
                        if fu_row and fu_row.status != "DELIVERED":
                            fu_row.status = "DELIVERED"
                        logger.info(
                            f"[{request_id}] FOLLOWUP_META_DELIVERED | lead_id={lead_id} | "
                            f"followup_type={base_fu_type} | schedule_id={sched_id} | cycle={cycle_num} | "
                            f"correlation_id={request_id} | event_id={comm_event.id} | wamid={wamid} | status=DELIVERED"
                        )
                        logger.info(
                            f"[{request_id}] FOLLOWUP_DELIVERED | lead_id={lead_id} | "
                            f"event_id={comm_event.id} | wamid={wamid} | status=DELIVERED"
                        )
                elif status_val == "read":
                    if prev_ev_rank < 4:
                        comm_event.delivery_status = "READ"
                        comm_event.whatsapp_status = "READ"
                        comm_event.sent_at = comm_event.sent_at or provider_dt
                        comm_event.read_at = comm_event.read_at or provider_dt
                        if not comm_event.delivered_at:
                            comm_event.delivered_at = provider_dt

            if status_val == "delivered" and not is_duplicate_or_stale:
                try:
                    from app.services.outbound_queue import get_outbound_queue
                    get_outbound_queue().mark_customer_delivered(provider_dt)
                except Exception:
                    pass

            if lead_id:
                lead = db.query(Lead).filter(Lead.id == lead_id).first()
                if lead:
                    curr_lead_rank = status_rank.get(str(getattr(lead, "whatsapp_status", "") or "").upper(), -1)
                    if status_val == "sent" and incoming_rank > curr_lead_rank:
                        lead.whatsapp_status = "SENT"
                        if comm_event and comm_event.message_type == "WELCOME_WHATSAPP":
                            lead.welcome_whatsapp_sent = True
                            lead.welcome_sent_at = lead.welcome_sent_at or provider_dt
                            lead.greeting_sent_at = lead.greeting_sent_at or provider_dt
                            try:
                                from app.services.onboarding_workflow import OnboardingWorkflow
                                OnboardingWorkflow.on_welcome_whatsapp_accepted(
                                    db,
                                    lead,
                                    wamid=wamid,
                                    provider_status="sent",
                                    request_id=request_id,
                                )
                            except Exception as wf_sent_err:
                                logger.warning(f"[{request_id}] WORKFLOW_WA_SENT_SYNC_WARN | lead_id={lead.id} | err={wf_sent_err}")
                    elif status_val in ("delivered", "read"):
                        if incoming_rank > curr_lead_rank:
                            lead.whatsapp_status = status_val.upper()
                        if comm_event and comm_event.message_type == "WELCOME_WHATSAPP":
                            was_already_delivered = bool(lead.greeting_delivered_at) or prev_ev_status in ("DELIVERED", "READ")
                            lead.welcome_whatsapp_sent = True
                            if not lead.greeting_delivered_at:
                                lead.greeting_delivered_at = provider_dt
                            lead.provider_retry_blocked = False
                            lead.next_retry_at = None
                            if not lead.greeting_sent_at:
                                lead.greeting_sent_at = provider_dt

                            if is_duplicate_or_stale and was_already_delivered:
                                logger.info(
                                    f"[{request_id}] GREETING_WEBHOOK_DUPLICATE_IGNORED | lead_id={lead_id} | "
                                    f"event_id={comm_event.id} | wamid={wamid} | status={status_val} | prev_status={prev_ev_status}"
                                )
                            else:
                                logger.info(
                                    f"[{request_id}] META_DELIVERED | lead_id={lead_id} | "
                                    f"event_id={comm_event.id} | wamid={wamid} | provider_status={status_val} | "
                                    f"timestamp={provider_dt.isoformat()}"
                                )
                                logger.info(
                                    f"[{request_id}] GREETING_DELIVERED | lead_id={lead_id} | "
                                    f"event_id={comm_event.id} | wamid={wamid} | provider_status={status_val}"
                                )
                                logger.info(
                                    f"[{request_id}] GREETING_RESEND_DELIVERED | lead_id={lead_id} | "
                                    f"event_id={comm_event.id} | wamid={wamid} | provider_status={status_val}"
                                )

                                # Re-evaluate and reactivate initial follow-up sequence ONLY if stopped & eligible
                                from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
                                from app.services.onboarding_workflow import OnboardingWorkflow
                                was_stopped = bool(getattr(lead, "initial_followup_sequence_stopped", False))
                                reactivated = False
                                if was_stopped:
                                    reactivated = FollowupScheduler.reactivate_initial_followups(
                                        db=db,
                                        lead_id=lead.id,
                                        request_id=request_id,
                                        event_id=comm_event.id,
                                    )

                                # Schedule/reconcile initial followups strictly on first delivery confirmation or valid reactivation
                                scheduled_fu_count = 0
                                has_reply, _ = OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)
                                if (not was_already_delivered or reactivated) and not has_reply and not OnboardingWorkflow.is_closed_or_handoff(lead):
                                    try:
                                        scheduled_res = FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_delivered_at, request_id)
                                        scheduled_fu_count = len(scheduled_res) if isinstance(scheduled_res, (list, tuple, set)) else int(scheduled_res or 0)
                                        if scheduled_fu_count > 0:
                                            logger.info(
                                                f"[{request_id}] FOLLOWUP_SCHEDULED | lead_id={lead.id} | "
                                                f"channel=whatsapp | count={scheduled_fu_count} | wamid={wamid} | "
                                                f"timestamp={provider_dt.isoformat()}"
                                            )
                                        get_followup_scheduler().wake()
                                    except Exception as fu_err:
                                        logger.error(f"[{request_id}] FAILED_TO_SCHEDULE_FOLLOWUPS_ON_DELIVERED | lead_id={lead.id} | error={fu_err}")

                                try:
                                    OnboardingWorkflow.on_welcome_whatsapp_delivered(
                                        db,
                                        lead,
                                        wamid=wamid,
                                        followups_scheduled=scheduled_fu_count,
                                        request_id=request_id,
                                    )
                                except Exception as wf_err:
                                    logger.warning(f"[{request_id}] WORKFLOW_WA_DELIVERED_SYNC_WARN | lead_id={lead.id} | err={wf_err}")

        try:
            from app.services.historical_telecrm_campaign_service import sync_historical_campaign_webhook_status
            sync_historical_campaign_webhook_status(
                db=db,
                wamid=wamid,
                comm_event_id=comm_event.id if comm_event else None,
                status_val=status_val,
                provider_dt=provider_dt,
                error_summary=classification.user_friendly_summary if status_val == "failed" else None,
                is_retryable=classification.is_retryable if status_val == "failed" else None,
            )
        except Exception as _hist_sync_err:
            logger.warning(f"[{request_id}] Historical campaign webhook sync error: {_hist_sync_err}")

        db.commit()
        logger.info(
            f"[{request_id}] CLOUD_API_STATUS_UPDATED | wamid={wamid} | lead_id={lead_id} | "
            f"provider_status={status_val} | delivery_status={comm_event.delivery_status if comm_event else 'NONE'}"
        )

        # Broadcast live status update to connected WebSocket clients
        if lead_id:
            try:
                from app.websocket_manager import manager
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(
                        manager.broadcast({
                            "type": "lead_update",
                            "lead_id": lead_id,
                            "update_type": "COMMUNICATION_STATUS_CHANGED",
                            "data": {
                                "lead_id": lead_id,
                                "event_id": comm_event.id if comm_event else None,
                                "wamid": wamid,
                                "delivery_status": comm_event.delivery_status if comm_event else status_val.upper(),
                                "provider_status": status_val,
                                "provider_error_code": err_code if status_val == "failed" else None,
                                "next_retry_at": lead.next_retry_at.isoformat() if lead and getattr(lead, "next_retry_at", None) else None,
                                "provider_retry_blocked": getattr(lead, "provider_retry_blocked", False) if lead else False,
                            }
                        })
                    )
            except Exception as ws_err:
                logger.warning(f"[{request_id}] Error broadcasting WebSocket status: {ws_err}")

    except Exception as db_err:
        logger.error(
            f"[{request_id}] CLOUD_API_STATUS_DB_ERROR | wamid={wamid} | error={db_err}\n" + traceback.format_exc()
        )
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()

