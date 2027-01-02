from sqlalchemy.orm import Session
from sqlalchemy import func, or_, and_
from app import models, schemas
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple, Dict, Any
import logging

logger = logging.getLogger(__name__)


def create_lead(db: Session, lead: schemas.LeadCreate):
    from app.utils.comm_utils import normalize_phone, extract_source_and_permission_metadata
    from app.services.consent_service import ConsentService
    lead_dict = lead.dict()
    raw_email_perm = lead_dict.pop("email_permission", None)
    raw_wa_perm = lead_dict.pop("whatsapp_permission", None)

    validated_perms: Dict[str, Optional[Dict[str, Any]]] = {
        "email": ConsentService.validate_explicit_permission_input("email", raw_email_perm),
        "whatsapp": ConsentService.validate_explicit_permission_input("whatsapp", raw_wa_perm),
    }

    data_payload = dict(lead_dict.get("data")) if isinstance(lead_dict.get("data"), dict) else {}
    if any(v is not None for v in validated_perms.values()):
        consent_block = dict(data_payload.get("consent")) if isinstance(data_payload.get("consent"), dict) else {}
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
        data_payload["consent"] = consent_block
        lead_dict["data"] = data_payload

    ConsentService.reject_unverified_permission_evidence(
        lead_dict.get("permission_evidence"),
        validated_permissions=validated_perms,
        raw_data=data_payload,
    )

    now = datetime.now(timezone.utc)
    if not lead_dict.get("first_seen_at"):
        lead_dict["first_seen_at"] = now
    if not lead_dict.get("last_seen_at"):
        lead_dict["last_seen_at"] = now
    if lead_dict.get("phone"):
        lead_dict["phone"] = normalize_phone(lead_dict["phone"])
    if not lead_dict.get("email_status"):
        lead_dict["email_status"] = "NOT_CREATED"
    if not lead_dict.get("whatsapp_status"):
        lead_dict["whatsapp_status"] = "NOT_CREATED"
    src_meta = extract_source_and_permission_metadata(
        lead_dict.get("source"),
        data_payload,
    )
    if not lead_dict.get("source_normalized"):
        lead_dict["source_normalized"] = src_meta.get("source_normalized") or "UNKNOWN"
    if not lead_dict.get("fb_campaign_id") and src_meta.get("fb_campaign_id"):
        lead_dict["fb_campaign_id"] = src_meta["fb_campaign_id"]
    if not lead_dict.get("fb_ad_id") and src_meta.get("fb_ad_id"):
        lead_dict["fb_ad_id"] = src_meta["fb_ad_id"]
    if not lead_dict.get("fb_form_id") and src_meta.get("fb_form_id"):
        lead_dict["fb_form_id"] = src_meta["fb_form_id"]
    if not lead_dict.get("source_timestamp") and src_meta.get("source_timestamp"):
        try:
            lead_dict["source_timestamp"] = datetime.fromisoformat(str(src_meta["source_timestamp"]).replace("Z", "+00:00"))
        except Exception:
            pass
    if any(v is not None for v in validated_perms.values()) or not lead_dict.get("permission_evidence"):
        lead_dict["permission_evidence"] = src_meta.get("permission_evidence")
    db_lead = models.Lead(**lead_dict)
    db.add(db_lead)
    db.commit()
    db.refresh(db_lead)

    if not getattr(db_lead, "historical_import", False):
        if any(v is not None for v in validated_perms.values()):
            for ch, p_val in validated_perms.items():
                if p_val is not None:
                    ConsentService.record_consent(
                        db=db,
                        lead_id=db_lead.id,
                        channel=ch,
                        consent_granted=p_val["granted"],
                        consent_source=p_val["source"],
                        consent_timestamp=datetime.fromisoformat(p_val["timestamp"]),
                        evidence_reference=p_val["evidence_ref"],
                        recorded_by=p_val["recorded_by"],
                        revoked_at=datetime.fromisoformat(p_val["revoked_at"]) if p_val.get("revoked_at") else None,
                        selection=p_val["selection"],
                        permission_text=p_val["permission_text"],
                        permission_scope=p_val["scope"],
                    )
        if isinstance(getattr(db_lead, "data", None), dict):
            ConsentService.sync_explicit_consent_from_payload(db, db_lead, db_lead.data)
        create_initial_communication_events_transaction(db, db_lead.id)
        db.refresh(db_lead)


    return db_lead


def create_historical_lead(db: Session, lead: schemas.LeadCreate):
    """
    Create a lead imported during Initial TeleCRM Sync.
    Sets historical_import=True and communication_pending=False to bypass automated greetings.
    """
    from app.utils.comm_utils import normalize_phone, extract_source_and_permission_metadata
    lead_dict = lead.dict()
    lead_dict.pop("email_permission", None)
    lead_dict.pop("whatsapp_permission", None)
    now = datetime.now(timezone.utc)
    if not lead_dict.get("first_seen_at"):
        lead_dict["first_seen_at"] = now
    if not lead_dict.get("last_seen_at"):
        lead_dict["last_seen_at"] = now
    if lead_dict.get("phone"):
        lead_dict["phone"] = normalize_phone(lead_dict["phone"])
    src_meta = extract_source_and_permission_metadata(
        lead_dict.get("source"),
        lead_dict.get("data") if isinstance(lead_dict.get("data"), dict) else {},
    )
    if not lead_dict.get("source_normalized"):
        lead_dict["source_normalized"] = src_meta.get("source_normalized") or "UNKNOWN"
    if not lead_dict.get("fb_campaign_id") and src_meta.get("fb_campaign_id"):
        lead_dict["fb_campaign_id"] = src_meta["fb_campaign_id"]
    if not lead_dict.get("fb_ad_id") and src_meta.get("fb_ad_id"):
        lead_dict["fb_ad_id"] = src_meta["fb_ad_id"]
    if not lead_dict.get("fb_form_id") and src_meta.get("fb_form_id"):
        lead_dict["fb_form_id"] = src_meta["fb_form_id"]
    if not lead_dict.get("source_timestamp") and src_meta.get("source_timestamp"):
        try:
            lead_dict["source_timestamp"] = datetime.fromisoformat(str(src_meta["source_timestamp"]).replace("Z", "+00:00"))
        except Exception:
            pass
    if not lead_dict.get("permission_evidence"):
        lead_dict["permission_evidence"] = src_meta.get("permission_evidence")
    lead_dict["historical_import"] = True
    lead_dict["communication_pending"] = False
    db_lead = models.Lead(**lead_dict)
    db.add(db_lead)
    db.commit()
    db.refresh(db_lead)
    return db_lead





def get_lead(db: Session, lead_id: int):
    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
    if lead:
        lead.outreach_status = get_lead_authoritative_outreach_status(db, lead.id)
    return lead


def get_lead_by_external_id(db: Session, external_id: str):
    lead = db.query(models.Lead).filter(models.Lead.lead_id == external_id).first()
    if lead:
        lead.outreach_status = get_lead_authoritative_outreach_status(db, lead.id)
    return lead


def get_leads_count(
    db: Session,
    status: Optional[str] = None,
    search: Optional[str] = None,
) -> int:
    """Return total count of leads matching optional status and search filters."""
    query = db.query(models.Lead)
    if status and status.upper() != "ALL":
        query = query.filter(func.lower(models.Lead.status) == status.lower())
    if search:
        s = f"%{search.strip().lower()}%"
        query = query.filter(
            or_(
                func.lower(models.Lead.name).ilike(s),
                func.lower(models.Lead.phone).ilike(s),
                func.lower(models.Lead.email).ilike(s),
                models.Lead.lead_id.ilike(s),
            )
        )
    return query.count()


def attach_outreach_statuses_batch(db: Session, leads: List[models.Lead]) -> List[models.Lead]:
    """
    Batch-attach lightweight independent Email & WhatsApp outreach status snapshots
    (including suppression/failure reasons) to a list of Lead objects in one query.
    Avoids N+1 queries on GET /leads/.
    """
    if not leads:
        return leads

    lead_ids = [l.id for l in leads if getattr(l, "id", None) is not None]
    if not lead_ids:
        return leads

    events = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id.in_(lead_ids),
            models.CommunicationEvent.message_type.in_(
                ["WELCOME_WHATSAPP", "WELCOME_MESSAGE", "WELCOME_EMAIL", "CRM_NOTIFICATION"]
            ),
        )
        .order_by(models.CommunicationEvent.created_at.asc(), models.CommunicationEvent.id.asc())
        .all()
    )

    by_lead: Dict[int, Dict[str, models.CommunicationEvent]] = {}
    for ev in events:
        bucket = by_lead.setdefault(ev.lead_id, {})
        if ev.channel == "whatsapp" and ev.message_type == "WELCOME_WHATSAPP":
            bucket["wa"] = ev
        elif ev.channel == "whatsapp" and ev.message_type == "WELCOME_MESSAGE" and "wa" not in bucket:
            bucket["wa"] = ev
        elif ev.channel == "email" and ev.message_type == "WELCOME_EMAIL":
            bucket["email"] = ev
        elif ev.channel == "crm_group" and ev.message_type == "CRM_NOTIFICATION":
            bucket["crm"] = ev

    # Batch-fetch active queue rows per channel so GET /leads/ reports accurate queue_state without N+1 queries.
    email_q_rows = (
        db.query(models.EmailPacingQueue)
        .filter(models.EmailPacingQueue.lead_id.in_(lead_ids))
        .all()
    )
    email_q_by_lead = {r.lead_id: r for r in email_q_rows}

    notif_q_rows = (
        db.query(models.LeadGroupNotificationQueue)
        .filter(models.LeadGroupNotificationQueue.lead_id.in_(lead_ids))
        .order_by(models.LeadGroupNotificationQueue.id.asc())
        .all()
    )
    notif_q_by_lead = {r.lead_id: r for r in notif_q_rows}

    comm_q_rows = (
        db.query(models.LeadCommunicationQueue)
        .filter(models.LeadCommunicationQueue.lead_id.in_(lead_ids))
        .all()
    )
    comm_q_by_lead = {r.lead_id: r for r in comm_q_rows}

    live_customer_ids = set()
    active_customer_ids = set()
    try:
        from app.services.outbound_queue import get_outbound_queue
        _oq = get_outbound_queue()
        live_customer_ids = _oq.get_live_customer_event_ids()
        active_customer_ids = set(_oq._active_customer_event_ids)
    except Exception:
        pass

    def _batch_queue_state(lead_id_val: int, channel_name: str, ev: models.CommunicationEvent) -> Optional[str]:
        st_up = str(ev.delivery_status or "").upper()
        if st_up not in ("QUEUED", "PROCESSING", "SCHEDULED"):
            return st_up or None
        if channel_name == "email":
            ep = email_q_by_lead.get(lead_id_val)
            if ep:
                ep_st = str(ep.status or "").upper()
                if ep_st == "PROCESSING":
                    return "PROCESSING_ACTIVE"
                if ep_st in ("QUEUED", "SCHEDULED"):
                    return "LIVE_DURABLE_QUEUE"
            return "STALE_QUEUED"
        if channel_name == "crm_group":
            nq = notif_q_by_lead.get(lead_id_val)
            if nq:
                nq_st = str(nq.status or "").upper()
                if nq_st == "PROCESSING":
                    return "PROCESSING_ACTIVE"
                if nq_st == "PENDING":
                    return "LIVE_DURABLE_QUEUE"
            return "STALE_QUEUED"
        if channel_name == "whatsapp":
            if ev.id in active_customer_ids:
                return "PROCESSING_ACTIVE"
            if ev.id in live_customer_ids:
                return "LIVE_QUEUED"
            cq = comm_q_by_lead.get(lead_id_val)
            if cq and str(cq.status or "").upper() in ("PENDING", "PROCESSING"):
                return "LIVE_DURABLE_QUEUE"
            return "STALE_QUEUED"
        return st_up or None

    # Batch-fetch latest per-channel consent records so leads without CommunicationEvents
    # report accurate SUPPRESSED / OPTED_OUT state and reason instead of misleading PENDING.
    consent_rows = (
        db.query(models.LeadConsentRecord)
        .filter(models.LeadConsentRecord.lead_id.in_(lead_ids))
        .order_by(models.LeadConsentRecord.id.asc())
        .all()
    )
    consent_by_lead: Dict[int, Dict[str, models.LeadConsentRecord]] = {}
    for cr in consent_rows:
        consent_by_lead.setdefault(cr.lead_id, {})[str(cr.channel or "").lower()] = cr

    def _derive_suppression(lead_obj: models.Lead, channel_name: str) -> Tuple[Optional[str], Optional[str]]:
        if getattr(lead_obj, "opted_out", False):
            return "OPTED_OUT", "global_opt_out"
        if getattr(lead_obj, "marketing_opted_out", False):
            return "OPTED_OUT", "marketing_opt_out"
        if channel_name == "email" and getattr(lead_obj, "email_opted_out", False):
            return "OPTED_OUT", "email_unsubscribed"
        if channel_name == "whatsapp" and getattr(lead_obj, "whatsapp_opted_out", False):
            return "OPTED_OUT", "whatsapp_opted_out"
        if getattr(lead_obj, "historical_import", False):
            return "SKIPPED_HISTORICAL", "historical_import"
        cr = consent_by_lead.get(lead_obj.id, {}).get(channel_name)
        if cr is not None:
            if cr.revoked_at is not None or not cr.consent_granted:
                return "SUPPRESSED", "consent_revoked_or_denied"
            if not (cr.consent_source and str(cr.consent_source).strip()) or cr.consent_timestamp is None:
                return "SUPPRESSED", "missing_consent_provenance"
            return None, None
        ev_ch = (
            (lead_obj.permission_evidence or {}).get("channels", {}).get(channel_name, {})
            if isinstance(getattr(lead_obj, "permission_evidence", None), dict)
            else {}
        )
        cls_tag = str(ev_ch.get("classification") or "").upper()
        if cls_tag == "REVOKED":
            return "SUPPRESSED", "consent_revoked_or_denied"
        if cls_tag in ("DENIED", "CONFLICTING"):
            return "SUPPRESSED", "channel_consent_denied"
        if cls_tag == "INCOMPLETE_PROVENANCE":
            return "SUPPRESSED", "missing_consent_provenance"
        if cls_tag == "AMBIGUOUS":
            return "SUPPRESSED", "ambiguous_consent_value"
        if cls_tag in ("MISSING", "ENQUIRY_ONLY"):
            from app.config import settings
            if (
                channel_name == "email"
                and bool(getattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", True))
                and not getattr(lead_obj, "historical_import", False)
            ):
                return None, None
            return "SUPPRESSED", "consent_evidence_unavailable_pending_review"
        return None, None

    def _ev_snapshot(
        lead_obj: models.Lead,
        channel_name: str,
        ev: Optional[models.CommunicationEvent],
        fallback_sent: bool,
        fallback_status: Optional[str],
    ) -> Dict[str, Any]:
        derived_st, derived_reason = (None, None)
        if channel_name in ("email", "whatsapp"):
            derived_st, derived_reason = _derive_suppression(lead_obj, channel_name)
        if ev is not None:
            st = str(ev.delivery_status or "PENDING").upper()
            supp_reason = getattr(ev, "suppression_reason", None)
            if not supp_reason and st in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "SKIPPED_OPT_OUT", "SKIPPED_HISTORICAL"):
                supp_reason = ev.failure_reason or derived_reason
            return {
                "status": st,
                "queue_state": _batch_queue_state(lead_obj.id, channel_name, ev),
                "sent": st in ("SENT", "DELIVERED", "READ", "COMPLETED"),
                "wamid": ev.wamid,
                "meta_message_id": ev.wamid if ev.channel == "whatsapp" else None,
                "template_name": getattr(ev, "template_name", None),
                "provider_status": getattr(ev, "provider_status", None),
                "provider_error_code": getattr(ev, "provider_error_code", None),
                "failure_reason": ev.failure_reason,
                "suppression_reason": supp_reason,
                "retry_count": getattr(ev, "retry_count", 0) or 0,
                "scheduled_at": getattr(ev, "scheduled_at", None),
                "sent_at": ev.sent_at,
                "delivered_at": getattr(ev, "delivered_at", None),
                "read_at": getattr(ev, "read_at", None),
                "last_attempted_at": getattr(ev, "failure_timestamp", None) or ev.sent_at or getattr(ev, "provider_timestamp", None) or ev.created_at,
                "timestamp": ev.sent_at or ev.created_at,
            }
        if fallback_sent:
            return {"status": "SENT", "sent": True, "wamid": None, "failure_reason": None, "suppression_reason": None, "delivered_at": None, "read_at": None}
        if fallback_status and str(fallback_status).upper() != "NOT_CREATED":
            st = str(fallback_status).upper()
            supp_reason = derived_reason if st in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "SKIPPED_OPT_OUT", "SKIPPED_HISTORICAL") else None
            return {"status": st, "sent": st in ("SENT", "DELIVERED", "READ", "COMPLETED"), "wamid": None, "failure_reason": None, "suppression_reason": supp_reason, "delivered_at": None, "read_at": None}
        if derived_st:
            return {"status": derived_st, "sent": False, "wamid": None, "failure_reason": None, "suppression_reason": derived_reason, "delivered_at": None, "read_at": None}
        return {"status": "PENDING", "sent": False, "wamid": None, "failure_reason": None, "suppression_reason": None, "delivered_at": None, "read_at": None}

    for lead in leads:
        bucket = by_lead.get(lead.id, {})
        lead.outreach_status = {
            "welcome_whatsapp": _ev_snapshot(lead, "whatsapp", bucket.get("wa"), bool(getattr(lead, "welcome_whatsapp_sent", False)), getattr(lead, "whatsapp_status", None)),
            "welcome_email": _ev_snapshot(lead, "email", bucket.get("email"), bool(getattr(lead, "welcome_email_sent", False)), getattr(lead, "email_status", None)),
            "crm_notification": _ev_snapshot(lead, "crm_group", bucket.get("crm"), bool(getattr(lead, "notification_sent", False)), None),
        }
    return leads


