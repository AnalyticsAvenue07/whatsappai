"""
consent.py — Standalone Self-Service Lead Consent Capture Portal & Admin API.

Provides:
  - GET  /consent/{token}             : HTML consent form with separate unchecked channel checkboxes
  - POST /consent/{token}             : Submit explicit email/whatsapp decisions (CSRF, expiry, replay protected)
  - GET  /consent/revoke/{revoke_tok} : HTML self-service revocation confirmation page
  - POST /consent/revoke/{revoke_tok} : Revoke email, whatsapp, or both channels via revocation token
  - POST /consent/leads/{lead_id}/link   : Admin-authenticated consent link generator
  - POST /consent/leads/{lead_id}/revoke : Admin-authenticated consent revocation
  - GET  /consent/dry-run-report         : Admin-authenticated read-only existing leads eligibility report
"""

from __future__ import annotations

import hmac
import html
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app import crud, models
from app.config import settings
from app.database import get_db
from app.services.consent_service import ConsentService
from app.utils.comm_utils import mask_email, mask_phone, normalize_name, validate_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/consent", tags=["consent"])


def _verify_admin_secret(x_admin_secret: Optional[str]) -> None:
    expected = (getattr(settings, "ADMIN_SECRET", "") or "").strip()
    if not expected or expected == "change-me-admin-secret":
        raise HTTPException(status_code=403, detail="Admin secret is not configured")
    if not x_admin_secret or not hmac.compare_digest(expected, x_admin_secret.strip()):
        raise HTTPException(status_code=401, detail="Unauthorized admin access")


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == 1
    if isinstance(val, str):
        return val.strip().lower() in {"true", "1", "yes", "on", "checked"}
    return False


