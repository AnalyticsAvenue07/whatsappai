from __future__ import annotations

import json
import logging
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session

from app import crud, schemas
from app.database import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/awareness", tags=["awareness"])


def _build_status_row(lead) -> schemas.AwarenessStatusRow:
    """Build an AwarenessStatusRow from a Lead with loaded email_followups."""
    stages = sorted(lead.email_followups, key=lambda r: r.stage)

    if not stages:
        return schemas.AwarenessStatusRow(
            lead_id=lead.id,
            lead_name=lead.name,
            lead_email=lead.email,
            lead_status=lead.status,
            current_stage=-1,
            sequence_status="no_sequence",
            stages=[],
        )

    # Determine current (last sent) stage
    sent_stages   = [s for s in stages if s.status in ("sent", "closed_no_response")]
    pending_stages = [s for s in stages if s.status == "pending"]
    replied_stages = [s for s in stages if s.replied]

    current_stage      = sent_stages[-1].stage   if sent_stages   else -1
    last_sent_template = sent_stages[-1].template_name if sent_stages else None
    last_sent_at       = sent_stages[-1].sent_at       if sent_stages else None
    replied            = bool(replied_stages)
    replied_at         = replied_stages[0].replied_at  if replied_stages else None

    next_pending       = pending_stages[0] if pending_stages else None

    # Determine overall sequence status
    if any(s.status == "closed_no_response" for s in stages):
        seq_status = "closed_no_response"
    elif replied:
        seq_status = "replied"
    elif sent_stages and pending_stages:
        seq_status = "active"
    elif not sent_stages:
        seq_status = "pending"
    else:
        seq_status = "completed"

    return schemas.AwarenessStatusRow(
        lead_id=lead.id,
        lead_name=lead.name,
        lead_email=lead.email,
        lead_status=lead.status,
        current_stage=current_stage,
        last_sent_template=last_sent_template,
        last_sent_at=last_sent_at,
        replied=replied,
        replied_at=replied_at,
        next_scheduled_template=next_pending.template_name if next_pending else None,
        next_scheduled_at=next_pending.scheduled_at        if next_pending else None,
        sequence_status=seq_status,
        stages=[
            schemas.LeadEmailFollowupResponse(
                id=s.id,
                lead_id=s.lead_id,
                stage=s.stage,
                template_name=s.template_name,
                scheduled_at=s.scheduled_at,
                sent_at=s.sent_at,
                replied=s.replied,
                replied_at=s.replied_at,
                status=s.status,
                created_at=s.created_at,
            )
            for s in stages
        ],
    )