def get_leads(
    db: Session,
    skip: int = 0,
    limit: int = 1000,
    status: Optional[str] = None,
    search: Optional[str] = None,
) -> List[models.Lead]:
    """
    Get leads ordered by creation date (newest first).
    Supports high pagination limits (default 1000) and optional server-side filtering.
    """
    query = db.query(models.Lead)
    if status and status.upper() != "ALL":
        query = query.filter(func.lower(models.Lead.status) == status.lower())
    if search:
        s = f"%{search.strip().lower()}%"
        query = query.filter(
            or_(
                func.lower(models.Lead.name).ilike(s),
                func.lower(models.Lead.phone).ilike(s),
                func.lower(models.Lead.email).ilike(s),
                models.Lead.lead_id.ilike(s),
            )
        )
    rows = (
        query.order_by(models.Lead.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return attach_outreach_statuses_batch(db, rows)


def get_lead_stats(db: Session) -> dict:
    """
    Compute real-time aggregated metrics across all leads in the database:
      - Total lead count
      - Pipeline stages breakdown (Fresh, Contacted, Qualified, Converted/Won)
      - Exact status distribution (grouped by status)
      - Real-time 7-day, 14-day, and 30-day velocity ingress timelines
      - Outreach channel statistics (Welcome WhatsApp, Email, CRM Group)
      - 10 most recent inbound leads
    """
    total_leads = db.query(models.Lead).count()

    # Exact status breakdown via SQL GROUP BY
    status_rows = (
        db.query(models.Lead.status, func.count(models.Lead.id))
        .group_by(models.Lead.status)
        .all()
    )

    status_distribution = []
    for st, cnt in status_rows:
        name = st if st else "Fresh"
        pct = round((cnt / total_leads * 100), 1) if total_leads > 0 else 0.0
        status_distribution.append({
            "name": name,
            "value": cnt,
            "percentage": pct,
        })
    status_distribution.sort(key=lambda x: x["value"], reverse=True)

    # Aggregate by pipeline stage
    new_leads = sum(
        cnt for st, cnt in status_rows
        if (st or "").lower() in ["new", "fresh", "fresh lead", "unassigned", "open"]
    )
    contacted_leads = sum(
        cnt for st, cnt in status_rows
        if any(w in (st or "").lower() for w in ["contact", "attempt", "called", "call back", "follow-up"])
    )
    qualified_leads = sum(
        cnt for st, cnt in status_rows
        if any(w in (st or "").lower() for w in ["qualif", "presentation", "demo", "interested", "prospect"])
    )
    converted_leads = sum(
        cnt for st, cnt in status_rows
        if any(w in (st or "").lower() for w in ["convert", "won", "enrolled", "hot", "deal won", "success"])
    )

    # Fallback if category match didn't catch (e.g. non-standard custom statuses)
    if new_leads == 0 and total_leads > 0:
        new_leads = total_leads - (contacted_leads + qualified_leads + converted_leads)
        if new_leads < 0:
            new_leads = total_leads

    # Compute daily ingress velocity across the 30-day chart window (bounded query)
    now = datetime.now(tz=timezone.utc)
    chart_cutoff = now - timedelta(days=31)
    recent_lead_ts = (
        db.query(models.Lead.created_at)
        .filter(models.Lead.created_at >= chart_cutoff)
        .all()
    )
    date_lead_counts: Dict[str, int] = {}
    for (ca,) in recent_lead_ts:
        if ca:
            d_str = ca.strftime("%Y-%m-%d")
            date_lead_counts[d_str] = date_lead_counts.get(d_str, 0) + 1

    # Inbound / Outbound conversation timestamp counts per day (bounded 30-day window)
    recent_conv_ts = (
        db.query(models.Conversation.timestamp)
        .filter(models.Conversation.timestamp >= chart_cutoff)
        .all()
    )
    date_conv_counts: Dict[str, int] = {}
    for (ts,) in recent_conv_ts:
        if ts:
            d_str = ts.strftime("%Y-%m-%d")
            date_conv_counts[d_str] = date_conv_counts.get(d_str, 0) + 1

    def build_velocity(days: int):
        arr = []
        for i in range(days - 1, -1, -1):
            dt = now - timedelta(days=i)
            d_str = dt.strftime("%Y-%m-%d")
            arr.append({
                "date": d_str,
                "leads": date_lead_counts.get(d_str, 0),
                "messages": date_conv_counts.get(d_str, 0),
            })
        return arr

    chart_7d = build_velocity(7)
    chart_14d = build_velocity(14)
    chart_30d = build_velocity(30)

    # Channel outreach status counts (separate accurate states for Email & WhatsApp)
    welcome_email_cnt = db.query(models.Lead).filter(models.Lead.welcome_email_sent == True).count()
    welcome_wa_cnt = db.query(models.Lead).filter(models.Lead.welcome_whatsapp_sent == True).count()
    crm_notif_cnt = db.query(models.Lead).filter(models.Lead.notification_sent == True).count()

    all_welcome_events = (
        db.query(
            models.CommunicationEvent.lead_id,
            models.CommunicationEvent.channel,
            models.CommunicationEvent.message_type,
            models.CommunicationEvent.delivery_status,
            models.CommunicationEvent.delivered_at,
        )
        .filter(
            models.CommunicationEvent.message_type.in_(
                ["WELCOME_EMAIL", "WELCOME_WHATSAPP", "WELCOME_MESSAGE"]
            )
        )
        .order_by(models.CommunicationEvent.created_at.asc(), models.CommunicationEvent.id.asc())
        .all()
    )
    latest_em: Dict[int, tuple] = {}
    latest_wa: Dict[int, tuple] = {}
    for ev_lid, ev_ch, ev_mt, ev_st, ev_deliv in all_welcome_events:
        st_u = str(ev_st or "").upper()
        if ev_ch == "email" and ev_mt == "WELCOME_EMAIL":
            latest_em[ev_lid] = (st_u, ev_deliv)
        elif ev_ch == "whatsapp" and ev_mt in ("WELCOME_WHATSAPP", "WELCOME_MESSAGE"):
            latest_wa[ev_lid] = (st_u, ev_deliv)

    email_breakdown = {"pending": 0, "smtp_accepted": 0, "delivered": 0, "failed": 0, "suppressed": 0}
    for st_u, ev_deliv in latest_em.values():
        if st_u == "DELIVERED" or (ev_deliv is not None and st_u in ("SENT", "DELIVERED", "READ")):
            email_breakdown["delivered"] += 1
        elif st_u in ("SENT", "ACCEPTED", "COMPLETED"):
            email_breakdown["smtp_accepted"] += 1
        elif st_u in ("FAILED", "DEAD_LETTER", "UNCERTAIN_TIMEOUT"):
            email_breakdown["failed"] += 1
        elif st_u in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "SKIPPED_OPT_OUT", "SKIPPED_HISTORICAL"):
            email_breakdown["suppressed"] += 1
        else:
            email_breakdown["pending"] += 1

    wa_breakdown = {
        "pending": 0, "processing": 0, "sent": 0, "delivered": 0,
        "read": 0, "failed": 0, "suppressed": 0, "dead_letter": 0,
    }
    for st_u, ev_deliv in latest_wa.values():
        if st_u == "READ":
            wa_breakdown["read"] += 1
        elif st_u == "DELIVERED" or ev_deliv is not None:
            wa_breakdown["delivered"] += 1
        elif st_u in ("SENT", "ACCEPTED", "COMPLETED"):
            wa_breakdown["sent"] += 1
        elif st_u == "PROCESSING":
            wa_breakdown["processing"] += 1
        elif st_u == "DEAD_LETTER":
            wa_breakdown["dead_letter"] += 1
        elif st_u in ("FAILED", "UNCERTAIN_TIMEOUT"):
            wa_breakdown["failed"] += 1
        elif st_u in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "SKIPPED_HISTORICAL"):
            wa_breakdown["suppressed"] += 1
        else:
            wa_breakdown["pending"] += 1

    # 10 Most recent leads
    recent = attach_outreach_statuses_batch(
        db,
        db.query(models.Lead)
        .order_by(models.Lead.created_at.desc())
        .limit(10)
        .all(),
    )

    return {
        "total_leads": total_leads,
        "new_leads": new_leads,
        "contacted_leads": contacted_leads,
        "qualified_leads": qualified_leads,
        "converted_leads": converted_leads,
        "status_distribution": status_distribution,
        "chart_data_7d": chart_7d,
        "chart_data_14d": chart_14d,
        "chart_data_30d": chart_30d,
        "outreach_stats": {
            "welcome_email_sent": welcome_email_cnt,
            "welcome_whatsapp_sent": welcome_wa_cnt,
            "crm_notification_sent": crm_notif_cnt,
            "email_breakdown": email_breakdown,
            "whatsapp_breakdown": wa_breakdown,
        },
        "recent_leads": recent,
        "last_updated": now,
    }



def update_lead(db: Session, lead_id: int, lead_data: dict):
    db_lead = get_lead(db, lead_id)
    if db_lead:
        from app.utils.comm_utils import normalize_phone
        for key, value in lead_data.items():
            if key == "phone" and value:
                value = normalize_phone(value)
            setattr(db_lead, key, value)
        db.commit()
        db.refresh(db_lead)
    return db_lead


# ── Welcome / Greeting idempotency helpers ─────────────────────────────────

def mark_welcome_email_sent(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """
    Mark a lead's welcome_email_sent = True.

    Also sets welcome_sent_at to now() if it is not already set
    (i.e. this is the first of the two greeting channels to complete).

    Returns the updated Lead object, or None if the lead was not found.
    """
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.welcome_email_sent = True
        if db_lead.welcome_sent_at is None:
            db_lead.welcome_sent_at = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(db_lead)
    return db_lead


def mark_welcome_whatsapp_sent(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """
    Mark a lead's welcome_whatsapp_sent = True.

    Also sets welcome_sent_at to now() if it is not already set.

    Returns the updated Lead object, or None if the lead was not found.
    """
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.welcome_whatsapp_sent = True
        if db_lead.welcome_sent_at is None:
            db_lead.welcome_sent_at = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(db_lead)
    return db_lead


def mark_notification_sent(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """
    Mark a lead's notification_sent = True.

    Prevents duplicate CRM group notifications on webhook retries.

    Returns the updated Lead object, or None if the lead was not found.
    """
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.notification_sent = True
        db.commit()
        db.refresh(db_lead)
    return db_lead


def mark_conversation_started_notified(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """
    Atomically set lead.conversation_started_notified_at to current UTC time.
    Returns the updated Lead, or None if not found.
    """
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        if db_lead.conversation_started_notified_at is None:
            db_lead.conversation_started_notified_at = datetime.now(tz=timezone.utc)
            db.commit()
            db.refresh(db_lead)
    return db_lead


def set_awaiting_response(db: Session, lead_db_id: int, value: bool) -> Optional[models.Lead]:
    """
    Set lead.awaiting_response to *value*.

    Called in two places:
      • True  — immediately after the welcome WhatsApp greeting is sent (Rule 1).
      • False — as soon as the lead sends their first reply (Rule 2).

    Returns the updated Lead, or None if not found.
    """
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.awaiting_response = value
        db.commit()
        db.refresh(db_lead)
    return db_lead


def get_lead_by_phone(db: Session, phone: str, request_id: Optional[str] = None) -> Optional[models.Lead]:
    """
    Look up a lead by their normalised phone number using the CanonicalLeadResolver.
    Guarantees deterministic single-lead resolution and deduplication across all entrypoints.
    """
    if not phone:
        return None
    from app.services.canonical_lead_resolver import CanonicalLeadResolver
    return CanonicalLeadResolver.resolve(db, phone, request_id=request_id)



def update_conversation_stage(
    db: Session,
    lead_db_id: int,
    stage: str,
) -> Optional[models.Lead]:
    """
    Update the lead's conversation_stage and last_message_time.

    Valid stages:
      'greeted' | 'interested' | 'course_inquiry' | 'fee_inquiry' |
      'enrollment' | 'handoff_requested' | 'enrolled'

    Returns the updated Lead, or None if not found.
    """
    from datetime import datetime, timezone
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.conversation_stage = stage
        db_lead.last_message_time = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(db_lead)
    return db_lead


def update_last_message_time(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """Stamp the lead's last_message_time to now (UTC). Call on every inbound message."""
    from datetime import datetime, timezone
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.last_message_time = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(db_lead)
    return db_lead


# ── Conversation helpers ───────────────────────────────────────────────────

def create_conversation(db: Session, conversation: schemas.ConversationCreate):
    db_conversation = models.Conversation(**conversation.dict())
    db.add(db_conversation)
    db.commit()
    db.refresh(db_conversation)
    return db_conversation


def get_conversations_by_lead(
    db: Session, lead_id: int, skip: int = 0, limit: int = 50
):
    return (
        db.query(models.Conversation)
        .filter(models.Conversation.lead_id == lead_id)
        .order_by(models.Conversation.timestamp.asc())
        .offset(skip)
        .limit(limit)
        .all()
    )


# ── Notification helpers ───────────────────────────────────────────────────

def create_notification(db: Session, notification: schemas.NotificationBase):
    db_notification = models.Notification(**notification.dict())
    db.add(db_notification)
    db.commit()
    db.refresh(db_notification)
    return db_notification


def update_notification_whatsapp_status(db: Session, notification_id: int):
    db_notification = (
        db.query(models.Notification)
        .filter(models.Notification.id == notification_id)
        .first()
    )
    if db_notification:
        db_notification.sent_to_whatsapp = True
        db.commit()
        db.refresh(db_notification)
    return db_notification


# ── Communication Event helpers ────────────────────────────────────────────

def create_communication_event(
    db: Session,
    event: schemas.CommunicationEventCreate,
) -> models.CommunicationEvent:
    """
    Persist one outbound communication record.
    """
    if not event.message_type or not str(event.message_type).strip() or str(event.message_type).strip().lower() == "none":
        raise ValueError(f"CommunicationEvent cannot be persisted with message_type=NULL (lead_id={event.lead_id})")
    db_event = models.CommunicationEvent(**event.dict())
    db.add(db_event)
    db.commit()
    db.refresh(db_event)
    return db_event


def create_initial_communication_event(
    db: Session,
    lead_id: int,
    channel: str,
    message_type: str,
    recipient: Optional[str] = None,
    subject: Optional[str] = None,
    message: Optional[str] = None,
    delivery_status: str = "QUEUED",
    template_name: Optional[str] = None,
    template_params: Optional[Any] = None,
    message_version: Optional[str] = None,
    priority: int = 3,
    queue_lane: Optional[str] = None,
    scheduled_at: Optional[datetime] = None,
    *,
    commit: bool = True,
) -> Optional[models.CommunicationEvent]:
    """
    Create an initial CommunicationEvent record in CREATED/QUEUED state
    before sending outbound messages, guaranteeing that the lead's UI timeline
    immediately reflects onboarding pipeline entry.
    """
    if not message_type or not str(message_type).strip() or str(message_type).strip().lower() == "none":
        raise ValueError(f"CommunicationEvent cannot be persisted with message_type=NULL (lead_id={lead_id})")
    # Check for existing record matching composite idempotency key
    existing = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id == lead_id,
            models.CommunicationEvent.channel == channel,
            models.CommunicationEvent.message_type == message_type,
            models.CommunicationEvent.message_version == message_version,
        )
        .first()
    )
    if existing:
        if template_params is not None and not existing.template_params:
            existing.template_params = template_params
        if queue_lane is not None and not existing.queue_lane:
            existing.queue_lane = queue_lane
        if scheduled_at is not None and not getattr(existing, "scheduled_at", None):
            existing.scheduled_at = scheduled_at
        db.commit() if commit else db.flush()
        db.refresh(existing)
        return existing

    email_stat = delivery_status if channel == "email" else None
    wa_stat = delivery_status if channel in ("whatsapp", "crm_group") else None

    db_event = models.CommunicationEvent(
        lead_id=lead_id,
        channel=channel,
        message_type=message_type,
        recipient=recipient,
        subject=subject,
        message=message,
        delivery_status=delivery_status,
        email_status=email_stat,
        whatsapp_status=wa_stat,
        template_name=template_name,
        template_params=template_params,
        message_version=message_version,
        priority=priority,
        queue_lane=queue_lane,
        scheduled_at=scheduled_at,
    )
    try:
        db.add(db_event)
        db.commit() if commit else db.flush()
        db.refresh(db_event)
        return db_event
    except Exception:
        if not commit:
            raise
        db.rollback()
        existing = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_id,
                models.CommunicationEvent.channel == channel,
                models.CommunicationEvent.message_type == message_type,
                models.CommunicationEvent.message_version == message_version,
            )
            .first()
        )
        if existing:
            if template_params is not None and not existing.template_params:
                existing.template_params = template_params
            if queue_lane is not None and not existing.queue_lane:
                existing.queue_lane = queue_lane
            db.commit() if commit else db.flush()
            db.refresh(existing)
        return existing


def create_initial_communication_events_transaction(db: Session, lead_id: int) -> List[models.CommunicationEvent]:
    """
    DB-First Transaction: Create the immediate CRM internal group notification
    audit record upon fresh lead admission.

    Welcome Email (3 minutes after ingestion) and Welcome WhatsApp (strictly after
    SMTP email acceptance) are created by OnboardingWorkflow / EmailPacingScheduler
    so recovery loops never send out-of-order customer messages at T+0.
    """
    db_lead = get_lead(db, lead_id)
    if not db_lead:
        return []

    events = []
    from app.config import settings

    # CRM Group Notification (Priority 5, immediate)
    testing_group = getattr(settings, "CRM_TESTING_GROUP_NAME", getattr(settings, "CRM_NEW_LEAD_GROUP", "Crm Testing"))
    e_crm = create_initial_communication_event(
        db,
        lead_id=lead_id,
        channel="crm_group",
        message_type="CRM_NOTIFICATION",
        recipient=testing_group,
        message=f"New Lead Received: {db_lead.name or db_lead.phone or 'N/A'}",
        delivery_status="QUEUED",
        template_name="crm_notification_v2",
        message_version="2.0",
        priority=5,
        queue_lane="CRM_INTERNAL_BAILEYS",
    )
    if e_crm:
        events.append(e_crm)

    db.commit()
    db.refresh(db_lead)
    return events


def claim_communication_event_for_send(
    db: Session,
    event_id: int,
    worker_id: str,
    lock_timeout_seconds: int = 60,
) -> Tuple[bool, Optional[models.CommunicationEvent], str]:
    """
    Atomically claims a CommunicationEvent for dispatch to Meta.
    Guarantees exactly ONE execution attempt per event.
    Rejects duplicate execution if already PROCESSING, SENT, DELIVERED, or READ.
    """
    event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == event_id).first()
    if not event:
        return False, None, "event_not_found"

    if event.delivery_status in ("SENT", "DELIVERED", "READ", "HELD_FOR_QUALITY_ASSESSMENT"):
        logger.warning(
            f"[{worker_id}] DUPLICATE_SEND_BLOCKED | event_id={event_id} | "
            f"lead_id={event.lead_id} | status={event.delivery_status} | reason=already_sent_or_delivered"
        )
        return False, event, "already_delivered"

    if event.delivery_status in ("SUPPRESSED", "OPTED_OUT", "EXPIRED", "CANCELLED", "SKIPPED", "SKIPPED_HISTORICAL"):
        logger.warning(
            f"[{worker_id}] SUPPRESSED_SEND_BLOCKED | event_id={event_id} | "
            f"lead_id={event.lead_id} | status={event.delivery_status} | reason=terminal_suppressed"
        )
        return False, event, f"terminal_{event.delivery_status.lower()}"

    now_utc = datetime.now(tz=timezone.utc)
    if event.delivery_status == "PROCESSING":
        if event.sent_at:
            s_at = event.sent_at if event.sent_at.tzinfo else event.sent_at.replace(tzinfo=timezone.utc)
            if (now_utc - s_at).total_seconds() < lock_timeout_seconds:
                logger.warning(
                    f"[{worker_id}] DUPLICATE_SEND_BLOCKED | event_id={event_id} | "
                    f"lead_id={event.lead_id} | status=PROCESSING | reason=concurrent_worker_in_flight"
                )
                return False, event, "concurrent_send_in_progress"

    # Claim the event
    event.delivery_status = "PROCESSING"
    event.sent_at = now_utc
    db.commit()
    db.refresh(event)
    return True, event, "claimed"