def _trigger_post_consent_queues(db: Session, lead: Any, res: Dict[str, Any]) -> Dict[str, Any]:
    """
    Queue permitted email and/or Meta WhatsApp welcome communication ONLY when:
      1. OUTBOUND_AUTOMATION_ENABLED is explicitly True
      2. Lead is not a historical import, opted out, deleted, or duplicate
      3. Channel-specific consent was explicitly granted
    Never sends anything when OUTBOUND_AUTOMATION_ENABLED is False.
    """
    queued: Dict[str, Any] = {
        "outbound_enabled": bool(getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)),
        "email_queued": False,
        "whatsapp_queued": False,
    }
    if not queued["outbound_enabled"]:
        return queued
    if not lead or getattr(lead, "historical_import", False) or getattr(lead, "opted_out", False):
        return queued

    req_id = f"consent_portal_{lead.id}"

    if res.get("email_consent") and getattr(lead, "email", None) and validate_email(lead.email):
        if not getattr(lead, "welcome_email_sent", False):
            try:
                from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
                entry = get_email_pacing_scheduler().enqueue_lead(lead.id, req_id)
                queued["email_queued"] = entry is not None and getattr(entry, "status", None) in ("QUEUED", "SCHEDULED", "COMPLETED")
                if queued["email_queued"]:
                    OnboardingWorkflow.transition_stage(
                        db,
                        lead,
                        WorkflowStage.WELCOME_EMAIL_SCHEDULED,
                        commit=True,
                        channel="email",
                        delivery_status=getattr(entry, "status", "SCHEDULED"),
                        request_id=req_id,
                    )
            except Exception as err:
                logger.error(f"CONSENT_PORTAL_EMAIL_ENQUEUE_ERR | lead_id={lead.id} | err={err}")

    if res.get("whatsapp_consent") and getattr(lead, "phone", None):
        if not getattr(lead, "welcome_whatsapp_sent", False):
            try:
                from app.utils.comm_utils import validate_phone_number
                from app.services.meta_template_registry import MetaTemplateRegistry
                from app.services.outbound_queue import QueuePriority, get_outbound_queue

                phone_ok, clean_phone, phone_err = validate_phone_number(lead.phone)
                if not phone_ok:
                    logger.warning(f"CONSENT_PORTAL_WA_INVALID_PHONE | lead_id={lead.id} | reason={phone_err}")
                    lead.whatsapp_status = "SUPPRESSED"
                    db.commit()
                    return queued

                tmpl_name = (
                    getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
                    or "aa_freshlead_welcome_v1"
                ).strip()
                spec, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
                ok, reason = MetaTemplateRegistry.validate_preflight(
                    template_name=tmpl_name,
                    language_code=spec.language,
                    params=tmpl_params,
                    stage=spec.stage,
                    lead_id=lead.id,
                    request_id=req_id,
                )
                if ok:
                    corr_id = f"consent_welcome_{lead.id}"
                    wa_ev = (
                        db.query(models.CommunicationEvent)
                        .filter(
                            models.CommunicationEvent.lead_id == lead.id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE"]),
                            models.CommunicationEvent.delivery_status.in_(["QUEUED", "PROCESSING", "SENT", "DELIVERED", "READ"]),
                        )
                        .first()
                    )
                    if wa_ev is None:
                        import time as _time
                        prior_v1 = (
                            db.query(models.CommunicationEvent.id)
                            .filter(
                                models.CommunicationEvent.lead_id == lead.id,
                                models.CommunicationEvent.channel == "whatsapp",
                                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                                models.CommunicationEvent.message_version == "1.0",
                            )
                            .first()
                        )
                        wa_msg_ver = f"consent_{int(_time.time())}" if prior_v1 is not None else "1.0"
                        wa_ev = crud.create_initial_communication_event(
                            db,
                            lead_id=lead.id,
                            channel="whatsapp",
                            message_type="WELCOME_WHATSAPP",
                            recipient=clean_phone,
                            message=f"Template [{tmpl_name}]: {', '.join(str(p) for p in tmpl_params)}",
                            delivery_status="QUEUED",
                            template_name=tmpl_name,
                            template_params=tmpl_params,
                            message_version=wa_msg_ver,
                            priority=1,
                            queue_lane="CUSTOMER_WHATSAPP_META",
                        )
                        lead.whatsapp_status = "QUEUED"
                        db.commit()
                    payload = {
                        "lead_id": lead.id,
                        "event_id": wa_ev.id if wa_ev else None,
                        "phone": clean_phone,
                        "recipient": clean_phone,
                        "name": lead.name,
                        "message_type": "template",
                        "original_message_type": "WELCOME_WHATSAPP",
                        "welcome_whatsapp": True,
                        "template_name": tmpl_name,
                        "template_params": tmpl_params,
                        "language_code": spec.language,
                        "queue_lane": "CUSTOMER_WHATSAPP_META",
                        "correlation_id": corr_id,
                        "idempotency_key": f"whatsapp:{lead.id}:greeting:{corr_id}",
                    }
                    queued["whatsapp_queued"] = bool(
                        get_outbound_queue().push(
                            "whatsapp", payload, corr_id, priority=QueuePriority.WELCOME_WHATSAPP
                        )
                    )
                    if queued["whatsapp_queued"]:
                        from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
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
                    logger.warning(f"CONSENT_PORTAL_WA_PREFLIGHT_FAILED | lead_id={lead.id} | reason={reason}")
            except Exception as err:
                logger.error(f"CONSENT_PORTAL_WA_ENQUEUE_ERR | lead_id={lead.id} | err={err}")

    return queued


