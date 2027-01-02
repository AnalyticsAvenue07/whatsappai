from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List, Optional
from app import crud, models, schemas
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

    if lead.lead_id:
        lead.lead_id = lead.lead_id.strip()

    if lead.phone:
        from app.utils.comm_utils import validate_phone_number
        is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
        if not is_valid_phone:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid phone number: {phone_err}. Please provide a valid 10-digit mobile number or standard E.164 number.",
            )
        lead.phone = clean_phone

    if lead.email:
        lead.email = lead.email.strip().lower()

    # Normalize lead source consistently across MANUAL and FACEBOOK entries.
    # Never auto-grant permission from email/phone presence, source label, or absence of opt-out.
    # Reject fabricated or incomplete permission evidence with HTTP 422.
    from app.utils.comm_utils import (
        mask_phone,
        mask_email,
        normalize_lead_source,
        extract_source_and_permission_metadata,
    )
    from app.services.consent_service import ConsentService, resolve_whatsapp_authorization

    raw_data_dict = dict(lead.data) if isinstance(lead.data, dict) else {}
    if not lead.source:
        lead.source = "MANUAL"
    resolved_source_norm = normalize_lead_source(lead.source, raw_data_dict)
    lead.source_normalized = (
        resolved_source_norm
        if resolved_source_norm not in ("UNKNOWN", "OTHER")
        else "MANUAL"
    )

    try:
        validated_perms = {
            "email": ConsentService.validate_explicit_permission_input("email", lead.email_permission),
            "whatsapp": ConsentService.validate_explicit_permission_input("whatsapp", lead.whatsapp_permission),
        }
        ConsentService.reject_unverified_permission_evidence(
            lead.permission_evidence,
            validated_permissions=validated_perms,
            raw_data=raw_data_dict,
        )
    except ValueError as perm_err:
        raise HTTPException(status_code=422, detail=str(perm_err))

    # Build factual normalized permission_evidence reflecting any validated inputs
    evidence_input_data = dict(raw_data_dict)
    if any(v is not None for v in validated_perms.values()):
        consent_block = dict(evidence_input_data.get("consent")) if isinstance(evidence_input_data.get("consent"), dict) else {}
        for ch, p_val in validated_perms.items():
            if p_val is not None:
                consent_block[ch] = {
                    "granted": p_val["granted"],
                    "selection": p_val["selection"],
                    "permission_text": p_val["permission_text"],
                    "source": p_val["source"],
                    "timestamp": p_val["timestamp"],
                    "scope": p_val["scope"],
                    "evidence_ref": p_val["evidence_ref"],
                    "recorded_by": p_val["recorded_by"],
                    **({"evidence_notes": p_val["evidence_notes"]} if p_val.get("evidence_notes") else {}),
                    **({"revoked_at": p_val["revoked_at"]} if p_val.get("revoked_at") else {}),
                }
        evidence_input_data["consent"] = consent_block
        lead.data = evidence_input_data
    src_meta = extract_source_and_permission_metadata(lead.source, evidence_input_data)
    lead.permission_evidence = src_meta.get("permission_evidence")
    logger.info(
        f"[{request_id}] LEAD_RECEIVED | source={lead.source_normalized} | original_source={lead.source} | "
        f"phone={mask_phone(lead.phone)} | email={mask_email(lead.email)}"
    )
    logger.info(f"[{request_id}] LEAD_VALIDATED | lead_id={lead.lead_id} | is_valid=True")
    logger.info(f"[{request_id}] LEAD_CLASSIFIED | lead_id={lead.lead_id} | status={lead.status or 'Fresh Lead'} | historical=False")
    logger.info(f"[{request_id}] LEAD_ELIGIBLE | lead_id={lead.lead_id} | eligible_for_onboarding=True")

    # DB-First: Deduplicate by external lead_id, normalized phone, or email (when phone absent) before inserting
    from sqlalchemy.exc import IntegrityError
    existing_lead = crud.get_lead_by_external_id(db, lead.lead_id) if lead.lead_id else None
    if not existing_lead and lead.phone:
        existing_lead = (
            db.query(models.Lead)
            .filter(
                models.Lead.phone == lead.phone,
                models.Lead.is_duplicate.is_(False),
            )
            .order_by(models.Lead.id.asc())
            .first()
        )
        if existing_lead and getattr(existing_lead, "deleted", False):
            existing_lead = None
    if not existing_lead and not lead.phone and lead.email:
        from sqlalchemy import func
        norm_email = lead.email.strip().lower()
        existing_lead = (
            db.query(models.Lead)
            .filter(
                func.lower(models.Lead.email) == norm_email,
                models.Lead.is_duplicate.is_(False),
            )
            .order_by(models.Lead.id.asc())
            .first()
        )
        if existing_lead and getattr(existing_lead, "deleted", False):
            existing_lead = None
    if existing_lead:
        logger.info(
            f"[{request_id}] MANUAL_LEAD_DUPLICATE_SKIPPED | lead_id={lead.lead_id} | "
            f"existing_db_id={existing_lead.id} | existing_lead_id={existing_lead.lead_id}"
        )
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

    # Resolve genuine existing WhatsApp authorization using the exact same centralized
    # resolver as TeleCRM webhook/sync leads. Only create a self-service consent capture
    # link when authorization is genuinely missing (never for already-authorized or opted-out leads).
    wa_auth_manual = resolve_whatsapp_authorization(
        db,
        db_lead,
        lead_id=db_lead.id,
        raw_payload=db_lead.data if isinstance(db_lead.data, dict) else None,
        sync_persisted_evidence=True,
        request_id=request_id,
    )
    if not wa_auth_manual.allowed and wa_auth_manual.status == "UNAVAILABLE_PENDING_REVIEW":
        try:
            ConsentService.create_consent_capture_link(db, db_lead.id)
        except Exception as consent_err:
            logger.warning(f"[{request_id}] MANUAL_LEAD_CONSENT_INIT_WARN | lead_id={db_lead.id} | error={consent_err}")

    logger.info(f"[{request_id}] LEAD_IMPORTED | lead_id={db_lead.lead_id} | db_id={db_lead.id} | source={db_lead.source_normalized}")

    # Start durable onboarding workflow and immediately attempt internal CRM group notification
    # BEFORE broadcasting NEW_LEAD_RECEIVED so connected UIs immediately see queued/sent states.
    from app.services.onboarding_workflow import OnboardingWorkflow
    from app.services.lead_notification_scheduler import get_lead_notification_scheduler

    onb_res = OnboardingWorkflow.start_lead_onboarding(
        db,
        db_lead,
        raw_payload=db_lead.data,
        request_id=request_id,
        trigger_source="manual_create",
    )
    if onb_res.get("notification_queue_id") is not None:
        try:
            await get_lead_notification_scheduler().dispatch_for_lead_now(db_lead.id)
        except Exception as notif_err:
            logger.warning(f"[{request_id}] MANUAL_LEAD_NOTIF_IMMEDIATE_WARN | lead_id={db_lead.id} | error={notif_err}")

    db.refresh(db_lead)

    # Broadcast WebSocket event with up-to-date workflow & channel statuses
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
        "workflow_stage": db_lead.workflow_stage,
        "email_status": db_lead.email_status,
        "whatsapp_status": db_lead.whatsapp_status,
        "notification_sent": bool(db_lead.notification_sent),
    })

    return db_lead