def update_communication_event_status(
    db: Session,
    event_id: int,
    delivery_status: str,
    message: Optional[str] = None,
    wamid: Optional[str] = None,
    failure_reason: Optional[str] = None,
    sent_at: Optional[datetime] = None,
) -> Optional[models.CommunicationEvent]:
    """Update a CommunicationEvent's delivery status along state machine transitions."""
    db_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == event_id).first()
    if db_event:
        db_event.delivery_status = delivery_status
        if message:
            db_event.message = message
        if wamid:
            db_event.wamid = wamid
        if failure_reason:
            db_event.failure_reason = failure_reason
        if sent_at:
            db_event.sent_at = sent_at
        elif delivery_status == "SENT" and not db_event.sent_at:
            db_event.sent_at = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(db_event)
    return db_event


def get_communication_events_by_lead(
    db: Session, lead_id: int
) -> List[models.CommunicationEvent]:
    """Return all communication events for a lead, oldest first."""
    return (
        db.query(models.CommunicationEvent)
        .filter(models.CommunicationEvent.lead_id == lead_id)
        .order_by(models.CommunicationEvent.created_at.asc())
        .all()
    )


def get_lead_authoritative_outreach_status(db: Session, lead_id: int) -> Dict[str, Any]:
    """
    Computes authoritative delivery states for welcome communications based on CommunicationEvents.
    Returns:
      {
        "welcome_whatsapp": {"status": "SENT"|"FAILED"|"QUEUED"|"NOT_SENT", "sent": bool, "wamid": str, ...},
        "welcome_email": {"status": "SENT"|"DELIVERED"|"FAILED"|"QUEUED"|"NOT_SENT", "sent": bool, ...},
        "crm_notification": {"status": "SENT"|"DELIVERED"|"FAILED"|"QUEUED"|"NOT_SENT", "sent": bool, ...},
      }
    """
    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
    if not lead:
        return {}

    events = (
        db.query(models.CommunicationEvent)
        .filter(models.CommunicationEvent.lead_id == lead_id)
        .order_by(models.CommunicationEvent.created_at.asc())
        .all()
    )

    wa_ev = next((e for e in reversed(events) if e.channel == "whatsapp" and e.message_type == "WELCOME_WHATSAPP"), None)
    if wa_ev is None:
        wa_ev = next((e for e in reversed(events) if e.channel == "whatsapp" and e.message_type == "WELCOME_MESSAGE"), None)
    email_ev = next((e for e in reversed(events) if e.channel == "email" and e.message_type == "WELCOME_EMAIL"), None)
    crm_ev = next((e for e in reversed(events) if e.channel == "crm_group" and e.message_type == "CRM_NOTIFICATION"), None)

    # Healing check: if whatsapp event failed or dead-lettered, ensure lead flag does not report true
    if wa_ev and str(wa_ev.delivery_status or "").upper() in ("FAILED", "DEAD_LETTER") and lead.welcome_whatsapp_sent:
        lead.welcome_whatsapp_sent = False
        db.commit()

    def _resolve_queue_state(event):
        if not event:
            return None
        ev_st = str(event.delivery_status or "").upper()
        if ev_st not in ("QUEUED", "PROCESSING", "SCHEDULED"):
            return ev_st or None
        try:
            if event.channel == "email" and event.message_type == "WELCOME_EMAIL":
                ep = (
                    db.query(models.EmailPacingQueue)
                    .filter(models.EmailPacingQueue.lead_id == event.lead_id)
                    .first()
                )
                if ep:
                    ep_st = str(ep.status or "").upper()
                    if ep_st == "PROCESSING":
                        return "PROCESSING_ACTIVE"
                    if ep_st in ("QUEUED", "SCHEDULED"):
                        return "LIVE_DURABLE_QUEUE"
                return "STALE_QUEUED"
            if event.channel == "crm_group" and event.message_type == "CRM_NOTIFICATION":
                nq = (
                    db.query(models.LeadGroupNotificationQueue)
                    .filter(models.LeadGroupNotificationQueue.lead_id == event.lead_id)
                    .order_by(models.LeadGroupNotificationQueue.id.desc())
                    .first()
                )
                if nq:
                    nq_st = str(nq.status or "").upper()
                    if nq_st == "PROCESSING":
                        return "PROCESSING_ACTIVE"
                    if nq_st == "PENDING":
                        return "LIVE_DURABLE_QUEUE"
                return "STALE_QUEUED"
            from app.services.outbound_queue import get_outbound_queue
            oq = get_outbound_queue()
            if event.id in oq._active_customer_event_ids:
                return "PROCESSING_ACTIVE"
            if event.id in oq.get_live_customer_event_ids():
                return "LIVE_QUEUED"
            if event.channel == "whatsapp" and event.message_type in ("WELCOME_WHATSAPP", "template"):
                durable = (
                    db.query(models.LeadCommunicationQueue)
                    .filter(
                        models.LeadCommunicationQueue.lead_id == event.lead_id,
                        models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING"]),
                    )
                    .first()
                )
                if durable:
                    return "LIVE_DURABLE_QUEUE"
            return "STALE_QUEUED"
        except Exception:
            return ev_st

    def _resolve_channel_suppression(channel_name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        if channel_name not in ("email", "whatsapp"):
            return None, None
        if getattr(lead, "opted_out", False):
            return "OPTED_OUT", "global_opt_out"
        if getattr(lead, "marketing_opted_out", False):
            return "OPTED_OUT", "marketing_opt_out"
        if channel_name == "email" and getattr(lead, "email_opted_out", False):
            return "OPTED_OUT", "email_unsubscribed"
        if channel_name == "whatsapp" and getattr(lead, "whatsapp_opted_out", False):
            return "OPTED_OUT", "whatsapp_opted_out"
        if getattr(lead, "historical_import", False):
            return "SKIPPED_HISTORICAL", "historical_import"
        consent_rows = (
            db.query(models.LeadConsentRecord)
            .filter(models.LeadConsentRecord.lead_id == lead.id)
            .order_by(models.LeadConsentRecord.id.asc())
            .all()
        )
        consent_map = {str(cr.channel or "").lower(): cr for cr in consent_rows}
        cr = consent_map.get(channel_name)
        if cr is not None:
            if cr.revoked_at is not None or not cr.consent_granted:
                return "SUPPRESSED", "consent_revoked_or_denied"
            if not (cr.consent_source and str(cr.consent_source).strip()) or cr.consent_timestamp is None:
                return "SUPPRESSED", "missing_consent_provenance"
            return None, None
        ev_ch = (
            (lead.permission_evidence or {}).get("channels", {}).get(channel_name, {})
            if isinstance(getattr(lead, "permission_evidence", None), dict)
            else {}
        )
        cls_tag = str(ev_ch.get("classification") or "").upper()
        if cls_tag == "REVOKED":
            return "SUPPRESSED", "consent_revoked_or_denied"
        if cls_tag in ("DENIED", "CONFLICTING"):
            return "SUPPRESSED", "channel_consent_denied"
        if cls_tag == "INCOMPLETE_PROVENANCE":
            return "SUPPRESSED", "missing_consent_provenance"
        if cls_tag == "AMBIGUOUS":
            return "SUPPRESSED", "ambiguous_consent_value"
        if cls_tag in ("MISSING", "ENQUIRY_ONLY"):
            from app.config import settings
            if (
                channel_name == "email"
                and bool(getattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", True))
                and not getattr(lead, "historical_import", False)
            ):
                return None, None
            return "SUPPRESSED", "consent_evidence_unavailable_pending_review"
        return None, None

    def _resolve_state(event, fallback_sent_flag, fallback_status, channel_name: Optional[str] = None):
        if event:
            status = str(event.delivery_status or "QUEUED").upper()
            is_sent = status in ("SENT", "DELIVERED", "READ", "COMPLETED")
            is_retryable = True
            err_code = getattr(event, "provider_error_code", None)
            if err_code:
                from app.services.provider_error_classifier import MetaErrorClassifier
                cls_info = MetaErrorClassifier.classify(
                    err_code,
                    getattr(event, "provider_error_message", None) or getattr(event, "failure_reason", None) or "",
                )
                is_retryable = cls_info.is_retryable
            supp_reason = getattr(event, "suppression_reason", None)
            if not supp_reason and status in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "SKIPPED_OPT_OUT", "SKIPPED_HISTORICAL"):
                supp_reason = event.failure_reason or _resolve_channel_suppression(channel_name)[1]
            return {
                "status": status,
                "queue_state": _resolve_queue_state(event),
                "sent": is_sent,
                "wamid": event.wamid,
                "meta_message_id": event.wamid if event.channel == "whatsapp" else None,
                "template_name": getattr(event, "template_name", None),
                "provider_status": getattr(event, "provider_status", None),
                "failure_reason": event.failure_reason,
                "suppression_reason": supp_reason,
                "provider_error_code": err_code,
                "provider_error_title": getattr(event, "provider_error_title", None),
                "provider_error_message": getattr(event, "provider_error_message", None),
                "provider_error_details": getattr(event, "provider_error_details", None),
                "retryable": is_retryable,
                "retry_count": getattr(event, "retry_count", 0) or 0,
                "scheduled_at": getattr(event, "scheduled_at", None),
                "sent_at": event.sent_at,
                "last_attempted_at": getattr(event, "failure_timestamp", None) or event.sent_at or getattr(event, "provider_timestamp", None) or event.created_at,
                "timestamp": event.sent_at or event.created_at,
                "delivered_at": getattr(event, "delivered_at", None),
                "read_at": getattr(event, "read_at", None),
            }
        elif fallback_sent_flag:
            return {"status": "SENT", "sent": True, "wamid": None, "failure_reason": None, "suppression_reason": None, "provider_error_code": None, "retryable": True, "timestamp": None}
        elif fallback_status and str(fallback_status).upper() != "NOT_CREATED":
            stat = str(fallback_status).upper()
            supp_reason = _resolve_channel_suppression(channel_name)[1] if stat in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "SKIPPED_OPT_OUT", "SKIPPED_HISTORICAL") else None
            return {"status": stat, "sent": stat in ("SENT", "DELIVERED", "READ", "COMPLETED"), "wamid": None, "failure_reason": None, "suppression_reason": supp_reason, "provider_error_code": None, "retryable": True, "timestamp": None}
        else:
            derived_st, derived_reason = _resolve_channel_suppression(channel_name)
            if derived_st:
                return {"status": derived_st, "sent": False, "wamid": None, "failure_reason": None, "suppression_reason": derived_reason, "provider_error_code": None, "retryable": False, "timestamp": None}
            return {"status": "NOT_SENT", "sent": False, "wamid": None, "failure_reason": None, "suppression_reason": None, "provider_error_code": None, "retryable": True, "timestamp": None}

    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc)
    cooldown_active = False
    next_retry_iso = None
    if getattr(lead, "next_retry_at", None):
        retry_time = lead.next_retry_at if lead.next_retry_at.tzinfo else lead.next_retry_at.replace(tzinfo=timezone.utc)
        cooldown_active = (now_utc < retry_time)
        next_retry_iso = retry_time.isoformat()

    wa_state = _resolve_state(wa_ev, lead.welcome_whatsapp_sent, lead.whatsapp_status, channel_name="whatsapp")
    wa_state["next_retry_at"] = next_retry_iso
    wa_state["provider_retry_blocked"] = getattr(lead, "provider_retry_blocked", False)
    wa_state["cooldown_active"] = cooldown_active
    wa_state["greeting_delivered_at"] = lead.greeting_delivered_at.isoformat() if getattr(lead, "greeting_delivered_at", None) else None

    return {
        "welcome_whatsapp": wa_state,
        "welcome_email": _resolve_state(email_ev, lead.welcome_email_sent, lead.email_status, channel_name="email"),
        "crm_notification": _resolve_state(crm_ev, lead.notification_sent, None, channel_name="crm_group"),
    }


def get_communication_event_by_wamid(
    db: Session, wamid: str
) -> Optional[models.CommunicationEvent]:
    """Look up a CommunicationEvent by its Meta WhatsApp WAMID."""
    if not wamid:
        return None
    return (
        db.query(models.CommunicationEvent)
        .filter(models.CommunicationEvent.wamid == wamid)
        .first()
    )