def _render_portal_html(
    *,
    title: str,
    body_html: str,
) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — Analytics Avenue</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #f4f6f9; color: #1f2937; margin: 0; padding: 24px; }}
    .card {{ max-width: 600px; margin: 32px auto; background: #ffffff; border-radius: 12px; padding: 32px; box-shadow: 0 4px 20px rgba(0,0,0,0.08); }}
    h1 {{ font-size: 22px; margin-top: 0; color: #0f172a; }}
    .notice {{ background: #f8fafc; border-left: 4px solid #2563eb; padding: 14px 16px; border-radius: 6px; font-size: 14px; line-height: 1.5; margin: 18px 0; }}
    .channel-box {{ border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px 16px; margin-bottom: 12px; display: flex; gap: 12px; align-items: flex-start; cursor: pointer; }}
    .channel-box input {{ margin-top: 4px; width: 18px; height: 18px; }}
    .btn {{ background: #1d4ed8; color: #ffffff; border: 0; padding: 12px 20px; border-radius: 8px; font-size: 15px; font-weight: 600; cursor: pointer; width: 100%; margin-top: 12px; }}
    .btn-secondary {{ background: #dc2626; color: #ffffff; border: 0; padding: 10px 16px; border-radius: 8px; font-size: 14px; cursor: pointer; }}
    .muted {{ color: #64748b; font-size: 13px; }}
  </style>
</head>
<body>
  <div class="card">
    {body_html}
  </div>
</body>
</html>"""


@router.get("/leads/{lead_id}/status")
async def get_lead_consent_status(
    lead_id: int,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Read-only per-channel consent summary for a lead (never exposes secrets or tokens)."""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return ConsentService.get_lead_consent_summary(db, lead)


@router.post("/leads/{lead_id}/link")
async def create_lead_consent_link(
    lead_id: int,
    ttl_hours: Optional[int] = None,
    x_admin_secret: Optional[str] = Header(default=None, alias="X-Admin-Secret"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _verify_admin_secret(x_admin_secret)
    try:
        link_info = ConsentService.create_consent_capture_link(
            db, lead_id, ttl_hours=ttl_hours, write_audit_log=True
        )
        return {
            "lead_id": link_info["lead_id"],
            "token_id": link_info["token_id"],
            "url": link_info["url"],
            "path": link_info["path"],
            "expires_at": link_info["expires_at"],
            "purpose_version": link_info["purpose_version"],
        }
    except ValueError as err:
        raise HTTPException(status_code=404, detail=str(err))


@router.post("/leads/{lead_id}/revoke")
async def admin_revoke_lead_consent(
    lead_id: int,
    channel: Optional[str] = None,
    reason: str = "admin_revocation",
    x_admin_secret: Optional[str] = Header(default=None, alias="X-Admin-Secret"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _verify_admin_secret(x_admin_secret)
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return ConsentService.revoke_consent(db, lead_id, channel=channel, reason=reason, suppress_pending_queues=True)


@router.get("/dry-run-report")
async def get_existing_leads_dry_run_report(
    x_admin_secret: Optional[str] = Header(default=None, alias="X-Admin-Secret"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _verify_admin_secret(x_admin_secret)
    return ConsentService.evaluate_existing_leads_dry_run(db)


@router.get("/revoke/{revoke_token}")
async def get_revoke_consent_page(
    revoke_token: str,
    channel: Optional[str] = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    res = ConsentService.revoke_by_token(db, revoke_token, channel=channel)
    if not res["revoked"]:
        return HTMLResponse(
            status_code=403,
            content=_render_portal_html(
                title="Invalid Revocation Link",
                body_html="<h1>Invalid Revocation Link</h1><p>This consent revocation link is invalid or unrecognized.</p>",
            ),
        )
    return HTMLResponse(
        status_code=200,
        content=_render_portal_html(
            title="Consent Revoked",
            body_html=(
                "<h1>Communication Preferences Updated</h1>"
                "<p>Your Analytics Avenue communication consent has been revoked as requested, "
                "and any pending automated messages for the selected channel(s) have been stopped.</p>"
                f"<p class='muted'>Channel scope: {html.escape(str(res['channel']))}</p>"
            ),
        ),
    )


@router.post("/revoke/{revoke_token}")
async def post_revoke_consent(
    revoke_token: str,
    request: Request,
    channel: Optional[str] = None,
    db: Session = Depends(get_db),
) -> Any:
    chosen_channel = channel
    if chosen_channel is None:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                body = await request.json()
                chosen_channel = body.get("channel")
            except Exception:
                pass
        elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            chosen_channel = form.get("channel")

    res = ConsentService.revoke_by_token(db, revoke_token, channel=chosen_channel)
    if not res["revoked"]:
        raise HTTPException(status_code=403, detail=res["reason"])
    return res


@router.get("/{token}")
async def get_consent_capture_page(
    token: str,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    check = ConsentService.verify_consent_capture_token(db, token)
    status = check["status"]

    if status == "expired":
        return HTMLResponse(
            status_code=410,
            content=_render_portal_html(
                title="Consent Link Expired",
                body_html="<h1>Consent Link Expired</h1><p>This consent link has expired. Please request a fresh link from Analytics Avenue.</p>",
            ),
        )
    if status == "consumed":
        return HTMLResponse(
            status_code=200,
            content=_render_portal_html(
                title="Preferences Already Recorded",
                body_html="<h1>Preferences Already Recorded</h1><p>Thank you. Your communication preferences for Analytics Avenue were already submitted using this link.</p>",
            ),
        )
    if not check["valid"]:
        return HTMLResponse(
            status_code=403,
            content=_render_portal_html(
                title="Invalid Consent Link",
                body_html="<h1>Invalid Consent Link</h1><p>This consent link is invalid, forged, or unavailable.</p>",
            ),
        )

    lead = check["lead"]
    csrf_token = html.escape(check["csrf_token"])
    safe_token = html.escape(token)
    display_name = html.escape(normalize_name(getattr(lead, "name", "") or "") or "Candidate")
    email_hint = html.escape(mask_email(lead.email)) if getattr(lead, "email", None) else "No email on file"
    phone_hint = html.escape(mask_phone(lead.phone)) if getattr(lead, "phone", None) else "No phone on file"

    body = f"""
    <h1>Analytics Avenue Communication Preferences</h1>
    <p>Hello <strong>{display_name}</strong>,</p>
    <div class="notice">
      <strong>Consent Disclosure — Analytics Avenue:</strong><br/>
      Select which channels Analytics Avenue may use to contact you regarding Data Engineering,
      Data Analytics, and Generative AI program details, career consultations, and onboarding updates.
      Both options start unchecked by default. You may decline either or both, and you may revoke consent at any time.
    </div>
    <form method="post" action="/api/consent/{safe_token}">
      <input type="hidden" name="csrf_token" value="{csrf_token}" />
      <label class="channel-box">
        <input type="checkbox" name="email_consent" value="true" />
        <div>
          <strong>Email Updates ({email_hint})</strong><br/>
          <span class="muted">I explicitly consent to receive program information, consultation details, and follow-up emails from Analytics Avenue.</span>
        </div>
      </label>
      <label class="channel-box">
        <input type="checkbox" name="whatsapp_consent" value="true" />
        <div>
          <strong>WhatsApp Messages ({phone_hint})</strong><br/>
          <span class="muted">I explicitly consent to receive WhatsApp program messages and consultation notifications from Analytics Avenue.</span>
        </div>
      </label>
      <button type="submit" class="btn">Save Communication Preferences</button>
    </form>
    """
    return HTMLResponse(
        status_code=200,
        content=_render_portal_html(title="Communication Preferences", body_html=body),
    )


@router.post("/{token}")
async def submit_consent_capture(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
) -> Any:
    content_type = request.headers.get("content-type", "")
    is_json_req = "application/json" in content_type

    email_consent = False
    whatsapp_consent = False
    csrf_token: Optional[str] = None

    if is_json_req:
        try:
            data = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON payload")
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        email_consent = _parse_bool_flag(data.get("email_consent"))
        whatsapp_consent = _parse_bool_flag(data.get("whatsapp_consent"))
        csrf_token = data.get("csrf_token") or request.headers.get("x-csrf-token")
        require_csrf = csrf_token is not None
    else:
        form = await request.form()
        email_consent = _parse_bool_flag(form.get("email_consent"))
        whatsapp_consent = _parse_bool_flag(form.get("whatsapp_consent"))
        csrf_val = form.get("csrf_token")
        csrf_token = str(csrf_val) if csrf_val is not None else None
        require_csrf = True

    client_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")

    res = ConsentService.submit_consent_portal_decision(
        db,
        token,
        email_consent=email_consent,
        whatsapp_consent=whatsapp_consent,
        csrf_token=csrf_token,
        require_csrf=require_csrf,
        ip_address=client_ip,
        user_agent=user_agent,
    )

    if not res["accepted"]:
        status_map = {
            "expired": 410,
            "consumed": 409,
            "forbidden": 403,
            "revoked": 403,
            "invalid": 403,
        }
        code = status_map.get(res["status"], 400)
        if is_json_req:
            return JSONResponse(status_code=code, content=res)
        return HTMLResponse(
            status_code=code,
            content=_render_portal_html(
                title="Consent Submission Rejected",
                body_html=f"<h1>Unable to Record Consent</h1><p>{html.escape(res['reason'])}</p>",
            ),
        )

    lead = crud.get_lead(db, res["lead_id"])
    queue_summary = _trigger_post_consent_queues(db, lead, res)
    payload_out = {**res, "queue_summary": queue_summary}

    if is_json_req:
        return JSONResponse(status_code=200, content=payload_out)

    revoke_url = html.escape(res["revoke_path"])
    return HTMLResponse(
        status_code=200,
        content=_render_portal_html(
            title="Consent Preferences Saved",
            body_html=(
                "<h1>Preferences Saved</h1>"
                f"<p>Email updates consented: <strong>{'Yes' if res['email_consent'] else 'No'}</strong><br/>"
                f"WhatsApp updates consented: <strong>{'Yes' if res['whatsapp_consent'] else 'No'}</strong></p>"
                f"<p class='muted'>Timestamp: {html.escape(res['consent_timestamp'])}<br/>"
                f"Evidence ref: {html.escape(res['evidence_reference'])}</p>"
                f"<p><a href='{revoke_url}'>Revoke consent at any time</a></p>"
            ),
        ),
    )