@router.post("/{lead_id}/permissions", summary="Record Explicit Channel-Specific Permission Evidence")
async def record_lead_permissions(
    lead_id: int,
    payload: schemas.LeadPermissionUpdate,
    db: Session = Depends(get_db),
):
    """
    POST /leads/{lead_id}/permissions

    Record explicit, validated, independent email and/or WhatsApp permission evidence
    for an existing lead. Preserves existing evidence and revocations (older/stale grants
    cannot overwrite a newer revocation). Automatically schedules only validly permitted,
    non-opted-out channels without affecting the other channel.
    """
    import uuid
    import logging
    from datetime import datetime, timezone
    from app.services.consent_service import ConsentService, evaluate_lead_consent
    from app.services.onboarding_workflow import OnboardingWorkflow
    from app.utils.comm_utils import extract_source_and_permission_metadata, validate_email

    perm_logger = logging.getLogger(__name__)
    req_id = f"perm_{uuid.uuid4().hex[:10]}"

    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    if getattr(lead, "historical_import", False):
        raise HTTPException(status_code=400, detail="Historical leads cannot receive manual marketing grants via this endpoint.")

    try:
        validated = {
            "email": ConsentService.validate_explicit_permission_input("email", payload.email_permission),
            "whatsapp": ConsentService.validate_explicit_permission_input("whatsapp", payload.whatsapp_permission),
        }
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err))

    if not any(v is not None for v in validated.values()):
        raise HTTPException(
            status_code=422,
            detail="Provide explicit email_permission and/or whatsapp_permission with complete evidence fields.",
        )

    existing_data = dict(lead.data) if isinstance(lead.data, dict) else {}
    consent_block = dict(existing_data.get("consent")) if isinstance(existing_data.get("consent"), dict) else {}
    recorded_channels = {}
    effective_grants = {}
    preserved_revocations = []
    blocked_by_opt_out = []

    for ch, p_val in validated.items():
        if p_val is None:
            continue
        perm_logger.info(
            f"[{req_id}] PERMISSION_EVIDENCE_RECEIVED | lead_id={lead.id} | channel={ch} | "
            f"requested_grant={p_val['granted']} | source={p_val['source']} | "
            f"evidence_ref={p_val['evidence_ref']} | timestamp={p_val['timestamp']} | "
            f"recorded_by={p_val['recorded_by']}"
        )
        ts_dt = datetime.fromisoformat(p_val["timestamp"])
        rev_dt = datetime.fromisoformat(p_val["revoked_at"]) if p_val.get("revoked_at") else None

        existing_rec = (
            db.query(models.LeadConsentRecord)
            .filter(
                models.LeadConsentRecord.lead_id == lead.id,
                models.LeadConsentRecord.channel == ch,
            )
            .order_by(models.LeadConsentRecord.id.desc())
            .first()
        )
        if existing_rec is not None and (existing_rec.revoked_at is not None or not existing_rec.consent_granted):
            prev_ref = existing_rec.revoked_at or existing_rec.consent_timestamp
            if prev_ref and prev_ref.tzinfo is None:
                prev_ref = prev_ref.replace(tzinfo=timezone.utc)
            if p_val["granted"] and prev_ref is not None and ts_dt <= prev_ref:
                preserved_revocations.append(ch)
                perm_logger.info(
                    f"[{req_id}] PERMISSION_REVOCATION_PRESERVED | lead_id={lead.id} | channel={ch} | "
                    f"incoming_ts={p_val['timestamp']} | preserved_ref={prev_ref.isoformat()}"
                )
                continue

        # Never silently grant over active opt-out flags
        is_ch_opted_out = bool(
            getattr(lead, "opted_out", False)
            or getattr(lead, "marketing_opted_out", False)
            or (ch == "email" and getattr(lead, "email_opted_out", False))
            or (ch == "whatsapp" and getattr(lead, "whatsapp_opted_out", False))
        )
        if p_val["granted"] and is_ch_opted_out:
            blocked_by_opt_out.append(ch)
        effective_grant = bool(p_val["granted"] and not is_ch_opted_out)
        effective_grants[ch] = effective_grant
        effective_rev = rev_dt if not effective_grant else None
        if not effective_grant and effective_rev is None:
            effective_rev = ts_dt

        rec = ConsentService.record_consent(
            db=db,
            lead_id=lead.id,
            channel=ch,
            consent_granted=effective_grant,
            consent_source=p_val["source"],
            consent_timestamp=ts_dt,
            evidence_reference=p_val["evidence_ref"],
            recorded_by=p_val["recorded_by"],
            revoked_at=effective_rev,
            selection=p_val["selection"],
            permission_text=p_val["permission_text"],
            permission_scope=p_val["scope"],
        )
        if not effective_grant:
            ConsentService._suppress_channel_queues(db, lead.id, ch, reason="explicit_permission_denied_or_revoked")
            if not is_ch_opted_out:
                if ch == "email" and str(getattr(lead, "email_status", "") or "").upper() not in ("SENT", "DELIVERED", "READ", "COMPLETED"):
                    lead.email_status = "SUPPRESSED"
                elif ch == "whatsapp" and str(getattr(lead, "whatsapp_status", "") or "").upper() not in ("SENT", "DELIVERED", "READ", "COMPLETED"):
                    lead.whatsapp_status = "SUPPRESSED"
            db.commit()
        recorded_channels[ch] = rec.id
        consent_block[ch] = {
            "granted": effective_grant,
            "selection": p_val["selection"],
            "permission_text": p_val["permission_text"],
            "source": p_val["source"],
            "timestamp": p_val["timestamp"],
            "scope": p_val["scope"],
            "evidence_ref": p_val["evidence_ref"],
            "recorded_by": p_val["recorded_by"],
            **({"evidence_notes": p_val["evidence_notes"]} if p_val.get("evidence_notes") else {}),
            **({"revoked_at": effective_rev.isoformat()} if effective_rev else {}),
        }

    if consent_block:
        existing_data["consent"] = consent_block
        lead.data = existing_data
        meta = extract_source_and_permission_metadata(lead.source, existing_data)
        lead.permission_evidence = meta.get("permission_evidence")
        db.commit()
        db.refresh(lead)

    # Reevaluate eligibility independently for each updated channel
    for ch in recorded_channels:
        eval_res = evaluate_lead_consent(db, lead, ch, lead_id=lead.id)
        perm_logger.info(
            f"[{req_id}] PERMISSION_ELIGIBILITY_REEVALUATED | lead_id={lead.id} | channel={ch} | "
            f"allowed={eval_res.allowed} | status={eval_res.status} | reason={eval_res.reason} | "
            f"blocked_by_opt_out={ch in blocked_by_opt_out}"
        )

    # Automatically schedule any newly granted, eligible channel (respects OUTBOUND_AUTOMATION_ENABLED)
    queued = {"email_scheduled": False, "whatsapp_scheduled": False}
    from app.config import settings
    from app.services.onboarding_workflow import WorkflowStage
    if getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False) and not OnboardingWorkflow.is_closed_or_handoff(lead):
        if "email" in recorded_channels and effective_grants.get("email"):
            if not lead.email or not validate_email(lead.email):
                perm_logger.info(f"[{req_id}] EMAIL_JOB_SKIPPED | lead_id={lead.id} | reason=missing_or_invalid_email")
            elif OnboardingWorkflow._has_existing_email_send_or_queue(db, lead):
                perm_logger.info(f"[{req_id}] EMAIL_JOB_SKIPPED | lead_id={lead.id} | reason=already_sent_or_queued")
            else:
                from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                ep = get_email_pacing_scheduler().enqueue_lead(lead.id, req_id)
                queued["email_scheduled"] = ep is not None and getattr(ep, "status", None) in ("QUEUED", "SCHEDULED", "COMPLETED")
                if queued["email_scheduled"]:
                    lead.email_status = "SCHEDULED"
                    OnboardingWorkflow.transition_stage(
                        db,
                        lead,
                        WorkflowStage.WELCOME_EMAIL_SCHEDULED,
                        commit=False,
                        channel="email",
                        delivery_status="SCHEDULED",
                        request_id=req_id,
                    )
                    db.commit()
                    perm_logger.info(
                        f"[{req_id}] EMAIL_JOB_CREATED | lead_id={lead.id} | channel=email | "
                        f"queue_id={getattr(ep, 'id', None)} | status={getattr(ep, 'status', None)}"
                    )
                else:
                    perm_logger.warning(
                        f"[{req_id}] EMAIL_JOB_SKIPPED | lead_id={lead.id} | reason=enqueue_returned_none_or_inactive"
                    )
        if "whatsapp" in recorded_channels and effective_grants.get("whatsapp"):
            wa_res = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                db, lead, request_id=req_id, trigger_source="explicit_permission_recorded", advance_stage=False
            )
            queued["whatsapp_scheduled"] = bool(wa_res.get("scheduled"))
            if queued["whatsapp_scheduled"]:
                OnboardingWorkflow.transition_stage(
                    db,
                    lead,
                    WorkflowStage.WELCOME_WHATSAPP_SCHEDULED,
                    commit=True,
                    channel="whatsapp",
                    delivery_status="QUEUED",
                    request_id=req_id,
                )
            else:
                perm_logger.info(
                    f"[{req_id}] WA_JOB_SKIPPED | lead_id={lead.id} | reason={wa_res.get('reason')}"
                )
    elif not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        perm_logger.info(
            f"[{req_id}] PERMISSION_DISPATCH_SKIPPED | lead_id={lead.id} | reason=outbound_automation_disabled"
        )
    else:
        perm_logger.info(
            f"[{req_id}] PERMISSION_DISPATCH_SKIPPED | lead_id={lead.id} | reason=closed_or_handoff"
        )

    return {
        "lead_id": lead.id,
        "recorded_channels": recorded_channels,
        "preserved_revocations": preserved_revocations,
        "blocked_by_opt_out": blocked_by_opt_out,
        "queued": queued,
        "consent_summary": ConsentService.get_lead_consent_summary(db, lead),
    }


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