def get_lead_timeline(
    db: Session, lead_id: int
) -> List[schemas.TimelineItem]:
    """
    Build a unified, chronologically-sorted communication timeline for a lead.

    Merges:
      • communication_events  → WELCOME_WHATSAPP, WELCOME_EMAIL, CRM_NOTIFICATION, FOLLOW_UP
      • conversations         → INBOUND_WHATSAPP + AI_RESPONSE pairs
    """
    items: List[schemas.TimelineItem] = []

    # ── Communication events ────────────────────────────────────────────────
    comm_events = get_communication_events_by_lead(db, lead_id)
    existing_wamids = {ev.wamid for ev in comm_events if ev.wamid}
    live_customer_ids = set()
    active_customer_ids = set()
    durable_pending = False
    try:
        from app.services.outbound_queue import get_outbound_queue
        _oq = get_outbound_queue()
        live_customer_ids = _oq.get_live_customer_event_ids()
        active_customer_ids = set(_oq._active_customer_event_ids)
        email_q_status = None
        notif_q_status = None
        ep_row = (
            db.query(models.EmailPacingQueue)
            .filter(models.EmailPacingQueue.lead_id == lead_id)
            .first()
        )
        if ep_row:
            email_q_status = str(ep_row.status or "").upper()
        nq_row = (
            db.query(models.LeadGroupNotificationQueue)
            .filter(models.LeadGroupNotificationQueue.lead_id == lead_id)
            .order_by(models.LeadGroupNotificationQueue.id.desc())
            .first()
        )
        if nq_row:
            notif_q_status = str(nq_row.status or "").upper()
        durable_pending = (
            db.query(models.LeadCommunicationQueue)
            .filter(
                models.LeadCommunicationQueue.lead_id == lead_id,
                models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING"]),
            )
            .first()
            is not None
        )
    except Exception:
        pass
    for ev in comm_events:
        is_ret = True
        if getattr(ev, "provider_error_code", None):
            from app.services.provider_error_classifier import MetaErrorClassifier
            c_info = MetaErrorClassifier.classify(
                ev.provider_error_code,
                getattr(ev, "provider_error_message", None) or getattr(ev, "failure_reason", None) or "",
            )
            is_ret = c_info.is_retryable
        ev_status_upper = str(ev.delivery_status or "").upper()
        if ev_status_upper in ("QUEUED", "PROCESSING", "SCHEDULED") and ev.channel == "whatsapp":
            if ev.id in active_customer_ids:
                ev_queue_state = "PROCESSING_ACTIVE"
            elif ev.id in live_customer_ids:
                ev_queue_state = "LIVE_QUEUED"
            elif durable_pending and ev.message_type in ("WELCOME_WHATSAPP", "template"):
                ev_queue_state = "LIVE_DURABLE_QUEUE"
            else:
                ev_queue_state = "STALE_QUEUED"
        elif ev_status_upper in ("QUEUED", "PROCESSING", "SCHEDULED") and ev.channel == "email":
            if email_q_status == "PROCESSING":
                ev_queue_state = "PROCESSING_ACTIVE"
            elif email_q_status in ("QUEUED", "SCHEDULED"):
                ev_queue_state = "LIVE_DURABLE_QUEUE"
            else:
                ev_queue_state = "STALE_QUEUED"
        elif ev_status_upper in ("QUEUED", "PROCESSING", "SCHEDULED") and ev.channel == "crm_group":
            if notif_q_status == "PROCESSING":
                ev_queue_state = "PROCESSING_ACTIVE"
            elif notif_q_status == "PENDING":
                ev_queue_state = "LIVE_DURABLE_QUEUE"
            else:
                ev_queue_state = "STALE_QUEUED"
        else:
            ev_queue_state = ev_status_upper or None
        items.append(
            schemas.TimelineItem(
                id=ev.id,
                item_type=ev.message_type,
                channel=ev.channel,
                direction="outbound",
                timestamp=ev.created_at,
                message=ev.message,
                subject=ev.subject,
                recipient=ev.recipient,
                delivery_status=ev.delivery_status,
                provider_status=getattr(ev, "provider_status", None),
                provider_error_code=getattr(ev, "provider_error_code", None),
                provider_error_title=getattr(ev, "provider_error_title", None),
                provider_error_message=getattr(ev, "provider_error_message", None),
                provider_error_details=getattr(ev, "provider_error_details", None),
                failure_timestamp=getattr(ev, "failure_timestamp", None),
                delivered_at=getattr(ev, "delivered_at", None),
                read_at=getattr(ev, "read_at", None),
                template_name=ev.template_name,
                template_params=getattr(ev, "template_params", None),
                wamid=ev.wamid,
                failure_reason=ev.failure_reason,
                suppression_reason=getattr(ev, "suppression_reason", None),
                queue_state=ev_queue_state,
                scheduled_at=getattr(ev, "scheduled_at", None),
                retry_count=ev.retry_count or 0,
                retryable=is_ret,
                sent_at=ev.sent_at,
                source_table="communication_events",
            )
        )

    # ── Conversations (inbound customer messages + AI responses) ───────────
    conversations = get_conversations_by_lead(db, lead_id, limit=500)
    for conv in conversations:
        direction = (conv.direction or "incoming").lower()
        if direction == "incoming":
            # Inbound customer message
            items.append(
                schemas.TimelineItem(
                    id=conv.id * 10,        # synthetic unique id to avoid collision
                    item_type="INBOUND_WHATSAPP",
                    channel="whatsapp",
                    direction="inbound",
                    timestamp=conv.timestamp,
                    message=conv.message,
                    sender=conv.lead_id if isinstance(conv.lead_id, str) else str(conv.lead_id),
                    wamid=conv.whatsapp_message_id,
                    source_table="conversations",
                )
            )
            # Outbound AI response
            if conv.response:
                items.append(
                    schemas.TimelineItem(
                        id=conv.id * 10 + 1,
                        item_type="AI_RESPONSE",
                        channel="whatsapp",
                        direction="outbound",
                        timestamp=conv.timestamp,
                        message=conv.response,
                        delivery_status="sent",
                        wamid=conv.whatsapp_message_id,
                        source_table="conversations",
                    )
                )
        else:
            # Outbound conversation item (e.g. template greeting or manual message)
            # If already captured by communication_events (e.g. via wamid), skip to avoid duplicate bubbles
            if conv.whatsapp_message_id and conv.whatsapp_message_id in existing_wamids:
                continue

            items.append(
                schemas.TimelineItem(
                    id=conv.id * 10,
                    item_type="OUTBOUND_WHATSAPP",
                    channel="whatsapp",
                    direction="outbound",
                    timestamp=conv.timestamp,
                    message=conv.message or conv.response,
                    delivery_status="sent",
                    wamid=conv.whatsapp_message_id,
                    source_table="conversations",
                )
            )

    # ── Active Follow-Up Schedules (PENDING / DEFERRED_WINDOW_CLOSED) ────────
    comm_types = {ev.message_type for ev in comm_events if ev.message_type}
    fu_schedules = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == lead_id,
            models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED_WINDOW_CLOSED", "PROCESSING"]),
        )
        .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
        .all()
    )
    for fu in fu_schedules:
        # Check if already has a communication event (e.g. INITIAL_5M or INITIAL_5M_TEXT)
        if fu.followup_type in comm_types or f"{fu.followup_type}_TEXT" in comm_types:
            continue

        ts = fu.next_eligible_check_at or fu.scheduled_at or fu.created_at
        if ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)

        from app.services.business_hours import _IST_TZ

        def _to_ist(dt):
            if not dt:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(_IST_TZ)

        ts_ist = _to_ist(ts)
        intended_ist = _to_ist(fu.intended_at)
        scheduled_ist = _to_ist(fu.scheduled_at)
        recheck_ist = _to_ist(fu.next_eligible_check_at)

        display_status = "Scheduled"
        eval_parts = []
        if fu.status == "DEFERRED_WINDOW_CLOSED":
            display_status = "DEFERRED_WINDOW_CLOSED"
            eval_parts.append("Status: Waiting for WhatsApp session")
            if recheck_ist:
                eval_parts.append(f"Next evaluation: {recheck_ist.strftime('%I:%M %p IST')}")
            elif scheduled_ist:
                eval_parts.append(f"Next valid dispatch: {scheduled_ist.strftime('%I:%M %p IST')}")
        elif fu.status == "PROCESSING":
            display_status = "QUEUED"
            eval_parts.append("Status: Queued for dispatch")
            if ts_ist:
                eval_parts.append(f"Processing: {ts_ist.strftime('%I:%M %p IST')}")
        else:
            display_status = "Scheduled"
            if intended_ist and scheduled_ist and abs((scheduled_ist - intended_ist).total_seconds()) > 60:
                eval_parts.append(f"Intended: {intended_ist.strftime('%I:%M %p IST')}")
                eval_parts.append(f"Next valid dispatch: {scheduled_ist.strftime('%I:%M %p IST')} (Normalized: outside business hours)")
            else:
                if scheduled_ist:
                    eval_parts.append(f"Next valid dispatch: {scheduled_ist.strftime('%I:%M %p IST')}")
                elif ts_ist:
                    eval_parts.append(f"Next evaluation: {ts_ist.strftime('%I:%M %p IST')}")

        eval_str = " | ".join(eval_parts) if eval_parts else (f"Next evaluation: {ts_ist.strftime('%I:%M %p IST')}" if ts_ist else "")
        items.append(
            schemas.TimelineItem(
                id=fu.id * 1000 + 7,
                item_type=fu.followup_type,
                channel="whatsapp",
                direction="outbound",
                timestamp=ts or datetime.now(timezone.utc),
                message=eval_str,
                delivery_status=display_status,
                template_name=None,
                intended_at=fu.intended_at,
                scheduled_at=fu.scheduled_at,
                next_eligible_check_at=fu.next_eligible_check_at,
                defer_reason=fu.defer_reason,
                source_table="lead_followup_schedule",
            )
        )

    # Sort all items by UTC-normalized timestamp ascending (prevents naive/aware TypeError)
    items.sort(
        key=lambda x: (
            x.timestamp.replace(tzinfo=timezone.utc)
            if x.timestamp.tzinfo is None
            else x.timestamp.astimezone(timezone.utc)
        )
    )
    return items


# ── TeleCRM Sync State helpers ────────────────────────────────────────────

def get_sync_state(db: Session) -> Optional[models.TeleCRMSyncState]:
    """Get the current TeleCRM sync state (single row, id=1)."""
    return db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()


def update_sync_state(db: Session, **updates) -> models.TeleCRMSyncState:
    """
    Update the TeleCRM sync state record.

    Creates the record if it doesn't exist.
    """
    state = get_sync_state(db)
    if state is None:
        state = models.TeleCRMSyncState(id=1)
        db.add(state)

    for key, value in updates.items():
        setattr(state, key, value)

    db.commit()
    db.refresh(state)
    return state


# ── Campaign Drip Helpers ──────────────────────────────────────────────────

def mark_campaign_day_sent(
    db: Session,
    lead_db_id: int,
    day: int,
) -> Optional[models.Lead]:
    """
    Record that a campaign day message was sent to a lead.

    Only advances campaign_day_sent forward (never backwards).
    Also stamps campaign_started_at on the first call (day == 1).

    Parameters
    ----------
    day : Campaign day number (1, 2, 3, 5, or 7).
    """
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        if db_lead.campaign_day_sent < day:
            db_lead.campaign_day_sent = day
        if day == 1 and db_lead.campaign_started_at is None:
            db_lead.campaign_started_at = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(db_lead)
    return db_lead


def get_leads_for_campaign(db: Session) -> List[models.Lead]:
    """
    Return all live leads eligible for fresh lead campaign follow-up evaluation.

    Criteria:
      - campaign_started_at IS NOT NULL
      - historical_import = False (GAP-2: historical leads never receive automated campaigns)
      - created_at >= settings.FOLLOWUP_ACTIVATION_CUTOFF
      - opted_out = False
    """
    from app.config import settings
    cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    try:
        cutoff_dt = datetime.fromisoformat(cutoff_str)
        if cutoff_dt.tzinfo is None:
            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
    except Exception:
        cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

    return (
        db.query(models.Lead)
        .filter(
            models.Lead.campaign_started_at.isnot(None),
            models.Lead.historical_import == False,
            models.Lead.opted_out == False,
            models.Lead.created_at >= cutoff_dt,
            or_(
                models.Lead.whatsapp_status.is_(None),
                ~models.Lead.whatsapp_status.in_(["FAILED", "DEAD_LETTER"]),
            ),
        )
        .all()
    )


def get_leads_for_presentation_followup(db: Session) -> List[models.Lead]:
    """
    Return active live leads in 'presentation scheduled' status eligible for scheduled follow-up reminders.
    """
    from app.config import settings
    cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    try:
        cutoff_dt = datetime.fromisoformat(cutoff_str)
        if cutoff_dt.tzinfo is None:
            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
    except Exception:
        cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

    return (
        db.query(models.Lead)
        .filter(
            models.Lead.status.ilike("%presentation%"),
            models.Lead.historical_import == False,
            models.Lead.opted_out == False,
            models.Lead.created_at >= cutoff_dt,
            or_(
                models.Lead.whatsapp_status.is_(None),
                ~models.Lead.whatsapp_status.in_(["FAILED", "DEAD_LETTER"]),
            ),
        )
        .all()
    )


def get_leads_for_fee_pending_followup(db: Session) -> List[models.Lead]:
    """
    Return active live leads in 'fee pending' status eligible for fee follow-up reminders.
    """
    from app.config import settings
    cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    try:
        cutoff_dt = datetime.fromisoformat(cutoff_str)
        if cutoff_dt.tzinfo is None:
            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
    except Exception:
        cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

    return (
        db.query(models.Lead)
        .filter(
            or_(
                models.Lead.status.ilike("%fee%"),
                models.Lead.status.ilike("%payment%"),
            ),
            models.Lead.historical_import == False,
            models.Lead.opted_out == False,
            models.Lead.created_at >= cutoff_dt,
            or_(
                models.Lead.whatsapp_status.is_(None),
                ~models.Lead.whatsapp_status.in_(["FAILED", "DEAD_LETTER"]),
            ),
        )
        .all()
    )


def get_conversation_by_message_id(db: Session, message_id: str) -> Optional[models.Conversation]:
    """Look up a conversation record by unique WhatsApp message ID."""
    if not message_id:
        return None
    return (
        db.query(models.Conversation)
        .filter(models.Conversation.whatsapp_message_id == message_id)
        .first()
    )


def check_and_set_idempotency_key(db: Session, key: str) -> bool:
    """
    Atomically check and persist an idempotency key.
    Returns True if key was newly stored, False if duplicate.
    """
    try:
        if db.bind and "postgresql" in str(db.bind.url):
            from sqlalchemy.dialects.postgresql import insert
            stmt = (
                insert(models.IdempotencyKey)
                .values(key=key)
                .on_conflict_do_nothing(index_elements=['key'])
                .returning(models.IdempotencyKey.id)
            )
            res = db.execute(stmt).scalar()
            db.commit()
            return res is not None
    except Exception:
        db.rollback()

    try:
        exists = db.query(models.IdempotencyKey).filter(models.IdempotencyKey.key == key).first()
        if exists:
            return False
        
        db_key = models.IdempotencyKey(key=key)
        db.add(db_key)
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False


def has_sent_email(db: Session, lead_id: int, campaign_type: str = "welcome", template_version: str = "2.0") -> bool:
    """Check if an email send record exists in SentEmail table."""
    try:
        with db.begin_nested():
            exists = db.query(models.SentEmail).filter(
                models.SentEmail.lead_id == lead_id,
                models.SentEmail.campaign_type == campaign_type,
                models.SentEmail.template_version == template_version
            ).first()
            return exists is not None
    except Exception:
        return False


def record_sent_email(db: Session, lead_id: int, campaign_type: str = "welcome", template_version: str = "2.0") -> bool:
    """Record that an email was successfully sent via SMTP."""
    try:
        exists = db.query(models.SentEmail).filter(
            models.SentEmail.lead_id == lead_id,
            models.SentEmail.campaign_type == campaign_type,
            models.SentEmail.template_version == template_version
        ).first()
        if exists:
            return True
        db_email = models.SentEmail(
            lead_id=lead_id,
            campaign_type=campaign_type,
            template_version=template_version
        )
        db.add(db_email)
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False


def get_sent_email(db: Session, lead_id: int, campaign_type: str = "welcome", template_version: str = "2.0") -> Optional[models.SentEmail]:
    """Get the SentEmail record for a lead and campaign if it exists."""
    try:
        with db.begin_nested():
            return db.query(models.SentEmail).filter(
                models.SentEmail.lead_id == lead_id,
                models.SentEmail.campaign_type == campaign_type,
                models.SentEmail.template_version == template_version
            ).first()
    except Exception:
        return None


def update_or_record_sent_email(db: Session, lead_id: int, campaign_type: str = "welcome", template_version: str = "2.0") -> bool:
    """Record or update that an email was successfully sent, updating sent_at timestamp."""
    try:
        exists = db.query(models.SentEmail).filter(
            models.SentEmail.lead_id == lead_id,
            models.SentEmail.campaign_type == campaign_type,
            models.SentEmail.template_version == template_version
        ).first()
        now_utc = datetime.now(tz=timezone.utc)
        if exists:
            exists.sent_at = now_utc
            db.commit()
            return True
        db_email = models.SentEmail(
            lead_id=lead_id,
            campaign_type=campaign_type,
            template_version=template_version,
            sent_at=now_utc
        )
        db.add(db_email)
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False


def check_and_set_sent_email(db: Session, lead_id: int, campaign_type: str, template_version: str) -> bool:
    """
    Ensure email sends are idempotent. Returns True if this is a fresh email send,
    and False if this email was already successfully recorded as sent.
    """
    if has_sent_email(db, lead_id, campaign_type, template_version):
        return False
    return record_sent_email(db, lead_id, campaign_type, template_version)


def acquire_job_lock(db: Session, lock_key: str, ttl_seconds: int = 600) -> bool:
    """
    Acquire a named lock in the database. Returns True on success, False if already locked.
    Includes TTL auto-expiry check for stale locks.
    """
    now = datetime.now(tz=timezone.utc)
    try:
        existing = db.query(models.JobLock).filter(models.JobLock.lock_key == lock_key).first()
        if existing:
            is_expired = False
            if existing.expires_at and existing.expires_at < now:
                is_expired = True
            elif existing.acquired_at:
                acq = existing.acquired_at
                if acq.tzinfo is None:
                    acq = acq.replace(tzinfo=timezone.utc)
                if (now - acq).total_seconds() > ttl_seconds:
                    is_expired = True

            if is_expired:
                db.delete(existing)
                db.commit()
            else:
                return False

        expires_at = now + timedelta(seconds=ttl_seconds)
        db_lock = models.JobLock(lock_key=lock_key, acquired_at=now, expires_at=expires_at)
        db.add(db_lock)
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False


