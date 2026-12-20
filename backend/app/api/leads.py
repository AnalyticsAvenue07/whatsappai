from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List, Optional
from app import crud, schemas
from app.database import get_db

router = APIRouter(prefix="/leads", tags=["leads"])


@router.get("/stats", response_model=schemas.LeadStatsResponse)
def get_lead_stats(db: Session = Depends(get_db)):
    """
    GET /leads/stats
    Returns real-time aggregated metrics across all leads in the database:
    total lead count, status breakdown, 7d/14d/30d daily velocity, channel stats.
    """
    return crud.get_lead_stats(db)


@router.get("/", response_model=List[schemas.LeadResponse])
def get_leads(
    skip: int = Query(0, ge=0),
    limit: int = Query(1000, ge=1, le=10000),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """
    Get leads ordered by creation date (newest first).
    Supports high pagination limits (up to 10,000) and optional server-side status/search filtering.
    """
    leads = crud.get_leads(db, skip=skip, limit=limit, status=status, search=search)
    return leads


@router.post("/", response_model=schemas.LeadResponse)
async def create_manual_lead(
    lead: schemas.LeadCreate,
    db: Session = Depends(get_db)
):
    """
    Manually create a new lead. Uses the exact same onboarding pipeline as TeleCRM leads:
    Creates timeline audit events immediately in DB before enqueuing for background delivery.
    """
    import uuid
    import logging
    logger = logging.getLogger(__name__)
    request_id = f"manual_{uuid.uuid4().hex[:12]}"

    if lead.phone:
        from app.utils.comm_utils import validate_phone_number
        is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
        if not is_valid_phone:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid phone number: {phone_err}. Please provide a valid 10-digit mobile number or standard E.164 number.",
            )
        lead.phone = clean_phone

    # Enforce MANUAL normalized source while preserving any admin-supplied permission evidence
    # (never auto-grants permission just because an administrator entered contact details).
    if not lead.source:
        lead.source = "MANUAL"
    lead.source_normalized = "MANUAL"
    from app.utils.comm_utils import mask_phone, mask_email, extract_source_and_permission_metadata
    src_meta = extract_source_and_permission_metadata(lead.source, lead.data if isinstance(lead.data, dict) else {})
    if not lead.permission_evidence:
        lead.permission_evidence = src_meta.get("permission_evidence")
    logger.info(f"[{request_id}] LEAD_RECEIVED | source=MANUAL | original_source={lead.source} | name={lead.name} | phone={mask_phone(lead.phone)} | email={mask_email(lead.email)}")
    logger.info(f"[{request_id}] LEAD_VALIDATED | lead_id={lead.lead_id} | is_valid=True")
    logger.info(f"[{request_id}] LEAD_CLASSIFIED | lead_id={lead.lead_id} | status={lead.status or 'Fresh Lead'} | historical=False")
    logger.info(f"[{request_id}] LEAD_ELIGIBLE | lead_id={lead.lead_id} | eligible_for_onboarding=True")

    # DB-First: Deduplicate by external lead_id before inserting
    from sqlalchemy.exc import IntegrityError
    existing_lead = crud.get_lead_by_external_id(db, lead.lead_id) if lead.lead_id else None
    if existing_lead:
        logger.info(f"[{request_id}] MANUAL_LEAD_DUPLICATE_SKIPPED | lead_id={lead.lead_id} | db_id={existing_lead.id}")
        return existing_lead

    try:
        db_lead = crud.create_lead(db, lead)
    except IntegrityError:
        db.rollback()
        existing_lead = crud.get_lead_by_external_id(db, lead.lead_id) if lead.lead_id else None
        if existing_lead:
            logger.info(f"[{request_id}] MANUAL_LEAD_DUPLICATE_RACE_SKIPPED | lead_id={lead.lead_id} | db_id={existing_lead.id}")
            return existing_lead
        raise HTTPException(status_code=409, detail="A lead with this identifier already exists.")

    # Prepare self-service consent capture link (crud.create_lead already persisted any documented consent in lead.data)
    try:
        from app.services.consent_service import ConsentService
        ConsentService.create_consent_capture_link(db, db_lead.id)
    except Exception as consent_err:
        logger.warning(f"[{request_id}] MANUAL_LEAD_CONSENT_INIT_WARN | lead_id={db_lead.id} | error={consent_err}")

    logger.info(f"[{request_id}] LEAD_IMPORTED | lead_id={db_lead.lead_id} | db_id={db_lead.id} | source=manual")

    # Broadcast WebSocket event
    from app.websocket_manager import manager
    await manager.send_new_lead_event({
        "id": db_lead.id,
        "lead_id": db_lead.lead_id,
        "name": db_lead.name,
        "phone": db_lead.phone,
        "email": db_lead.email,
        "source": db_lead.source,
        "source_normalized": db_lead.source_normalized,
        "status": db_lead.status,
    })

    # Also ensure independent WhatsApp eligibility is evaluated via onboarding workflow
    from app.services.onboarding_workflow import OnboardingWorkflow
    from app.services.lead_notification_scheduler import get_lead_notification_scheduler

    OnboardingWorkflow.start_lead_onboarding(
        db,
        db_lead,
        raw_payload=db_lead.data,
        request_id=request_id,
        trigger_source="manual_create",
    )
    try:
        await get_lead_notification_scheduler().dispatch_for_lead_now(db_lead.id)
    except Exception as notif_err:
        logger.warning(f"[{request_id}] MANUAL_LEAD_NOTIF_IMMEDIATE_WARN | lead_id={db_lead.id} | error={notif_err}")

    db.refresh(db_lead)
    return db_lead