@router.get(
    "/status",
    response_model=List[schemas.AwarenessStatusRow],
    summary="Awareness Follow-up Status — All Leads",
    description=(
        "Returns a paginated list of all leads that have an awareness email "
        "follow-up sequence, with their current stage, last sent template, "
        "reply status, and next scheduled send time."
    ),
)
def get_awareness_status(
    skip:  int = Query(0,   ge=0),
    limit: int = Query(100, ge=1, le=10000),
    db: Session = Depends(get_db),
) -> List[schemas.AwarenessStatusRow]:
    """GET /awareness/status — admin dashboard table."""
    start_time = time.time()
    logger.info("AWARENESS_API_REQUEST | method=GET | path=/awareness/status")
    try:
        logger.info(f"AWARENESS_QUERY | skip={skip} | limit={limit}")
        leads = crud.get_all_awareness_status(db, skip=skip, limit=limit)
        rows_returned = len(leads)

        from sqlalchemy import func
        from app.models import Lead, LeadEmailFollowup
        rows_found = (
            db.query(func.count(func.distinct(Lead.id)))
            .join(LeadEmailFollowup, Lead.id == LeadEmailFollowup.lead_id)
            .scalar()
        ) or 0

        rows_dto = [_build_status_row(lead) for lead in leads]
        json_data = jsonable_encoder(rows_dto)
        serialized_size = len(json.dumps(json_data))

        latency = (time.time() - start_time) * 1000.0
        logger.info(
            f"AWARENESS_API_SUCCESS | status=200 | "
            f"rows_found={rows_found} | rows_returned={rows_returned} | "
            f"json_response_size={serialized_size} | latency={latency:.2f}ms"
        )
        return rows_dto
    except Exception as exc:
        latency = (time.time() - start_time) * 1000.0
        logger.error(
            f"AWARENESS_API_FAILURE | status=500 | "
            f"error={exc!r} | latency={latency:.2f}ms"
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get(
    "/status/{lead_id}",
    response_model=schemas.AwarenessStatusRow,
    summary="Awareness Follow-up Status — Single Lead",
)
def get_awareness_status_for_lead(
    lead_id: int,
    db: Session = Depends(get_db),
) -> schemas.AwarenessStatusRow:
    """GET /awareness/status/{lead_id} — detail view for one lead."""
    start_time = time.time()
    logger.info(f"AWARENESS_API_REQUEST | method=GET | path=/awareness/status/{lead_id}")
    try:
        lead = crud.get_lead(db, lead_id)
        if not lead:
            latency = (time.time() - start_time) * 1000.0
            logger.warning(
                f"AWARENESS_API_NOT_FOUND | status=404 | lead_id={lead_id} | "
                f"latency={latency:.2f}ms"
            )
            raise HTTPException(status_code=404, detail="Lead not found")

        followups = crud.get_awareness_status_for_lead(db, lead_id)
        if not followups:
            dto = schemas.AwarenessStatusRow(
                lead_id=lead.id,
                lead_name=lead.name,
                lead_email=lead.email,
                lead_status=lead.status,
                current_stage=-1,
                sequence_status="no_sequence",
                stages=[],
            )
        else:
            lead.email_followups = followups  # type: ignore[assignment]
            dto = _build_status_row(lead)

        json_data = jsonable_encoder(dto)
        serialized_size = len(json.dumps(json_data))
        latency = (time.time() - start_time) * 1000.0
        logger.info(
            f"AWARENESS_API_SUCCESS | status=200 | lead_id={lead_id} | "
            f"json_response_size={serialized_size} | latency={latency:.2f}ms"
        )
        return dto
    except HTTPException:
        raise
    except Exception as exc:
        latency = (time.time() - start_time) * 1000.0
        logger.error(
            f"AWARENESS_API_FAILURE | status=500 | lead_id={lead_id} | "
            f"error={exc!r} | latency={latency:.2f}ms"
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get(
    "/scheduler-stats",
    summary="Awareness Scheduler Health",
    tags=["awareness", "health"],
)
def get_awareness_scheduler_stats():
    """GET /awareness/scheduler-stats — returns scheduler runtime metrics."""
    start_time = time.time()
    logger.info("AWARENESS_API_REQUEST | method=GET | path=/awareness/scheduler-stats")
    try:
        from app.services.awareness_email_scheduler import get_awareness_scheduler
        stats = get_awareness_scheduler().get_stats()
        json_data = jsonable_encoder(stats)
        serialized_size = len(json.dumps(json_data))
        latency = (time.time() - start_time) * 1000.0
        logger.info(
            f"AWARENESS_API_SUCCESS | status=200 | "
            f"json_response_size={serialized_size} | latency={latency:.2f}ms"
        )
        return stats
    except Exception as exc:
        latency = (time.time() - start_time) * 1000.0
        logger.error(
            f"AWARENESS_API_FAILURE | status=500 | "
            f"error={exc!r} | latency={latency:.2f}ms"
        )
        raise HTTPException(status_code=500, detail=str(exc))


@router.post(
    "/trigger-cycle",
    summary="Manually Trigger Awareness Scheduler Cycle (Admin/Debug)",
    tags=["awareness"],
)
async def trigger_awareness_cycle():
    """
    POST /awareness/trigger-cycle
    """
    start_time = time.time()
    logger.info("AWARENESS_API_REQUEST | method=POST | path=/awareness/trigger-cycle")
    try:
        from app.services.awareness_email_scheduler import get_awareness_scheduler
        scheduler = get_awareness_scheduler()
        await scheduler._run_cycle()
        dto = {"status": "ok", "message": "Awareness scheduler cycle triggered"}
        json_data = jsonable_encoder(dto)
        serialized_size = len(json.dumps(json_data))
        latency = (time.time() - start_time) * 1000.0
        logger.info(
            f"AWARENESS_API_SUCCESS | status=200 | "
            f"json_response_size={serialized_size} | latency={latency:.2f}ms"
        )
        return dto
    except Exception as exc:
        latency = (time.time() - start_time) * 1000.0
        logger.error(
            f"AWARENESS_API_FAILURE | status=500 | "
            f"error={exc!r} | latency={latency:.2f}ms"
        )
        raise HTTPException(status_code=500, detail=str(exc))


@router.post(
    "/seed-all",
    summary="Auto-seed missing awareness sequences for all eligible leads (Admin/Debug)",
    tags=["awareness"],
)
def seed_all_awareness_sequences(db: Session = Depends(get_db)):
    """
    POST /awareness/seed-all
    Scans all live leads in the database and creates 5-stage awareness follow-up
    sequences for any leads with valid email addresses that do not already have one.
    """
    start_time = time.time()
    logger.info("AWARENESS_API_REQUEST | method=POST | path=/awareness/seed-all")
    try:
        from app.config import settings
        seeded_count = crud.auto_seed_missing_awareness_sequences(
            db,
            window_start_hour=settings.AWARENESS_SEND_WINDOW_START_HOUR,
            window_end_hour=settings.AWARENESS_SEND_WINDOW_END_HOUR,
        )
        dto = {
            "status": "ok",
            "message": f"Awareness sequences auto-seeded for {seeded_count} lead(s)",
            "seeded_count": seeded_count,
        }
        latency = (time.time() - start_time) * 1000.0
        logger.info(
            f"AWARENESS_API_SUCCESS | status=200 | path=/awareness/seed-all | "
            f"seeded_count={seeded_count} | latency={latency:.2f}ms"
        )
        return dto
    except Exception as exc:
        latency = (time.time() - start_time) * 1000.0
        logger.error(
            f"AWARENESS_API_FAILURE | status=500 | path=/awareness/seed-all | "
            f"error={exc!r} | latency={latency:.2f}ms"
        )
        raise HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/preview",
    summary="Preview compiled email templates (Admin/Debug)",
    tags=["awareness"],
)
def preview_email_template(
    template_type: str = Query("awareness", description="awareness, consideration, discussion, purchase, or welcome"),
    stage: int = Query(0, ge=0, le=4, description="Used for awareness (0-4), consideration (1-4), discussion (1-4), and purchase (1-4) templates"),
    lead_name: str = Query("Rahul Sharma"),
    email: str = Query("rahul.sharma@example.com"),
    source: str = Query("Website"),
    send_date: str = Query("11 July 2026"),
):
    """
    GET /awareness/preview — returns rendered HTML and plain text for the given template type/stage.
    """
    start_time = time.time()
    logger.info(f"AWARENESS_API_REQUEST | method=GET | path=/awareness/preview | type={template_type} | stage={stage}")
    try:
        t_type = template_type.lower().strip()
        if t_type == "welcome":
            from app.services.email_renderer import render_welcome_email_content
            subject, plain_text, html_content = render_welcome_email_content(
                lead_name=lead_name,
                email=email,
                source=source,
                created_date=send_date,
            )
            out_stage = None
        elif t_type in ("consideration", "presentation_scheduled"):
            from app.services.email_renderer import render_consideration_email
            eff_stage = stage if stage in (1, 2, 3, 4) else 1
            subject, plain_text, html_content = render_consideration_email(
                stage=eff_stage,
                lead_name=lead_name,
                send_date=send_date,
            )
            out_stage = eff_stage
        elif t_type in ("discussion", "presentation_done"):
            from app.services.email_renderer import render_discussion_email
            eff_stage = stage if stage in (1, 2, 3, 4) else 1
            subject, plain_text, html_content = render_discussion_email(
                stage=eff_stage,
                lead_name=lead_name,
                send_date=send_date,
            )
            out_stage = eff_stage
        elif t_type in ("purchase", "fee_pending"):
            from app.services.email_renderer import render_purchase_email
            eff_stage = stage if stage in (1, 2, 3, 4) else 1
            subject, plain_text, html_content = render_purchase_email(
                stage=eff_stage,
                lead_name=lead_name,
                send_date=send_date,
            )
            out_stage = eff_stage
        elif t_type in ("won", "call_not_picked", "call not picked", "payment_received", "payment received", "not_interested", "not interested", "lost"):
            from app.services.email_renderer import render_status_email
            subject, plain_text, html_content = render_status_email(
                status_key=t_type,
                lead_name=lead_name,
            )
            out_stage = None
        else:
            from app.services.email_renderer import render_awareness_email
            subject, plain_text, html_content = render_awareness_email(
                stage=stage,
                lead_name=lead_name,
                send_date=send_date,
            )
            out_stage = stage
            
        dto = {
            "template_type": template_type,
            "stage": out_stage,
            "subject": subject,
            "plain_text": plain_text,
            "html": html_content,
        }
        latency = (time.time() - start_time) * 1000.0
        logger.info(f"AWARENESS_API_SUCCESS | status=200 | type={template_type} | latency={latency:.2f}ms")
        return dto
    except Exception as exc:
        latency = (time.time() - start_time) * 1000.0
        logger.error(f"AWARENESS_API_FAILURE | status=400 | error={exc!r} | latency={latency:.2f}ms")
        raise HTTPException(status_code=400, detail=str(exc))