def release_job_lock(db: Session, lock_key: str) -> None:
    """Release a named lock in the database."""
    try:
        db.query(models.JobLock).filter(models.JobLock.lock_key == lock_key).delete()
        db.commit()
    except Exception:
        db.rollback()


def update_conversation_state(db: Session, lead_db_id: int, next_state: str) -> Optional[models.Lead]:
    """Transition a lead to a new state in the greeting state machine."""
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        prev_state = db_lead.conversation_state or "NEW"
        if prev_state != next_state:
            db_lead.conversation_state = next_state
            db.commit()
            db.refresh(db_lead)
            import logging
            logger = logging.getLogger(__name__)
            logger.info(
                f"CONVERSATION_STATE_TRANSITION | lead_id={lead_db_id} | "
                f"previous_state={prev_state} | new_state={next_state} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
            )
    return db_lead


# ── Email Threading & Deduplication CRUD ──────────────────────────────────────

def get_lead_by_email(db: Session, email: str) -> Optional[models.Lead]:
    """
    Look up a lead by email address (case-insensitive).
    Returns the first match or None.
    """
    if not email:
        return None
    email_lower = email.strip().lower()
    return (
        db.query(models.Lead)
        .filter(models.Lead.email.ilike(email_lower))
        .first()
    )


def get_email_thread_by_message_id(db: Session, message_id: str) -> Optional[models.EmailThread]:
    """
    Find an email thread that contains the given Message-ID (either as
    first_message_id or within the references_chain).
    """
    if not message_id:
        return None
    thread = (
        db.query(models.EmailThread)
        .filter(models.EmailThread.first_message_id == message_id)
        .first()
    )
    if thread:
        return thread
    # Also search references chain
    thread = (
        db.query(models.EmailThread)
        .filter(models.EmailThread.references_chain.contains(message_id))
        .first()
    )
    return thread


def get_email_thread_by_lead_and_subject(
    db: Session,
    lead_id: int,
    subject_norm: str,
) -> Optional[models.EmailThread]:
    """
    Find an email thread for a lead by normalised subject.
    Used as fallback when RFC headers are unavailable.
    """
    if not subject_norm:
        return None
    return (
        db.query(models.EmailThread)
        .filter(
            models.EmailThread.lead_id == lead_id,
            models.EmailThread.subject_norm == subject_norm.strip().lower(),
        )
        .order_by(models.EmailThread.created_at.desc())
        .first()
    )


def create_email_thread(
    db: Session,
    lead_id: int,
    thread_id: str,
    subject: str,
    subject_norm: str,
    first_message_id: str,
    email_address: str,
) -> models.EmailThread:
    """Create a new email thread record."""
    thread = models.EmailThread(
        lead_id=lead_id,
        thread_id=thread_id,
        subject=subject,
        subject_norm=subject_norm,
        first_message_id=first_message_id,
        last_message_id=first_message_id,
        references_chain=first_message_id,
        email_address=email_address,
        turn_count=0,
    )
    db.add(thread)
    db.commit()
    db.refresh(thread)
    return thread


def update_email_thread(
    db: Session,
    thread: models.EmailThread,
    new_message_id: str,
) -> models.EmailThread:
    """
    Update the thread with a new message ID — appends to references_chain
    and updates last_message_id and turn_count.
    """
    existing_refs = thread.references_chain or ""
    if new_message_id not in existing_refs:
        thread.references_chain = (existing_refs + " " + new_message_id).strip()
    thread.last_message_id = new_message_id
    thread.turn_count = (thread.turn_count or 0) + 1
    from datetime import datetime, timezone
    thread.updated_at = datetime.now(tz=timezone.utc)
    db.commit()
    db.refresh(thread)
    return thread


def is_email_already_processed(db: Session, message_id: str, email_hash: str) -> bool:
    """
    Return True if this inbound email has already been processed.
    Checks both Message-ID (authoritative) and hash (fallback for malformed IDs).
    """
    if message_id:
        exists = (
            db.query(models.InboundEmailLog)
            .filter(models.InboundEmailLog.message_id == message_id)
            .first()
        )
        if exists:
            return True
    if email_hash:
        exists = (
            db.query(models.InboundEmailLog)
            .filter(models.InboundEmailLog.email_hash == email_hash)
            .first()
        )
        if exists:
            return True
    return False