@router.get("/{lead_id}", response_model=schemas.LeadResponse)
def get_lead(lead_id: int, db: Session = Depends(get_db)):
    """Get lead by internal database ID."""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


@router.patch("/{lead_id}/status", response_model=schemas.StatusSyncResponse)
async def update_lead_status(
    lead_id: int,
    payload: schemas.LeadStatusUpdate,
    db: Session = Depends(get_db),
):
    """
    PATCH /leads/{lead_id}/status

    Scenario B: Status changed inside Application UI.
    Validates status, updates database, triggers background TeleCRM push,
    updates timeline, and triggers status-driven email automation.
    """
    from app.services.status_automation_engine import StatusAutomationEngine

    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    result = StatusAutomationEngine.process_status_change(
        db,
        lead_id=lead_id,
        new_status=payload.status,
        source="app_ui",
        reason=payload.reason,
    )

    if not result.get("success"):
        raise HTTPException(
            status_code=400,
            detail=result.get("error", "Failed to update lead status"),
        )

    # Broadcast real-time status update to connected frontend clients
    try:
        from app.websocket_manager import manager
        await manager.send_lead_update(lead_id, "status_changed", {
            "lead_id": lead_id,
            "status": payload.status,
            "name": lead.name or lead.phone or "Lead"
        })
    except Exception:
        pass

    return schemas.StatusSyncResponse(**result)


@router.get("/{lead_id}/conversations", response_model=List[schemas.ConversationResponse])
def get_lead_conversations(
    lead_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db)
):
    """Get WhatsApp conversations for a lead (oldest first)."""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    conversations = crud.get_conversations_by_lead(db, lead_id, skip=skip, limit=limit)
    return conversations


@router.get(
    "/{lead_id}/timeline",
    response_model=List[schemas.TimelineItem],
    summary="Lead Communication Timeline",
    description=(
        "Returns a complete, chronologically-sorted communication timeline for a lead. "
        "Merges all outbound communication events (welcome WhatsApp, welcome email, "
        "CRM group notifications) with all inbound/outbound WhatsApp conversations. "
        "Ordered oldest-first so the frontend can render a natural chat-style view."
    ),
)
def get_lead_timeline(
    lead_id: int,
    db: Session = Depends(get_db),
):
    """
    GET /leads/{lead_id}/timeline

    Returns every communication event for a lead in chronological order:
      - WELCOME_WHATSAPP    — one-time greeting WhatsApp to lead's phone
      - WELCOME_EMAIL       — one-time welcome email to lead's email
      - CRM_NOTIFICATION    — notification sent to Crm Testing WhatsApp group
      - INBOUND_WHATSAPP    — customer message received via WhatsApp
      - AI_RESPONSE         — AI-generated reply sent to customer
    """
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    timeline = crud.get_lead_timeline(db, lead_id)
    return timeline


