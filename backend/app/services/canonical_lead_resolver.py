"""
canonical_lead_resolver.py — Single Deterministic Canonical Lead Resolver & Deduplication Service

Resolves phone numbers (and variations: 10-digit, 12-digit with 91, E.164 +) to a single
authoritative active Lead record.

Addresses Task T4 / Production Incident E4:
- Inbound at same phone resolved to lead_id=83 (whatsapp_cloud) vs lead_id=519/334 (message_handler).
- Unordered set candidate checks and lack of ORDER BY resulted in arbitrary lead picking.
- Multi-lead fragmentation across conversation state, memory_v2, and follow-up schedules.
"""

import logging
from datetime import datetime, timezone
from typing import Optional, List, Set
from sqlalchemy.orm import Session
from sqlalchemy import or_

from app import models
from app.config import settings
from app.services.pipeline_trace import mask_phone

logger = logging.getLogger(__name__)


class CanonicalLeadResolver:
    """
    Deterministic resolver for Lead records by phone.
    Guarantees that both Meta Cloud API webhook and MessageHandler resolve to the
    exact same canonical lead ID.
    """

    @classmethod
    def get_candidate_phone_variants(cls, phone: str) -> Set[str]:
        """
        Generate all valid search variants for a phone number.
        Handles variations in country codes, plus signs, and formatting.
        """
        if not phone:
            return set()

        candidates: Set[str] = set()
        raw = str(phone).strip()
        candidates.add(raw)

        # Extract only digits
        digits = "".join(c for c in raw if c.isdigit())
        if digits:
            candidates.add(digits)

            # Indian mobile number variations (10-digit standard, 12-digit 91 prefix)
            if len(digits) == 12 and digits.startswith("91"):
                ten_digit = digits[2:]
                candidates.add(ten_digit)
                candidates.add("+" + digits)
                candidates.add("+91" + ten_digit)
            elif len(digits) == 10:
                twelve_digit = "91" + digits
                candidates.add(twelve_digit)
                candidates.add("+" + twelve_digit)
                candidates.add("+91" + digits)

        # Ensure E.164 with '+' is included for all candidate forms
        for c in list(candidates):
            if not c.startswith("+"):
                candidates.add("+" + c)

        return candidates

    @classmethod
    def _lead_canonical_sort_key(cls, lead: models.Lead) -> tuple:
        """
        Deterministic scoring function to select the authoritative canonical lead.
        Higher tuple values sort first.
        """
        # 1. Not already marked as duplicate
        not_dup = 0 if getattr(lead, "is_duplicate", False) else 1

        # 2. Prefer non-historical / actively engaged leads over historical imports
        non_historical = 0 if getattr(lead, "historical_import", False) else 1

        # 3. Active conversation lifecycle (not duplicate or closed)
        conv_state = (lead.conversation_state or "").upper()
        conv_active = 1 if conv_state not in ("DUPLICATE", "HISTORICAL", "COMPLETED", "INACTIVE") else 0

        # 4. Verified CRM match (TeleCRM ObjectId is 24 hex characters)
        lead_id_str = str(lead.lead_id or "")
        has_crm_id = 1 if (len(lead_id_str) == 24 and lead_id_str != lead.phone) else 0

        # 5. Welcomed/engaged status
        welcomed = 1 if getattr(lead, "welcome_whatsapp_sent", False) else 0

        # 6. Most recent customer inbound message
        last_cust_msg = lead.last_customer_message_at or datetime.min.replace(tzinfo=timezone.utc)

        # 7. Most recent activity (last_seen_at or updated_at)
        last_active = lead.last_seen_at or lead.updated_at or datetime.min.replace(tzinfo=timezone.utc)

        # 8. Record creation timestamp
        created = lead.created_at or datetime.min.replace(tzinfo=timezone.utc)

        # 9. Deterministic tie-breaker: highest primary key id
        pk_id = lead.id or 0

        return (
            not_dup,
            non_historical,
            conv_active,
            has_crm_id,
            welcomed,
            last_cust_msg,
            last_active,
            created,
            pk_id,
        )

    @classmethod
    def resolve(
        cls,
        db: Session,
        phone: str,
        request_id: Optional[str] = None
    ) -> Optional[models.Lead]:
        """
        Resolve phone string to a single canonical Lead record.
        Logs duplicate leads and merges metadata/conversations deterministically.
        """
        if not phone:
            return None

        req_tag = f"[{request_id}] " if request_id else ""

        if not getattr(settings, "ENABLE_CANONICAL_LEAD_RESOLUTION", True):
            # Fallback to simple lookup if flag is disabled
            return (
                db.query(models.Lead)
                .filter(models.Lead.phone == phone)
                .order_by(models.Lead.id.desc())
                .first()
            )

        candidates = cls.get_candidate_phone_variants(phone)
        matching_leads: List[models.Lead] = (
            db.query(models.Lead)
            .filter(
                or_(
                    models.Lead.phone.in_(candidates),
                    models.Lead.lead_id.in_(candidates)
                )
            )
            .all()
        )

        if not matching_leads:
            return None

        if len(matching_leads) == 1:
            canonical_lead = matching_leads[0]
            # Ensure not inadvertently marked duplicate
            if getattr(canonical_lead, "is_duplicate", False):
                canonical_lead.is_duplicate = False
                canonical_lead.canonical_lead_id = None
                db.commit()
            return canonical_lead

        # Multiple matching leads detected: deterministic canonical resolution
        sorted_leads = sorted(matching_leads, key=cls._lead_canonical_sort_key, reverse=True)
        canonical_lead = sorted_leads[0]
        duplicate_leads = sorted_leads[1:]

        logger.warning(
            f"{req_tag}CANONICAL_LEAD_DUPLICATES_DETECTED | phone={mask_phone(phone)} | "
            f"candidate_count={len(matching_leads)} | canonical_lead_id={canonical_lead.id} | "
            f"duplicate_lead_ids={[d.id for d in duplicate_leads]}"
        )

        # Merge / mark duplicates
        if getattr(settings, "AUTO_MERGE_DUPLICATE_LEADS", True):
            cls._merge_and_mark_duplicates(db, canonical_lead, duplicate_leads, req_tag)

        return canonical_lead

    @classmethod
    def _merge_and_mark_duplicates(
        cls,
        db: Session,
        canonical_lead: models.Lead,
        duplicate_leads: List[models.Lead],
        req_tag: str = ""
    ) -> None:
        """
        Mark duplicate leads and merge conversation history & memory into the canonical lead.
        """
        try:
            now_utc = datetime.now(timezone.utc)
            canonical_lead.is_duplicate = False
            canonical_lead.canonical_lead_id = None

            for dup in duplicate_leads:
                dup.is_duplicate = True
                dup.canonical_lead_id = canonical_lead.id
                if dup.conversation_state not in ("HANDOFF_ACTIVE", "PAUSED"):
                    dup.conversation_state = "DUPLICATE"

                # Mark duplicate inside data JSON for resilience
                dup_data = dict(dup.data or {})
                dup_data["is_duplicate"] = True
                dup_data["canonical_lead_id"] = canonical_lead.id
                dup_data["duplicate_marked_at"] = now_utc.isoformat()
                dup.data = dup_data

                # Merge memory_v2 if canonical lacks memory
                if not canonical_lead.memory_v2 and dup.memory_v2:
                    canonical_lead.memory_v2 = dup.memory_v2
                    logger.info(
                        f"{req_tag}CANONICAL_LEAD_MEMORY_MERGED | "
                        f"from_lead_id={dup.id} | to_lead_id={canonical_lead.id}"
                    )
                elif canonical_lead.memory_v2 and dup.memory_v2:
                    if isinstance(canonical_lead.memory_v2, dict) and isinstance(dup.memory_v2, dict):
                        can_mem = dict(canonical_lead.memory_v2)
                        can_ep = can_mem.setdefault("episodic", {})
                        dup_ep = dup.memory_v2.get("episodic", {})
                        if isinstance(dup_ep, dict):
                            for k, v in dup_ep.items():
                                if v and not can_ep.get(k):
                                    can_ep[k] = v
                        canonical_lead.memory_v2 = can_mem

                # Unify conversation records under the canonical lead id
                conv_count = (
                    db.query(models.Conversation)
                    .filter(models.Conversation.lead_id == dup.id)
                    .update({"lead_id": canonical_lead.id}, synchronize_session=False)
                )
                if conv_count > 0:
                    logger.info(
                        f"{req_tag}CANONICAL_LEAD_CONVERSATIONS_MIGRATED | "
                        f"count={conv_count} | from_lead_id={dup.id} | to_lead_id={canonical_lead.id}"
                    )

                # Cancel redundant pending followups for duplicate lead
                followup_count = (
                    db.query(models.LeadFollowupSchedule)
                    .filter(
                        models.LeadFollowupSchedule.lead_id == dup.id,
                        models.LeadFollowupSchedule.status == "PENDING"
                    )
                    .update(
                        {
                            "status": "CANCELLED",
                            "cancel_reason": f"DUPLICATE_LEAD_OF_{canonical_lead.id}"
                        },
                        synchronize_session=False
                    )
                )
                if followup_count > 0:
                    logger.info(
                        f"{req_tag}CANONICAL_LEAD_FOLLOWUPS_CANCELLED | "
                        f"count={followup_count} | duplicate_lead_id={dup.id}"
                    )

            db.commit()
            logger.info(
                f"{req_tag}CANONICAL_LEAD_DEDUPLICATION_COMMITTED | "
                f"canonical_lead_id={canonical_lead.id} | "
                f"merged_duplicate_count={len(duplicate_leads)}"
            )
        except Exception as e:
            db.rollback()
            logger.warning(f"{req_tag}CANONICAL_LEAD_MERGE_ERROR | error={e}")