def mark_email_processed(
    db: Session,
    message_id: str,
    email_hash: str,
    lead_id: Optional[int] = None,
    thread_id: Optional[str] = None,
    status: str = "processed",
    error: Optional[str] = None,
) -> models.InboundEmailLog:
    """
    Record that an inbound email has been processed (or failed/skipped).
    Call BEFORE starting AI processing to prevent concurrent duplicates,
    then call again after completion to update status if needed.
    """
    try:
        log = models.InboundEmailLog(
            message_id=message_id,
            email_hash=email_hash,
            lead_id=lead_id,
            thread_id=thread_id,
            status=status,
            error=error,
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        return log
    except Exception:
        db.rollback()
        # If unique constraint violation, fetch existing
        existing = (
            db.query(models.InboundEmailLog)
            .filter(models.InboundEmailLog.message_id == message_id)
            .first()
        )
        return existing


# ── Awareness Email Follow-up Sequence CRUD ────────────────────────────────────

# Stage schedule: stage → days after lead creation (Day 0)
_AWARENESS_STAGE_DAYS = {
    0: 0,   # Immediate (Day 0)
    1: 1,   # Day 1 (Follow-up 1 - Personal Follow-up)
    2: 2,   # Day 2 (Follow-up 2 - Follow-up)
    3: 3,   # Day 3 (Follow-up 3 - Awareness 3)
    4: 4,   # Day 4 (Follow-up 4 - Awareness Final Follow-up)
}

_AWARENESS_TEMPLATE_NAMES = {
    0: "First Awareness",
    1: "AW Follow up 1",
    2: "AW Follow up 2",
    3: "AW Follow up 3",
    4: "AW Follow up 4 (Final Closure)",
}

_IST_OFFSET_HOURS = 5
_IST_OFFSET_MINUTES = 30


def _compute_scheduled_at_ist(
    base_utc: datetime,
    days_offset: int,
    window_start_hour: int = 9,
    window_end_hour: int = 21,
) -> datetime:
    """
    Compute the UTC timestamp at which a follow-up should be sent.

    Logic:
      1. Add days_offset to base_utc → target day (UTC)
      2. Convert to IST (UTC+5:30)
      3. If IST time is before window_start_hour → schedule at window_start_hour IST that day
      4. If IST time is after window_end_hour   → schedule at window_start_hour IST next day
      5. Otherwise keep as-is (within window)
      6. Convert scheduled IST time back to UTC for storage
    """
    from datetime import timedelta

    ist_offset = timedelta(hours=_IST_OFFSET_HOURS, minutes=_IST_OFFSET_MINUTES)

    # Target UTC time: base + days
    target_utc = base_utc + timedelta(days=days_offset)

    # Convert to IST
    target_ist = target_utc + ist_offset

    h = target_ist.hour

    if h < window_start_hour:
        # Before window — schedule at window_start_hour IST same day
        scheduled_ist = target_ist.replace(
            hour=window_start_hour, minute=0, second=0, microsecond=0
        )
    elif h >= window_end_hour:
        # After window — schedule at window_start_hour IST next day
        next_day = target_ist + timedelta(days=1)
        scheduled_ist = next_day.replace(
            hour=window_start_hour, minute=0, second=0, microsecond=0
        )
    else:
        # Within window — keep the exact time
        scheduled_ist = target_ist

    # Convert back to UTC
    scheduled_utc = scheduled_ist - ist_offset
    # Ensure timezone-aware UTC
    return scheduled_utc.replace(tzinfo=timezone.utc) if scheduled_utc.tzinfo is None else scheduled_utc


def create_awareness_followup_sequence(
    db: Session,
    lead_id: int,
    lead_created_at: datetime,
    window_start_hour: int = 9,
    window_end_hour: int = 21,
) -> List[models.LeadEmailFollowup]:
    """
    Seed all 5 awareness follow-up rows for a newly created lead.

    Uses INSERT … ON CONFLICT DO NOTHING for idempotency — calling this
    more than once for the same lead_id is safe.

    Parameters
    ----------
    lead_id          : DB lead PK.
    lead_created_at  : UTC timestamp of lead creation (used as Day 0 base).
    window_start_hour: IST hour for send-window start (default: 9).
    window_end_hour  : IST hour for send-window end   (default: 21).
    """
    rows = []
    base_utc = lead_created_at.replace(tzinfo=timezone.utc) if lead_created_at.tzinfo is None else lead_created_at

    for stage in range(5):
        days_offset = _AWARENESS_STAGE_DAYS[stage]
        scheduled_at = _compute_scheduled_at_ist(
            base_utc, days_offset, window_start_hour, window_end_hour
        )
        template_name = _AWARENESS_TEMPLATE_NAMES[stage]

        # Check if already exists (idempotency)
        existing = (
            db.query(models.LeadEmailFollowup)
            .filter(
                models.LeadEmailFollowup.lead_id == lead_id,
                models.LeadEmailFollowup.stage   == stage,
            )
            .first()
        )
        if existing:
            rows.append(existing)
            continue

        row = models.LeadEmailFollowup(
            lead_id=lead_id,
            stage=stage,
            template_name=template_name,
            scheduled_at=scheduled_at,
            status="pending",
        )
        db.add(row)
        rows.append(row)

    try:
        db.commit()
        for row in rows:
            db.refresh(row)
    except Exception:
        db.rollback()

    return rows


def auto_seed_missing_awareness_sequences_with_skipped(
    db: Session,
    window_start_hour: int = 9,
    window_end_hour: int = 21,
    skip_lead_ids: Optional[set] = None,
    batch_limit: int = 200,
) -> tuple[int, list[int]]:
    """
    Find non-historical, potentially eligible leads that have a valid email address
    but no awareness follow-up rows, and seed the full 5-stage sequence for them.

    Applies SQL-level pre-filters for obvious exclusions, honors `skip_lead_ids`
    (caller TTL cache for previously evaluated ineligible leads), and bounds batch size
    so repeated scheduler cycles never scan or log-spam the full table.

    Returns (seeded_count, newly_skipped_lead_ids).
    """
    from app.config import settings
    from app.utils.comm_utils import validate_email

    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        return 0, []

    cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    try:
        cutoff_dt = datetime.fromisoformat(cutoff_str)
        if cutoff_dt.tzinfo is None:
            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
    except Exception:
        cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

    # Find leads that do not have any rows in lead_email_followups
    existing_lead_ids_subquery = (
        db.query(models.LeadEmailFollowup.lead_id)
        .distinct()
        .subquery()
    )

    query = db.query(models.Lead).filter(
        models.Lead.historical_import.isnot(True),
        models.Lead.is_duplicate.isnot(True),
        models.Lead.canonical_lead_id.is_(None),
        models.Lead.opted_out.isnot(True),
        models.Lead.marketing_opted_out.isnot(True),
        models.Lead.email_opted_out.isnot(True),
        models.Lead.handoff_active.isnot(True),
        models.Lead.consultation_requested.isnot(True),
        models.Lead.email.isnot(None),
        models.Lead.email != "",
        models.Lead.created_at >= cutoff_dt,
        ~models.Lead.id.in_(db.query(existing_lead_ids_subquery.c.lead_id)),
    )
    if hasattr(models.Lead, "deleted"):
        query = query.filter(models.Lead.deleted.isnot(True))
    if skip_lead_ids:
        # Avoid giant IN clauses on very large caches
        skip_list = list(skip_lead_ids)[:2000]
        query = query.filter(~models.Lead.id.in_(skip_list))

    leads_missing_sequences = (
        query.order_by(models.Lead.id.desc())
        .limit(max(1, int(batch_limit)))
        .all()
    )

    from app.services.awareness_eligibility import awareness_ineligibility_reason

    seeded_count = 0
    skipped_ids: list[int] = []
    for lead in leads_missing_sequences:
        reason = awareness_ineligibility_reason(lead, db=db)
        if reason is not None:
            skipped_ids.append(lead.id)
            if not skip_lead_ids or lead.id not in skip_lead_ids:
                logger.info(
                    "AWARENESS_SEED_SKIP | lead_id=%s | reason=%s",
                    lead.id, reason,
                )
            continue

        if lead.email and validate_email(lead.email):
            base_utc = lead.created_at or datetime.now(tz=timezone.utc)
            create_awareness_followup_sequence(
                db,
                lead_id=lead.id,
                lead_created_at=base_utc,
                window_start_hour=window_start_hour,
                window_end_hour=window_end_hour,
            )
            seeded_count += 1
        else:
            skipped_ids.append(lead.id)

    return seeded_count, skipped_ids


def auto_seed_missing_awareness_sequences(
    db: Session,
    window_start_hour: int = 9,
    window_end_hour: int = 21,
) -> int:
    """
    Find all non-historical leads that have a valid email address but no
    awareness follow-up rows, and seed the full 5-stage sequence for them.

    Safe and idempotent. Returns the count of leads for which sequences were seeded.
    """
    seeded_count, _ = auto_seed_missing_awareness_sequences_with_skipped(
        db,
        window_start_hour=window_start_hour,
        window_end_hour=window_end_hour,
        batch_limit=500,
    )
    return seeded_count


def get_due_awareness_followups(
    db: Session,
) -> List[models.LeadEmailFollowup]:
    """
    Return all pending awareness follow-up rows where scheduled_at <= now (UTC),
    enforcing strict sequential stage progression.

    A stage N > 0 is only due if stage N - 1 has already been sent.
    Only the lowest pending due stage per lead is returned per cycle.

    GAP-3: Joins against the leads table to exclude historical imports.
    """
    from app.config import settings
    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        return []

    cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    try:
        cutoff_dt = datetime.fromisoformat(cutoff_str)
        if cutoff_dt.tzinfo is None:
            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
    except Exception:
        cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

    now_utc = datetime.now(tz=timezone.utc)
    candidates = (
        db.query(models.LeadEmailFollowup)
        .join(models.Lead, models.Lead.id == models.LeadEmailFollowup.lead_id)
        .filter(
            models.LeadEmailFollowup.status      == "pending",
            models.LeadEmailFollowup.sent_at.is_(None),
            models.LeadEmailFollowup.scheduled_at <= now_utc,
            models.Lead.historical_import.isnot(True),  # GAP-3 guard: exclude historical imports
            models.Lead.created_at >= cutoff_dt,
        )
        .order_by(models.LeadEmailFollowup.stage.asc(), models.LeadEmailFollowup.scheduled_at.asc())
        .all()
    )

    from app.services.awareness_eligibility import awareness_ineligibility_reason

    if candidates:
        candidate_lead_ids = {c.lead_id for c in candidates}
        replied_lead_ids = {
            lead_id
            for (lead_id,) in db.query(models.LeadEmailFollowup.lead_id)
            .filter(
                models.LeadEmailFollowup.lead_id.in_(candidate_lead_ids),
                or_(
                    models.LeadEmailFollowup.replied.is_(True),
                    models.LeadEmailFollowup.replied_at.isnot(None),
                ),
            )
            .distinct()
            .all()
        }

        eligible_candidates = []
        for candidate in candidates:
            reason = awareness_ineligibility_reason(candidate.lead, db=db)
            if candidate.lead_id in replied_lead_ids:
                logger.info(
                    "AWARENESS_DUE_SKIP | followup_id=%s | lead_id=%s | reason=awareness_reply_recorded",
                    candidate.id, candidate.lead_id,
                )
                continue
            if reason is not None:
                logger.info(
                    "AWARENESS_DUE_SKIP | followup_id=%s | lead_id=%s | reason=%s",
                    candidate.id, candidate.lead_id, reason,
                )
                continue
            eligible_candidates.append(candidate)

        candidates = eligible_candidates

    if not candidates:
        return []

    lead_ids = {c.lead_id for c in candidates}
    sent_stages = set(
        db.query(models.LeadEmailFollowup.lead_id, models.LeadEmailFollowup.stage)
        .filter(
            models.LeadEmailFollowup.lead_id.in_(lead_ids),
            models.LeadEmailFollowup.sent_at.isnot(None),
        )
        .all()
    )

    due_followups: List[models.LeadEmailFollowup] = []
    seen_leads = set()

    for row in candidates:
        if row.lead_id in seen_leads:
            continue

        if row.stage == 0:
            due_followups.append(row)
            seen_leads.add(row.lead_id)
        else:
            if (row.lead_id, row.stage - 1) in sent_stages:
                due_followups.append(row)
                seen_leads.add(row.lead_id)

    return due_followups



def mark_awareness_sent(
    db: Session,
    followup_id: int,
    sent_at: Optional[datetime] = None,
    is_final_stage: bool = False,
    lead_id: Optional[int] = None,
) -> Optional[models.LeadEmailFollowup]:
    """
    Mark a follow-up row as sent.

    If is_final_stage=True (Stage 4), also marks the lead status as
    'Closed – No Response' and updates the row to 'closed_no_response'.
    """
    row = db.query(models.LeadEmailFollowup).filter(
        models.LeadEmailFollowup.id == followup_id
    ).first()

    if row is None:
        return None

    actual_sent_at = sent_at or datetime.now(tz=timezone.utc)
    row.sent_at = actual_sent_at

    if is_final_stage:
        row.status = "closed_no_response"
        # Update lead status
        if lead_id:
            db_lead = get_lead(db, lead_id)
            if db_lead:
                db_lead.status = "Closed – No Response"
    else:
        row.status = "sent"

    try:
        db.commit()
        db.refresh(row)
    except Exception:
        db.rollback()

    return row


def mark_awareness_failed(
    db: Session,
    followup_id: int,
    reason: str,
    is_permanent: bool = False,
) -> Optional[models.LeadEmailFollowup]:
    """
    Mark an awareness follow-up row with failure status and reason.
    If is_permanent=True, sets status to 'failed_invalid_email', 'failed_auth', or 'failed_permanent'
    so it won't be picked up in future cycles.
    """
    row = db.query(models.LeadEmailFollowup).filter(
        models.LeadEmailFollowup.id == followup_id
    ).first()

    if row is None:
        return None

    if is_permanent:
        reason_lower = str(reason).lower()
        if "uncertain_timeout" in reason_lower:
            row.status = "uncertain_timeout"
        elif "invalid" in reason_lower or "recipient" in reason_lower:
            row.status = "failed_invalid_email"
        elif "auth" in reason_lower:
            row.status = "failed_auth"
        else:
            row.status = "failed_permanent"
        if hasattr(row, "error_detail"):
            row.error_detail = str(reason)[:500]
    else:
        # Transient failure — remains pending so it can be retried in a future cycle
        pass

    try:
        db.commit()
        db.refresh(row)
    except Exception:
        db.rollback()

    return row


def mark_awareness_replied(
    db: Session,
    lead_id: int,
) -> int:
    """
    Short-circuit the awareness sequence for a lead that has replied.

    Actions:
      • Flips the most recent 'sent' row to replied=True, replied_at=now
      • Marks all remaining 'pending' rows as 'skipped_replied'

    Returns the number of rows updated.
    Safe to call multiple times (idempotent).
    """
    now_utc = datetime.now(tz=timezone.utc)
    updated = 0

    rows = (
        db.query(models.LeadEmailFollowup)
        .filter(
            models.LeadEmailFollowup.lead_id == lead_id,
            models.LeadEmailFollowup.status.in_(["pending", "sent"]),
        )
        .order_by(models.LeadEmailFollowup.stage.asc())
        .all()
    )

    for row in rows:
        if row.status == "sent" and not row.replied:
            row.replied    = True
            row.replied_at = now_utc
            updated += 1
        elif row.status == "pending":
            row.status = "skipped_replied"
            updated += 1

    if updated:
        # Also update the lead's status
        db_lead = get_lead(db, lead_id)
        if db_lead and db_lead.status not in ("Enrolled", "Closed – No Response"):
            db_lead.status = "Replied"

        try:
            db.commit()
        except Exception:
            db.rollback()

    return updated


def get_awareness_status_for_lead(
    db: Session,
    lead_id: int,
) -> List[models.LeadEmailFollowup]:
    """Return all awareness follow-up rows for a lead, ordered by stage."""
    return (
        db.query(models.LeadEmailFollowup)
        .filter(models.LeadEmailFollowup.lead_id == lead_id)
        .order_by(models.LeadEmailFollowup.stage.asc())
        .all()
    )


def get_all_awareness_status(
    db: Session,
    skip: int = 0,
    limit: int = 100,
) -> List[models.Lead]:
    """
    Return leads that have at least one awareness follow-up row,
    ordered by most recently created first.
    Used for the admin dashboard table.
    """
    from sqlalchemy.orm import joinedload
    
    # 1. Get distinct lead IDs first to avoid DISTINCT on columns of type json
    lead_ids_subquery = (
        db.query(models.Lead.id)
        .join(
            models.LeadEmailFollowup,
            models.Lead.id == models.LeadEmailFollowup.lead_id,
        )
        .distinct()
        .subquery()
    )

    # 2. Join the distinct lead IDs subquery and fetch full Lead objects
    return (
        db.query(models.Lead)
        .join(lead_ids_subquery, models.Lead.id == lead_ids_subquery.c.id)
        .options(joinedload(models.Lead.email_followups))
        .order_by(models.Lead.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )


def mark_consultation_requested(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """Mark a lead's consultation_requested = True."""
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.consultation_requested = True
        db.commit()
        db.refresh(db_lead)
    return db_lead


def complete_handoff(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """Complete/Reset handoff state for a lead, enabling AI to resume."""
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.handoff_active = False
        db_lead.conversation_state = "ACTIVE_CONVERSATION"
        db_lead.handoff_reason = None
        db_lead.handoff_at = None
        db_lead.handoff_started_at = None
        db.commit()
        db.refresh(db_lead)
    return db_lead


def expire_handoff(db: Session, lead_db_id: int) -> Optional[models.Lead]:
    """Expire handoff state for a lead due to inactivity/timeout."""
    db_lead = get_lead(db, lead_db_id)
    if db_lead:
        db_lead.handoff_active = False
        db_lead.conversation_state = "ACTIVE_CONVERSATION"
        db_lead.handoff_reason = "HANDOFF_EXPIRED_TIMEOUT"
        db_lead.handoff_at = None
        db_lead.handoff_started_at = None
        db.commit()
        db.refresh(db_lead)
    return db_lead


# ── Lead Communication Queue CRUD ──────────────────────────────────────────


def enqueue_lead_communication(
    db: Session,
    lead_id: int,
    correlation_id: str,
    next_eligible_send_at: Optional[datetime] = None,
    ttl_hours: float = 24.0,
    priority: int = 1,
    *,
    commit: bool = True,
) -> models.LeadCommunicationQueue:
    """
    Atomically enqueue a lead into lead_communication_queue with FIFO position calculation.
    Idempotent: if lead is already in queue, returns existing record (and updates priority if higher).

    Parameters
    ----------
    priority : 1 = Fresh Lead (Highest, Immediate Execution), 2 = Recovery / Historical (Lowest).
    """
    existing = db.query(models.LeadCommunicationQueue).filter(
        models.LeadCommunicationQueue.lead_id == lead_id
    ).first()
    if existing:
        is_legacy_suppressed_completed = (
            existing.status == "COMPLETED"
            and str(existing.last_error or "").startswith("suppressed:")
        )
        if (
            (existing.status in ("SUPPRESSED", "CANCELLED", "SKIPPED_OPT_OUT") or is_legacy_suppressed_completed)
            and correlation_id.startswith("notif_greeting_")
        ):
            lead_obj = get_lead(db, lead_id)
            if (
                lead_obj is not None
                and not getattr(lead_obj, "historical_import", False)
                and not getattr(lead_obj, "deleted", False)
                and not getattr(lead_obj, "is_duplicate", False)
                and not getattr(lead_obj, "opted_out", False)
                and not getattr(lead_obj, "marketing_opted_out", False)
                and not getattr(lead_obj, "whatsapp_opted_out", False)
                and not getattr(lead_obj, "welcome_whatsapp_sent", False)
                and not getattr(lead_obj, "greeting_delivered_at", None)
            ):
                from app.services.consent_service import resolve_whatsapp_authorization
                if resolve_whatsapp_authorization(
                    db,
                    lead_obj,
                    lead_id=lead_id,
                    sync_persisted_evidence=commit,
                    request_id=correlation_id,
                ).allowed:
                    existing.correlation_id = correlation_id
                    existing.status = "PENDING"
                    existing.priority = priority
                    existing.attempts = 0
                    existing.last_error = None
                    existing.next_eligible_send_at = next_eligible_send_at
                    existing.expires_at = datetime.now(tz=timezone.utc) + timedelta(hours=ttl_hours)
                    existing.task_category = "GREETING"
                    existing.transport = "cloud_api"
                    db.commit() if commit else db.flush()
                    db.refresh(existing)
                    return existing
        if priority < getattr(existing, "priority", 1):
            existing.priority = priority
            db.commit() if commit else db.flush()
            db.refresh(existing)
        return existing

    # Calculate queue position within the same priority class
    current_count = db.query(models.LeadCommunicationQueue).filter(
        models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING"]),
        models.LeadCommunicationQueue.priority == priority,
    ).count()

    now_utc = datetime.now(tz=timezone.utc)
    expires_at = now_utc + timedelta(hours=ttl_hours)

    entry = models.LeadCommunicationQueue(
        lead_id=lead_id,
        correlation_id=correlation_id,
        status="PENDING",
        priority=priority,
        queue_position=current_count + 1,
        attempts=0,
        next_eligible_send_at=next_eligible_send_at,
        expires_at=expires_at,
        task_category="GREETING" if correlation_id.startswith("notif_greeting_") else "ONBOARDING",
        transport="cloud_api" if correlation_id.startswith("notif_greeting_") else "baileys",
    )
    db.add(entry)
    db.commit() if commit else db.flush()
    db.refresh(entry)

    return entry


def has_pending_fresh_leads(db: Session) -> bool:
    """Check if there are any fresh leads (priority=1) pending in the queue that are eligible to send."""
    now_utc = datetime.now(tz=timezone.utc)
    from sqlalchemy import or_
    count = (
        db.query(models.LeadCommunicationQueue)
        .filter(
            models.LeadCommunicationQueue.status == "PENDING",
            models.LeadCommunicationQueue.priority == 1,
            or_(
                models.LeadCommunicationQueue.next_eligible_send_at.is_(None),
                models.LeadCommunicationQueue.next_eligible_send_at <= now_utc,
            ),
        )
        .count()
    )
    return count > 0


def get_next_pending_communication(db: Session) -> Optional[models.LeadCommunicationQueue]:
    """
    Get the next item to process in Priority + FIFO order.

    Priority 1 (Fresh Leads) ALWAYS preempts Priority 2 (Recovery Tasks).
    Fresh leads with next_eligible_send_at set in the future are time-gated until scheduled_at/eligible_at.
    """
    now_utc = datetime.now(tz=timezone.utc)
    from sqlalchemy import or_

    # Check if any fresh leads (priority=1) are eligible and pending
    has_fresh_pending = db.query(models.LeadCommunicationQueue).filter(
        models.LeadCommunicationQueue.status == "PENDING",
        models.LeadCommunicationQueue.priority == 1,
        or_(
            models.LeadCommunicationQueue.next_eligible_send_at.is_(None),
            models.LeadCommunicationQueue.next_eligible_send_at <= now_utc,
        ),
    ).first() is not None

    # Recovery check: any item stuck in PROCESSING (worker crashed mid-send)
    processing_item = (
        db.query(models.LeadCommunicationQueue)
        .filter(models.LeadCommunicationQueue.status == "PROCESSING")
        .order_by(models.LeadCommunicationQueue.priority.asc(), models.LeadCommunicationQueue.id.asc())
        .first()
    )
    if processing_item:
        # Fresh pending leads always preempt low-priority orphaned tasks
        if getattr(processing_item, "priority", 1) == 1 or not has_fresh_pending:
            return processing_item

    # Step 1: Check Fresh Queue (priority=1) — Eligible fresh leads (highest priority)
    is_pg = bool(db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql")
    fresh_q = (
        db.query(models.LeadCommunicationQueue)
        .filter(
            models.LeadCommunicationQueue.status == "PENDING",
            models.LeadCommunicationQueue.priority == 1,
            or_(
                models.LeadCommunicationQueue.next_eligible_send_at.is_(None),
                models.LeadCommunicationQueue.next_eligible_send_at <= now_utc,
            ),
        )
        .order_by(models.LeadCommunicationQueue.id.asc())
    )
    if is_pg:
        fresh_q = fresh_q.with_for_update(skip_locked=True)
    fresh_item = fresh_q.first()
    if fresh_item:
        return fresh_item

    # Step 2: Recovery Queue (priority >= 2) — Time-gated, lowest priority
    rec_q = (
        db.query(models.LeadCommunicationQueue)
        .filter(
            models.LeadCommunicationQueue.status == "PENDING",
            models.LeadCommunicationQueue.priority > 1,
            or_(
                models.LeadCommunicationQueue.next_eligible_send_at.is_(None),
                models.LeadCommunicationQueue.next_eligible_send_at <= now_utc,
            ),
        )
        .order_by(models.LeadCommunicationQueue.priority.asc(), models.LeadCommunicationQueue.id.asc())
    )
    if is_pg:
        rec_q = rec_q.with_for_update(skip_locked=True)
    return rec_q.first()


def update_communication_queue_status(
    db: Session,
    queue_id: int,
    status: str,
    error: Optional[str] = None,
    increment_attempts: bool = False,
) -> Optional[models.LeadCommunicationQueue]:
    """
    Update queue item status, timestamps, and error details.
    """
    entry = db.query(models.LeadCommunicationQueue).filter(
        models.LeadCommunicationQueue.id == queue_id
    ).first()
    if entry:
        entry.status = status
        if increment_attempts:
            entry.attempts += 1
        if status == "PROCESSING" and not entry.started_at:
            entry.started_at = datetime.now(tz=timezone.utc)
        if status in ["COMPLETED", "FAILED", "SKIPPED_HISTORICAL", "EXPIRED", "SKIPPED_BRIDGE_RECOVERY"]:
            entry.completed_at = datetime.now(tz=timezone.utc)
        if error is not None:
            entry.last_error = error
        db.commit()
        db.refresh(entry)
    return entry


def cascade_queue_eligibility(
    db: Session,
    completed_lead_id: int,
    min_delay_secs: float,
    max_delay_secs: float,
) -> Optional[datetime]:
    """
    Assign cascading next_eligible_send_at timestamps to remaining Recovery Queue leads (priority > 1).
    Fresh leads (priority 1) are never time-gated.
    """
    import random
    pending = (
        db.query(models.LeadCommunicationQueue)
        .filter(
            models.LeadCommunicationQueue.status == "PENDING",
            models.LeadCommunicationQueue.priority > 1,
        )
        .order_by(models.LeadCommunicationQueue.id.asc())
        .all()
    )
    if not pending:
        return None

    cursor = datetime.now(tz=timezone.utc)
    first_eligible = None
    for i, item in enumerate(pending):
        delay = random.uniform(min_delay_secs, max_delay_secs) if max_delay_secs > 0 else 0.0
        cursor = cursor + timedelta(seconds=delay)
        item.next_eligible_send_at = cursor
        if i == 0:
            first_eligible = cursor

    try:
        db.commit()
        return first_eligible
    except Exception:
        db.rollback()
        return None


def get_earliest_next_eligible(db: Session) -> Optional[datetime]:
    """
    Return the earliest next_eligible_send_at timestamp among all PENDING queue items.
    Used by the worker loop to determine how long to sleep when all queue items are time-gated.
    """
    from sqlalchemy import func
    result = (
        db.query(func.min(models.LeadCommunicationQueue.next_eligible_send_at))
        .filter(
            models.LeadCommunicationQueue.status == "PENDING",
            models.LeadCommunicationQueue.next_eligible_send_at.isnot(None),
        )
        .scalar()
    )
    return result



def set_initial_sync_completed_at(db: Session) -> Optional[models.TeleCRMSyncState]:
    """
    WATERMARK-1: Write the immutable sync-completion timestamp exactly once.

    Called when initial_sync_completed transitions from False → True.
    If initial_sync_completed_at is already set, this function is a no-op
    (the watermark is immutable — it marks when historical leads end and
    live leads begin).

    Returns the updated TeleCRMSyncState row, or None if not found.
    """
    state = db.query(models.TeleCRMSyncState).filter(
        models.TeleCRMSyncState.id == 1
    ).first()
    if not state:
        return None
    # Only set once — immutable watermark
    if state.initial_sync_completed_at is None:
        state.initial_sync_completed_at = datetime.now(tz=timezone.utc)
        try:
            db.commit()
            db.refresh(state)
        except Exception:
            db.rollback()
    return state


def set_sync_lock_state(db: Session, lock_state: str) -> Optional[models.TeleCRMSyncState]:
    """
    LOCK-1: Set TeleCRM sync lock state ('INITIAL_IMPORT_LOCK' | 'LIVE_MODE').
    """
    state = db.query(models.TeleCRMSyncState).filter(
        models.TeleCRMSyncState.id == 1
    ).first()
    if not state:
        state = models.TeleCRMSyncState(id=1, lock_state=lock_state)
        db.add(state)
    else:
        state.lock_state = lock_state
    try:
        db.commit()
        db.refresh(state)
    except Exception:
        db.rollback()
    return state


def get_sync_lock_state(db: Session) -> str:
    """
    LOCK-1: Get current TeleCRM sync lock state. Returns 'LIVE_MODE' by default.
    """
    state = db.query(models.TeleCRMSyncState).filter(
        models.TeleCRMSyncState.id == 1
    ).first()
    if not state:
        return "LIVE_MODE"
    return getattr(state, "lock_state", "LIVE_MODE") or "LIVE_MODE"


def revalidate_lead_for_outreach(db: Session, lead_id: int) -> Tuple[bool, str]:
    """
    REVALIDATE-1: Just-In-Time revalidation performed immediately before calling
    outreach providers (SMTP / WhatsApp bridge).

    Verifies:
      1. Lead still exists in DB
      2. Lead is not marked historical_import = True
      3. Lead status is not 'Enrolled' or 'Closed – No Response'
      4. Lead handoff_active is False
    """
    lead = get_lead(db, lead_id)
    if not lead:
        return False, "LEAD_NOT_FOUND"
    if getattr(lead, "historical_import", False):
        return False, "HISTORICAL_IMPORT_CRM_ONLY"
    if lead.status in ("Enrolled", "Closed – No Response"):
        return False, f"STATUS_INELIGIBLE_{lead.status}"
    if getattr(lead, "handoff_active", False):
        return False, "HANDOFF_ACTIVE"
    return True, "REVALIDATION_PASSED"


def get_communication_queue_depth(db: Session) -> int:
    """Return count of PENDING items in queue."""
    return db.query(models.LeadCommunicationQueue).filter(
        models.LeadCommunicationQueue.status == "PENDING"
    ).count()


def get_sync_watermark(db: Session) -> Optional[datetime]:
    """Return the initial sync completion timestamp watermark if set."""
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    if state:
        return state.initial_sync_completed_at
    return None


def record_bridge_recovery(db: Session) -> Tuple[datetime, int]:
    """
    Record a bridge recovery event in the database.
    Stamps bridge_recovery_epoch = NOW(UTC) and increments recovery_generation by 1.
    Returns (bridge_recovery_epoch, recovery_generation).
    """
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    now_utc = datetime.now(tz=timezone.utc)
    if not state:
        state = models.TeleCRMSyncState(
            id=1,
            bridge_recovery_epoch=now_utc,
            recovery_generation=1,
        )
        db.add(state)
    else:
        state.bridge_recovery_epoch = now_utc
        state.recovery_generation = (state.recovery_generation or 0) + 1
    db.commit()
    db.refresh(state)
    return state.bridge_recovery_epoch, state.recovery_generation


def get_recovery_watermark(db: Session) -> Tuple[Optional[datetime], int]:
    """
    Return the active bridge recovery watermark timestamp and recovery generation.
    Returns (bridge_recovery_epoch, recovery_generation).
    """
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    if state:
        epoch = state.bridge_recovery_epoch
        if epoch and epoch.tzinfo is None:
            epoch = epoch.replace(tzinfo=timezone.utc)
        gen = state.recovery_generation or 0
        return epoch, gen
    return None, 0


# ── Dedicated Email Pacing Queue CRUD ─────────────────────────────────────

def enqueue_email_pacing_task(
    db: Session,
    lead_id: int,
    correlation_id: str,
    interval_minutes: int = 3,
    anchor_time: Optional[datetime] = None,
    interval_seconds: Optional[int] = None,
) -> models.EmailPacingQueue:
    """
    Atomically enqueue a fresh lead into email_pacing_queue anchored to lead
    creation/acceptance time (plus sequential pacing across queued leads).
    When interval_seconds is provided (e.g. 0 for immediate 60s target dispatch),
    it overrides interval_minutes.
    Historical leads (historical_import=True) are marked SKIPPED_HISTORICAL immediately.
    """
    delay_delta = (
        timedelta(seconds=max(0, int(interval_seconds)))
        if interval_seconds is not None
        else timedelta(minutes=interval_minutes)
    )
    existing = db.query(models.EmailPacingQueue).filter(
        models.EmailPacingQueue.lead_id == lead_id
    ).first()
    lead = get_lead(db, lead_id)
    now_utc = datetime.now(tz=timezone.utc)

    if existing:
        # Allow re-scheduling ONLY when a previously SUPPRESSED/CANCELLED/SKIPPED_OPT_OUT
        # lead is NOT historical/deleted/opted-out/already-sent AND now holds valid email consent.
        if (
            existing.status in ("SUPPRESSED", "CANCELLED", "SKIPPED_OPT_OUT")
            and lead is not None
            and not getattr(lead, "historical_import", False)
            and not getattr(lead, "deleted", False)
            and not getattr(lead, "is_duplicate", False)
            and not getattr(lead, "opted_out", False)
            and not getattr(lead, "marketing_opted_out", False)
            and not getattr(lead, "email_opted_out", False)
            and not (getattr(lead, "welcome_email_sent", False) or has_sent_email(db, lead_id, "welcome", "2.0"))
        ):
            from app.services.consent_service import evaluate_lead_consent
            if evaluate_lead_consent(
                db, lead, "email", lead_id=lead_id, message_purpose="ENQUIRY_RESPONSE"
            ).allowed:
                base_time = anchor_time if anchor_time is not None else now_utc
                if base_time.tzinfo is None:
                    base_time = base_time.replace(tzinfo=timezone.utc)
                last_task = (
                    db.query(models.EmailPacingQueue)
                    .filter(
                        models.EmailPacingQueue.id != existing.id,
                        models.EmailPacingQueue.status.in_(["QUEUED", "SCHEDULED", "PROCESSING"]),
                    )
                    .order_by(models.EmailPacingQueue.scheduled_send_at.desc())
                    .first()
                )
                if last_task and last_task.scheduled_send_at:
                    last_sched = last_task.scheduled_send_at
                    if last_sched.tzinfo is None:
                        last_sched = last_sched.replace(tzinfo=timezone.utc)
                    if last_sched > base_time:
                        base_time = last_sched
                target_scheduled_at = base_time + delay_delta
                existing.correlation_id = correlation_id
                existing.status = "SCHEDULED"
                existing.scheduled_send_at = target_scheduled_at
                existing.attempts = 0
                existing.worker_id = None
                existing.last_error = None
                lead.scheduled_email_time = target_scheduled_at
                lead.email_status = "SCHEDULED"
                existing_comm = (
                    db.query(models.CommunicationEvent)
                    .filter(
                        models.CommunicationEvent.lead_id == lead_id,
                        models.CommunicationEvent.channel == "email",
                        models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                    )
                    .order_by(models.CommunicationEvent.id.desc())
                    .first()
                )
                if existing_comm and str(existing_comm.delivery_status or "").upper() in (
                    "SUPPRESSED", "CANCELLED", "SKIPPED_OPT_OUT", "OPTED_OUT", "SKIPPED",
                ):
                    existing_comm.delivery_status = "SCHEDULED"
                    existing_comm.email_status = "SCHEDULED"
                    existing_comm.suppression_reason = None
                    existing_comm.failure_reason = None
                    existing_comm.scheduled_at = target_scheduled_at
                db.commit()
                db.refresh(existing)
                return existing
        return existing

    # Historical lead protection check
    if lead and getattr(lead, "historical_import", False):
        entry = models.EmailPacingQueue(
            lead_id=lead_id,
            correlation_id=correlation_id,
            status="SKIPPED_HISTORICAL",
            scheduled_send_at=now_utc,
            last_error="Historical lead - automated welcome email permanently suppressed",
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry

    # Idempotency check: Already sent welcome email
    if lead and (lead.welcome_email_sent or has_sent_email(db, lead_id, "welcome", "2.0")):
        entry = models.EmailPacingQueue(
            lead_id=lead_id,
            correlation_id=correlation_id,
            status="COMPLETED",
            scheduled_send_at=now_utc,
            sent_at=now_utc,
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry

    # Anchor welcome email timing to ingestion time (first_seen_at / created_at), not notification finish time
    if anchor_time is None and lead is not None:
        anchor_time = getattr(lead, "first_seen_at", None) or getattr(lead, "created_at", None)
    if anchor_time is not None:
        if anchor_time.tzinfo is None:
            anchor_time = anchor_time.replace(tzinfo=timezone.utc)
        base_time = anchor_time
    else:
        base_time = now_utc

    # Preserve sequential multi-lead pacing if an active task is already scheduled later than base_time
    last_task = (
        db.query(models.EmailPacingQueue)
        .filter(models.EmailPacingQueue.status.in_(["QUEUED", "SCHEDULED", "PROCESSING"]))
        .order_by(models.EmailPacingQueue.scheduled_send_at.desc())
        .first()
    )

    if last_task and last_task.scheduled_send_at:
        last_sched = last_task.scheduled_send_at
        if last_sched.tzinfo is None:
            last_sched = last_sched.replace(tzinfo=timezone.utc)
        if last_sched > base_time:
            base_time = last_sched

    target_scheduled_at = base_time + delay_delta

    entry = models.EmailPacingQueue(
        lead_id=lead_id,
        correlation_id=correlation_id,
        status="SCHEDULED",
        scheduled_send_at=target_scheduled_at,
        attempts=0,
    )
    db.add(entry)

    # Synchronize Lead table fields
    if lead:
        lead.scheduled_email_time = target_scheduled_at
        lead.email_status = "SCHEDULED"

    # Create/update CommunicationEvent for timeline
    existing_comm = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id == lead_id,
            models.CommunicationEvent.message_type == "WELCOME_EMAIL",
        )
        .first()
    )
    if not existing_comm:
        create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead_id,
                channel="email",
                message_type="WELCOME_EMAIL",
                recipient=lead.email if lead else None,
                subject="Welcome to Analytics Avenue",
                message=f"Welcome email for {lead.name if lead else 'lead'}",
                delivery_status="SCHEDULED",
                template_name="welcome_v2",
                message_version="2.0",
                priority=1,
                scheduled_at=target_scheduled_at,
            ),
        )
    else:
        if existing_comm.delivery_status not in ("SENT", "DELIVERED", "READ", "COMPLETED"):
            existing_comm.delivery_status = "SCHEDULED"
        if not getattr(existing_comm, "scheduled_at", None):
            existing_comm.scheduled_at = target_scheduled_at

    db.commit()
    db.refresh(entry)
    return entry


def get_next_pending_email_task(db: Session) -> Optional[models.EmailPacingQueue]:
    """
    Fetch the next scheduled email pacing task that is ready to execute.
    Ready criteria: status IN ('QUEUED', 'SCHEDULED') AND scheduled_send_at <= NOW().
    Ordered by scheduled_send_at ASC, id ASC.
    Uses SELECT ... FOR UPDATE SKIP LOCKED on PostgreSQL for safe multi-worker pickup.
    """
    now_utc = datetime.now(tz=timezone.utc)
    q = (
        db.query(models.EmailPacingQueue)
        .filter(
            models.EmailPacingQueue.status.in_(["QUEUED", "SCHEDULED"]),
            models.EmailPacingQueue.scheduled_send_at <= now_utc,
        )
        .order_by(models.EmailPacingQueue.scheduled_send_at.asc(), models.EmailPacingQueue.id.asc())
    )
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        q = q.with_for_update(skip_locked=True)
    return q.first()


def get_earliest_scheduled_email_time(db: Session) -> Optional[datetime]:
    """Return scheduled_send_at timestamp of earliest pending email task in queue."""
    item = (
        db.query(models.EmailPacingQueue)
        .filter(models.EmailPacingQueue.status.in_(["QUEUED", "SCHEDULED"]))
        .order_by(models.EmailPacingQueue.scheduled_send_at.asc())
        .first()
    )
    if item and item.scheduled_send_at:
        dt = item.scheduled_send_at
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return None


def update_email_pacing_status(
    db: Session,
    item_id: int,
    status: str,
    worker_id: Optional[str] = None,
    last_error: Optional[str] = None,
    increment_attempts: bool = False,
    sent_at: Optional[datetime] = None,
) -> Optional[models.EmailPacingQueue]:
    """Update status, attempts, worker_id, and last_error of an email pacing queue item."""
    item = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.id == item_id).first()
    if item:
        item.status = status
        if worker_id:
            item.worker_id = worker_id
        if last_error is not None:
            item.last_error = last_error
        if increment_attempts:
            item.attempts += 1
        if sent_at:
            item.sent_at = sent_at
        db.commit()
        db.refresh(item)
    return item


def recover_in_flight_email_tasks(db: Session) -> int:
    """
    Reset any 'PROCESSING' email queue tasks left behind by backend restart.
    - If email already marked welcome_email_sent=True -> status = COMPLETED
    - Otherwise -> status = SCHEDULED with scheduled_send_at = max(NOW(), original_scheduled_send_at)
      and any stuck PROCESSING WELCOME_EMAIL CommunicationEvent reset to SCHEDULED.
    Returns count of recovered items.
    """
    processing_items = (
        db.query(models.EmailPacingQueue)
        .filter(models.EmailPacingQueue.status == "PROCESSING")
        .all()
    )
    now_utc = datetime.now(tz=timezone.utc)
    recovered_count = 0
    for item in processing_items:
        lead = get_lead(db, item.lead_id)
        already_sent = False
        is_uncertain = False
        if lead and lead.welcome_email_sent:
            already_sent = True
        elif has_sent_email(db, item.lead_id, "welcome", "2.0"):
            already_sent = True
        else:
            em_ev = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == item.lead_id,
                    models.CommunicationEvent.channel == "email",
                    models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                )
                .order_by(models.CommunicationEvent.id.desc())
                .first()
            )
            if em_ev is not None:
                ev_st = str(em_ev.delivery_status or "").upper()
                if em_ev.wamid or ev_st in ("SENT", "DELIVERED", "READ", "COMPLETED"):
                    already_sent = True
                elif ev_st == "UNCERTAIN_TIMEOUT" or (ev_st == "PROCESSING" and (item.attempts or 0) > 0):
                    is_uncertain = True

        item.worker_id = None
        if already_sent:
            item.status = "COMPLETED"
            item.sent_at = item.sent_at or now_utc
        elif is_uncertain:
            item.status = "UNCERTAIN_TIMEOUT"
            item.last_error = "restart_recovery_inflight_provider_outcome_unknown"
            stuck_evs = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == item.lead_id,
                    models.CommunicationEvent.channel == "email",
                    models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                    models.CommunicationEvent.delivery_status == "PROCESSING",
                )
                .all()
            )
            for ev in stuck_evs:
                ev.delivery_status = "UNCERTAIN_TIMEOUT"
                ev.email_status = "UNCERTAIN_TIMEOUT"
                ev.failure_reason = "restart_recovery_inflight_provider_outcome_unknown"
        else:
            item.status = "SCHEDULED"
            original_sched = item.scheduled_send_at
            if original_sched and original_sched.tzinfo is None:
                original_sched = original_sched.replace(tzinfo=timezone.utc)
            item.scheduled_send_at = max(now_utc, original_sched) if original_sched else now_utc
            stuck_evs = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == item.lead_id,
                    models.CommunicationEvent.channel == "email",
                    models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                    models.CommunicationEvent.delivery_status == "PROCESSING",
                )
                .all()
            )
            for ev in stuck_evs:
                ev.delivery_status = "SCHEDULED"
        recovered_count += 1

    if recovered_count > 0:
        db.commit()
    return recovered_count