@router.get(
    "/{lead_id}/workflow-status",
    summary="Read-only Onboarding Workflow & Channel Status",
    description=(
        "Returns durable onboarding workflow stage, per-channel timestamps, "
        "attempt counts, provider message IDs, acceptance/delivery status, and follow-ups."
    ),
)
def get_lead_workflow_status(
    lead_id: int,
    db: Session = Depends(get_db),
):
    """GET /leads/{lead_id}/workflow-status (read-only)."""
    from app.services.onboarding_workflow import OnboardingWorkflow
    snapshot = OnboardingWorkflow.get_workflow_status(db, lead_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Lead not found")
    return snapshot


@router.get(
    "/{lead_id}/awareness-status",
    response_model=schemas.AwarenessStatusRow,
    summary="Lead Awareness Email Follow-up Status",
    description=(
        "Returns the full awareness email sequence status for a lead — "
        "current stage, last sent template, reply status, and next scheduled send."
    ),
)
def get_lead_awareness_status(
    lead_id: int,
    db: Session = Depends(get_db),
):
    """GET /leads/{lead_id}/awareness-status"""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    followups = crud.get_awareness_status_for_lead(db, lead_id)
    if not followups:
        return schemas.AwarenessStatusRow(
            lead_id=lead.id,
            lead_name=lead.name,
            lead_email=lead.email,
            lead_status=lead.status,
            current_stage=-1,
            sequence_status="no_sequence",
            stages=[],
        )

    lead.email_followups = followups  # type: ignore[assignment]
    from app.api.awareness import _build_status_row
    return _build_status_row(lead)


@router.post("/{lead_id}/handoff/complete", response_model=schemas.LeadResponse)
def complete_lead_handoff(lead_id: int, db: Session = Depends(get_db)):
    """Complete/Reset human handoff for a lead, resuming AI response."""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
        
    from app.services.handoff_lifecycle import HandoffLifecycle
    import uuid
    HandoffLifecycle.complete(db, lead, f"manual_reset_{uuid.uuid4().hex[:8]}")
    return lead


@router.post("/followups/recover", summary="Safe Serialized Recovery of Failed Follow-ups")
async def trigger_followup_recovery(
    max_items: int = 50,
    pacing_delay_seconds: float = 5.0,
    db: Session = Depends(get_db),
):
    """Safely recovers eligible failed follow-ups one by one with pacing and validation."""
    from app.services.followup_scheduler import FollowupScheduler
    res = await FollowupScheduler.recover_failed_followup_tasks(
        db=db,
        max_items=max_items,
        pacing_delay_seconds=pacing_delay_seconds,
    )
    return res


@router.post("/followups/{schedule_id}/recover", summary="Safe Recovery of a Single Failed Follow-up")
async def trigger_single_followup_recovery(
    schedule_id: int,
    db: Session = Depends(get_db),
):
    """Safely recovers a single failed follow-up task with validation checks."""
    from app.services.followup_scheduler import FollowupScheduler
    res = await FollowupScheduler.recover_single_failed_followup(
        db=db,
        schedule_id=schedule_id,
    )
    return res


@router.post("/{lead_id}/resend-greeting", summary="Manual Resend of Welcome WhatsApp Greeting")
async def resend_lead_greeting(
    lead_id: int,
    db: Session = Depends(get_db),
):
    """
    POST /leads/{lead_id}/resend-greeting

    Manual resend of the Meta WhatsApp welcome greeting (aa_freshlead_welcome_v1).
    - Protected by DBLockManager with lock key 'resend_greeting_{lead_id}' to prevent double-click race conditions.
    - Preserves historical failed event in DB and timeline.
    - Creates a NEW CommunicationEvent and dispatches to Meta Cloud API.
    - Stamps delivery status as 'SENT' (leaves 'DELIVERED' strictly for Meta webhook receipt).
    """
    from app.utils.lock_manager import DBLockManager
    from app.services.failed_message_recovery import recover_failed_greeting

    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    lock_key = f"resend_greeting_{lead_id}"
    lock_acquired = await DBLockManager.acquire_job_lock(
        db=db,
        lock_key=lock_key,
        ttl_seconds=30,
        timeout_seconds=0,
    )
    if not lock_acquired:
        raise HTTPException(
            status_code=409,
            detail="A greeting resend is already in progress for this lead. Please wait.",
        )

    try:
        res = await recover_failed_greeting(lead_id=lead_id, force_manual=True, db=db)
        if not res.get("success"):
            from fastapi.responses import JSONResponse
            if "detail" not in res:
                res["detail"] = res.get("message") or res.get("reason") or res.get("error") or "Failed to resend greeting"
            return JSONResponse(status_code=400, content=res)
        return res
    finally:
        try:
            DBLockManager.release_job_lock(db, lock_key)
        except Exception:
            pass