def mark_stale_group_notifications_skipped(db: Session) -> int:
    """
    On backend startup, bulk-mark all pre-watermark and historical lead items
    in `lead_group_notification_queue` with status = 'SKIPPED_HISTORICAL'.
    Ensures backend restarts NEVER scan and dispatch old leads to the CRM group.
    """
    sync_state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    watermark = sync_state.initial_sync_completed_at if sync_state else None
    if watermark and watermark.tzinfo is None:
        watermark = watermark.replace(tzinfo=timezone.utc)

    query = db.query(models.LeadGroupNotificationQueue).filter(
        models.LeadGroupNotificationQueue.status == "PENDING"
    )
    stale_count = 0
    pending_items = query.all()
    for item in pending_items:
        db_lead = get_lead(db, item.lead_id)
        is_historical = (db_lead and getattr(db_lead, "historical_import", False))
        item_created = item.created_at
        if item_created and item_created.tzinfo is None:
            item_created = item_created.replace(tzinfo=timezone.utc)
        is_pre_watermark = (watermark and item_created and item_created < watermark)

        if is_historical or is_pre_watermark:
            item.status = "SKIPPED_HISTORICAL"
            item.error = "Bulk-skipped on startup: historical or pre-watermark"
            stale_count += 1

    if stale_count > 0:
        db.commit()
    return stale_count


def record_inbound_final_answer(
    db: Session,
    inbound_wamid: str,
    answer_version: int = 1,
    conversation_id: Optional[int] = None,
    outbound_event_id: Optional[str] = None,
    answer_status: str = "FINALIZED"
) -> bool:
    """
    Attempts to record a final answer event for an inbound WhatsApp message.
    Returns True if successfully recorded (first time), or False if already recorded (duplicate).
    """
    if not inbound_wamid:
        return True
    try:
        event = models.InboundFinalAnswerEvent(
            inbound_wamid=inbound_wamid,
            answer_version=answer_version,
            conversation_id=conversation_id,
            outbound_event_id=outbound_event_id,
            answer_status=answer_status,
        )
        db.add(event)
        db.commit()
        return True
    except Exception as e:
        db.rollback()
        return False


# ---------------------------------------------------------------------------
# Smart Lead Follow-Up System CRUD Operations (P0/P1)
# ---------------------------------------------------------------------------

def create_followup_schedule(
    db: Session,
    lead_id: int,
    followup_type: str,
    scheduled_at: datetime,
    idempotency_key: str,
    template_key: Optional[str] = None,
    intended_at: Optional[datetime] = None,
    cycle: int = 1,
    *,
    commit: bool = True,
) -> Optional[models.LeadFollowupSchedule]:
    """
    Creates a new LeadFollowupSchedule row idempotently.
    Returns existing row or new row, or None on error.
    """
    try:
        existing = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            if scheduled_at.tzinfo is None:
                scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
            # Reactivate cancelled, failed, or dead-lettered tasks (e.g. after greeting retry succeeds or backfill runs)
            if existing.status in ("CANCELLED", "FAILED", "DEAD_LETTER"):
                lead_check = get_lead(db, lead_id)
                if lead_check:
                    if getattr(lead_check, "opted_out", False) or getattr(lead_check, "marketing_opted_out", False):
                        return existing
                    if getattr(lead_check, "initial_followup_sequence_stopped", False):
                        from app.services.followup_scheduler import classify_stop_reason
                        _, is_terminal = classify_stop_reason(getattr(lead_check, "sequence_stop_reason", None), lead_check)
                        if is_terminal:
                            return existing
                        if getattr(lead_check, "greeting_delivered_at", None):
                            lead_check.initial_followup_sequence_stopped = False
                            lead_check.sequence_stop_reason = None
                            db.commit() if commit else db.flush()
                existing.status = "PENDING"
                existing.scheduled_at = scheduled_at
                existing.intended_at = intended_at or scheduled_at
                existing.cycle = cycle
                existing.cancel_reason = None
                existing.last_error = None
                existing.attempt_count = 0
                existing.locked_until = None
                existing.worker_id = None
                db.commit() if commit else db.flush()
                db.refresh(existing)
            elif existing.status == "PENDING" and existing.scheduled_at != scheduled_at:
                existing.scheduled_at = scheduled_at
                existing.intended_at = intended_at or existing.intended_at or scheduled_at
                existing.cycle = cycle
                db.commit() if commit else db.flush()
                db.refresh(existing)
            return existing

        if scheduled_at.tzinfo is None:
            scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)

        actual_intended_at = intended_at or scheduled_at
        if actual_intended_at.tzinfo is None:
            actual_intended_at = actual_intended_at.replace(tzinfo=timezone.utc)

        schedule_row = models.LeadFollowupSchedule(
            lead_id=lead_id,
            followup_type=followup_type,
            scheduled_at=scheduled_at,
            intended_at=actual_intended_at,
            cycle=cycle,
            status="PENDING",
            idempotency_key=idempotency_key,
            template_key=template_key,
        )
        db.add(schedule_row)
        db.commit() if commit else db.flush()
        db.refresh(schedule_row)
        return schedule_row
    except Exception as e:
        if not commit:
            raise
        db.rollback()
        logger.error(f"Error creating followup schedule: {e}")
        return None


def get_pending_due_followups(
    db: Session,
    now_utc: datetime,
    limit: int = 50,
) -> List[models.LeadFollowupSchedule]:
    """
    Fetches due follow-up schedule items:
      1. status == 'PENDING' AND scheduled_at <= now_utc
      2. status == 'DEFERRED_WINDOW_CLOSED' AND (next_eligible_check_at <= now_utc OR next_eligible_check_at IS NULL)
      3. status == 'PROCESSING' AND locked_until < now_utc (stale recovery)
    Ordered by scheduled_at ascending.
    """
    return (
        db.query(models.LeadFollowupSchedule)
        .filter(
            or_(
                and_(
                    models.LeadFollowupSchedule.status == "PENDING",
                    models.LeadFollowupSchedule.scheduled_at <= now_utc,
                ),
                and_(
                    models.LeadFollowupSchedule.status == "DEFERRED_WINDOW_CLOSED",
                    or_(
                        models.LeadFollowupSchedule.next_eligible_check_at <= now_utc,
                        models.LeadFollowupSchedule.next_eligible_check_at.is_(None),
                    ),
                ),
                and_(
                    models.LeadFollowupSchedule.status == "PROCESSING",
                    models.LeadFollowupSchedule.locked_until < now_utc,
                ),
            )
        )
        .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
        .limit(limit)
        .all()
    )


def claim_followup_for_processing(
    db: Session,
    schedule_id: int,
    worker_id: str,
    lock_ttl_seconds: int = 60,
) -> bool:
    """
    P0-4: Atomically claims a PENDING or DEFERRED_WINDOW_CLOSED or expired PROCESSING row,
    transitioning it to PROCESSING and stamping locked_until and worker_id.
    Returns True if successfully claimed, False if another worker claimed it first.
    """
    now = datetime.now(timezone.utc)
    locked_until = now + timedelta(seconds=lock_ttl_seconds)

    rows_updated = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.id == schedule_id,
            or_(
                models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED_WINDOW_CLOSED"]),
                and_(
                    models.LeadFollowupSchedule.status == "PROCESSING",
                    models.LeadFollowupSchedule.locked_until < now,
                ),
            ),
        )
        .update(
            {
                models.LeadFollowupSchedule.status: "PROCESSING",
                models.LeadFollowupSchedule.worker_id: worker_id,
                models.LeadFollowupSchedule.locked_until: locked_until,
                models.LeadFollowupSchedule.last_attempt_at: now,
                models.LeadFollowupSchedule.attempt_count: models.LeadFollowupSchedule.attempt_count + 1,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    return rows_updated == 1


def cancel_lead_followups(
    db: Session,
    lead_id: int,
    followup_types: Optional[List[str]] = None,
    reason: str = "candidate_replied",
) -> int:
    """
    P0-5: Cancels all PENDING or DEFERRED follow-ups for a lead.
    Sets status='CANCELLED' and records cancel_reason.
    Returns count of rows cancelled.
    """
    query = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == lead_id,
            models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "DEFERRED_WINDOW_CLOSED", "PROCESSING"]),
        )
    )
    if followup_types:
        query = query.filter(models.LeadFollowupSchedule.followup_type.in_(followup_types))

    rows_cancelled = query.update(
        {
            models.LeadFollowupSchedule.status: "CANCELLED",
            models.LeadFollowupSchedule.cancel_reason: reason,
        },
        synchronize_session=False,
    )
    db.commit()
    return rows_cancelled


def mark_followup_sent(
    db: Session,
    schedule_id: int,
    sent_at: Optional[datetime] = None,
) -> None:
    """Marks a follow-up schedule item as successfully SENT."""
    now = sent_at or datetime.now(timezone.utc)
    db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.id == schedule_id
    ).update(
        {
            models.LeadFollowupSchedule.status: "SENT",
            models.LeadFollowupSchedule.sent_at: now,
            models.LeadFollowupSchedule.locked_until: None,
            models.LeadFollowupSchedule.worker_id: None,
        },
        synchronize_session=False,
    )
    db.commit()


def postpone_subsequent_initial_followups(
    db: Session,
    lead_id: int,
    sent_followup_type: str,
    sent_at: datetime,
) -> None:
    """
    Preserves staged cadence when an initial follow-up is dispatched late.
    Shifts subsequent initial stages forward relative to actual sent_at.
    """
    from app.services.business_hours import next_business_hour_slot
    stages = {
        "INITIAL_5M": [
            ("INITIAL_30M", timedelta(minutes=25)),
            ("INITIAL_1H", timedelta(minutes=55)),
            ("INITIAL_6H", timedelta(minutes=355)),
        ],
        "INITIAL_30M": [
            ("INITIAL_1H", timedelta(minutes=30)),
            ("INITIAL_6H", timedelta(minutes=330)),
        ],
        "INITIAL_1H": [
            ("INITIAL_6H", timedelta(hours=5)),
        ],
    }
    subsequent = stages.get(sent_followup_type, [])
    for next_type, offset in subsequent:
        target_slot = next_business_hour_slot(sent_at + offset)
        fu_row = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == lead_id,
                models.LeadFollowupSchedule.followup_type == next_type,
                models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "DEFERRED_WINDOW_CLOSED"]),
            )
            .first()
        )
        if fu_row:
            fu_row.scheduled_at = target_slot
            if fu_row.status in ("DEFERRED", "DEFERRED_WINDOW_CLOSED"):
                fu_row.next_eligible_check_at = target_slot
            db.commit()


def mark_followup_deferred(
    db: Session,
    schedule_id: int,
    new_scheduled_at: datetime,
    reason: str = "outside_business_hours",
) -> None:
    """Defers a follow-up item to a new business-hour slot."""
    if new_scheduled_at.tzinfo is None:
        new_scheduled_at = new_scheduled_at.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.id == schedule_id
    ).update(
        {
            models.LeadFollowupSchedule.status: "PENDING",
            models.LeadFollowupSchedule.scheduled_at: new_scheduled_at,
            models.LeadFollowupSchedule.deferred_at: now,
            models.LeadFollowupSchedule.defer_reason: reason,
            models.LeadFollowupSchedule.cancel_reason: f"deferred: {reason}",
            models.LeadFollowupSchedule.locked_until: None,
            models.LeadFollowupSchedule.worker_id: None,
        },
        synchronize_session=False,
    )
    db.commit()


def mark_followup_deferred_window_closed(
    db: Session,
    schedule_id: int,
    reason: str = "Meta 24h conversation window is closed for text message",
    next_check_at: Optional[datetime] = None,
) -> None:
    """Marks a follow-up item as DEFERRED_WINDOW_CLOSED with durable metadata."""
    now = datetime.now(timezone.utc)
    if not next_check_at:
        from app.services.business_hours import is_business_hours, next_business_hour_slot
        if is_business_hours(now):
            next_check_at = now + timedelta(minutes=5)
        else:
            next_check_at = next_business_hour_slot(now)
    elif next_check_at.tzinfo is None:
        next_check_at = next_check_at.replace(tzinfo=timezone.utc)

    db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.id == schedule_id
    ).update(
        {
            models.LeadFollowupSchedule.status: "DEFERRED_WINDOW_CLOSED",
            models.LeadFollowupSchedule.deferred_at: now,
            models.LeadFollowupSchedule.defer_reason: reason,
            models.LeadFollowupSchedule.cancel_reason: reason,
            models.LeadFollowupSchedule.next_eligible_check_at: next_check_at,
            models.LeadFollowupSchedule.locked_until: None,
            models.LeadFollowupSchedule.worker_id: None,
        },
        synchronize_session=False,
    )
    db.commit()


def mark_followup_skipped(
    db: Session,
    schedule_id: int,
    reason: str,
) -> None:
    """Marks a follow-up item as SKIPPED."""
    db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.id == schedule_id
    ).update(
        {
            models.LeadFollowupSchedule.status: "SKIPPED",
            models.LeadFollowupSchedule.cancel_reason: reason,
            models.LeadFollowupSchedule.locked_until: None,
        },
        synchronize_session=False,
    )
    db.commit()


def mark_followup_failed(
    db: Session,
    schedule_id: int,
    error: str,
    is_permanent: bool = False,
) -> None:
    """Marks a follow-up item as FAILED or DEAD_LETTER."""
    status = "DEAD_LETTER" if is_permanent else "FAILED"
    db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.id == schedule_id
    ).update(
        {
            models.LeadFollowupSchedule.status: status,
            models.LeadFollowupSchedule.last_error: error[:500] if error else None,
            models.LeadFollowupSchedule.locked_until: None,
        },
        synchronize_session=False,
    )
    db.commit()


def update_lead_greeting_sent_at(
    db: Session,
    lead_id: int,
    greeting_sent_at: datetime,
) -> None:
    """Stamps lead.greeting_sent_at upon Meta API confirmation."""
    if greeting_sent_at.tzinfo is None:
        greeting_sent_at = greeting_sent_at.replace(tzinfo=timezone.utc)
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.greeting_sent_at = greeting_sent_at
        db_lead.welcome_sent_at = greeting_sent_at
        db.commit()


def update_lead_last_proactive_message_at(
    db: Session,
    lead_id: int,
    sent_at: Optional[datetime] = None,
) -> None:
    """Stamps lead.last_proactive_message_at for proactive rate cooldown."""
    now = sent_at or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.last_proactive_message_at = now
        db.commit()


def set_initial_followup_stopped(
    db: Session,
    lead_id: int,
    reason: str = "candidate_replied",
) -> None:
    """Stamps lead.initial_followup_sequence_stopped = True and records reason."""
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.initial_followup_sequence_stopped = True
        db_lead.sequence_stop_reason = reason
        db.commit()


def mark_marketing_opted_out(
    db: Session,
    lead_id: int,
) -> None:
    """Marks lead.marketing_opted_out = True to stop all promotional/follow-up outreach."""
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.marketing_opted_out = True
        db_lead.marketing_opted_out_at = datetime.now(timezone.utc)
        db.commit()


def update_lead_memory_followup_stats(
    db: Session,
    lead_id: int,
    sent_at: Optional[datetime] = None,
) -> None:
    """Updates memory followup stats on Lead table."""
    now = sent_at or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.memory_followup_sent_at = now
        db_lead.memory_followup_count = (db_lead.memory_followup_count or 0) + 1
        db_lead.last_proactive_message_at = now
        db.commit()


def recover_stale_processing_followups(db: Session, max_age_hours: float = 2.0) -> int:
    """
    P0-4 / P0-12: Recovers PROCESSING follow-up items where locked_until has expired.
    Resets status to PENDING so they can be retried, unless age exceeds max_age_hours.
    """
    now = datetime.now(timezone.utc)
    stale_items = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.status == "PROCESSING",
            models.LeadFollowupSchedule.locked_until < now,
        )
        .all()
    )
    recovered_count = 0
    for item in stale_items:
        origin_dt = item.intended_at or item.scheduled_at or getattr(item, "created_at", None)
        if origin_dt:
            if origin_dt.tzinfo is None:
                origin_dt = origin_dt.replace(tzinfo=timezone.utc)
            item_age_h = (now - origin_dt).total_seconds() / 3600.0
            if item_age_h > max_age_hours:
                item.status = "DEAD_LETTER"
                item.last_error = f"Expired stale recovery (age={item_age_h:.1f}h > {max_age_hours}h)"
                continue

        if item.attempt_count >= 3:
            item.status = "DEAD_LETTER"
            item.last_error = "Exhausted attempts during worker recovery"
        else:
            item.status = "PENDING"
            item.locked_until = None
            recovered_count += 1
    if len(stale_items) > 0:
        db.commit()
    return recovered_count


def update_lead_conversation_stopped_at(
    db: Session,
    lead_id: int,
    stopped_at: Optional[datetime] = None,
) -> None:
    """Stamps lead.conversation_stopped_at when a conversation becomes idle/stopped."""
    now = stopped_at or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.conversation_stopped_at = now
        db.commit()


def increment_lead_conversation_version(
    db: Session,
    lead_id: int,
) -> int:
    """Increments lead.conversation_version for new conversation lifecycle."""
    db_lead = get_lead(db, lead_id)
    if db_lead:
        current_version = getattr(db_lead, "conversation_version", 1) or 1
        new_version = current_version + 1
        db_lead.conversation_version = new_version
        db_lead.post_conversation_followup_stopped = False
        db.commit()
        return new_version
    return 1


def set_post_conversation_followup_stopped(
    db: Session,
    lead_id: int,
    reason: str = "completed",
) -> None:
    """Marks post_conversation_followup_stopped = True on Lead."""
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.post_conversation_followup_stopped = True
        db.commit()


def cancel_lead_status_followups(
    db: Session,
    lead_id: int,
    reason: str = "status_changed",
) -> int:
    """
    Cancels all pending/deferred/processing status follow-ups for a lead
    when the lead's status transitions to a new status.
    """
    query = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == lead_id,
            models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "PROCESSING"]),
            models.LeadFollowupSchedule.followup_type.like("STATUS%"),
        )
    )
    rows_cancelled = query.update(
        {
            models.LeadFollowupSchedule.status: "CANCELLED",
            models.LeadFollowupSchedule.cancel_reason: reason,
        },
        synchronize_session=False,
    )
    db.commit()
    return rows_cancelled


def cancel_all_lead_followup_sequences(
    db: Session,
    lead_id: int,
    reason: str = "terminal_status",
) -> int:
    """
    Cancels all pending/deferred/processing follow-up schedules across all types
    (initial, status, memory, post-conversation) and cancels active awareness sequences
    when a lead enters a terminal state (Won, Payment Received, Lost, Not Interested, etc.).
    """
    # 1. Cancel all rows in LeadFollowupSchedule
    rows_cancelled = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == lead_id,
            models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "DEFERRED_WINDOW_CLOSED", "PROCESSING"]),
        )
        .update(
            {
                models.LeadFollowupSchedule.status: "CANCELLED",
                models.LeadFollowupSchedule.cancel_reason: reason,
            },
            synchronize_session=False,
        )
    )

    # 2. Cancel any pending LeadEmailFollowup (Awareness sequence)
    awareness_status = "closed_no_response" if "lost" in reason or "not_interested" in reason else "skipped_replied"
    db.query(models.LeadEmailFollowup).filter(
        models.LeadEmailFollowup.lead_id == lead_id,
        models.LeadEmailFollowup.status == "pending",
        models.LeadEmailFollowup.sent_at.is_(None),
    ).update(
        {
            models.LeadEmailFollowup.status: awareness_status,
            models.LeadEmailFollowup.error_detail: f"Cancelled: {reason}",
        },
        synchronize_session=False,
    )

    # 3. Mark sequence flags on Lead model
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.initial_followup_sequence_stopped = True
        db_lead.sequence_stop_reason = reason
        db_lead.post_conversation_followup_stopped = True

    db.commit()
    return rows_cancelled


def update_lead_campaign_day(db: Session, lead_id: int, day: int) -> Optional[models.Lead]:
    """Update a lead's campaign_day_sent tracking attribute."""
    db_lead = get_lead(db, lead_id)
    if db_lead:
        db_lead.campaign_day_sent = day
        db.commit()
        db.refresh(db_lead)
    return db_lead