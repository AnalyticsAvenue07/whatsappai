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
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, List, Set, Dict, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import or_, func

from app import models
from app.config import settings
from app.services.pipeline_trace import mask_phone
from app.utils.comm_utils import normalize_phone

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PhoneMatchInspection:
    """Result of deterministic phone lookup without mutating or merging leads."""
    normalized_phone: str
    matching_leads: List[models.Lead]
    canonical_lead: Optional[models.Lead]
    is_ambiguous: bool
    ambiguity_reason: Optional[str] = None
    has_conflicting_opt_out: bool = False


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
        Handles variations in country codes, plus signs, hyphens, spaces, and formatting.
        """
        if not phone:
            return set()

        candidates: Set[str] = set()
        raw = str(phone).strip()
        candidates.add(raw)

        norm = normalize_phone(raw)
        if norm:
            candidates.add(norm)
            candidates.add("+" + norm)
            candidates.add(f"whatsapp:+{norm}")
            candidates.add(f"whatsapp:{norm}")

        # Extract only digits
        digits = "".join(c for c in raw if c.isdigit())
        for d in {d for d in (digits, norm) if d}:
            candidates.add(d)
            candidates.add("+" + d)

            # Indian mobile number variations (10-digit standard, 12-digit 91 prefix, 0-prefix, hyphens/spaces)
            if len(d) == 12 and d.startswith("91"):
                ten_digit = d[2:]
                candidates.update({
                    ten_digit,
                    "+" + ten_digit,
                    "0" + ten_digit,
                    "0091" + ten_digit,
                    "910" + ten_digit,
                    "+91" + ten_digit,
                    "+91-" + ten_digit,
                    "91-" + ten_digit,
                    "+91 " + ten_digit,
                    "91 " + ten_digit,
                })
            elif len(d) == 10:
                twelve_digit = "91" + d
                candidates.update({
                    twelve_digit,
                    "+" + twelve_digit,
                    "0" + d,
                    "0091" + d,
                    "910" + d,
                    "+91" + d,
                    "+91-" + d,
                    "91-" + d,
                    "+91 " + d,
                    "91 " + d,
                })

        return candidates

    @classmethod
    def _get_digit_variants(cls, phone: str) -> Set[str]:
        """Exact digit-only equivalents for SQL punctuation-stripped equality matching (no substrings)."""
        norm = normalize_phone(phone)
        digits = "".join(c for c in str(phone or "") if c.isdigit())
        variants: Set[str] = set()
        for d in (norm, digits):
            if not d:
                continue
            variants.add(d)
            if len(d) == 12 and d.startswith("91"):
                ten = d[2:]
                variants.update({ten, "0" + ten, "910" + ten, "0091" + ten})
            elif len(d) == 10:
                variants.update({"91" + d, "0" + d, "910" + d, "0091" + d})
        return variants

    @classmethod
    def _load_active_consent_lead_ids(cls, db: Session, lead_ids: List[int]) -> Tuple[Set[int], Dict[int, Set[str]], Set[int]]:
        """
        Inspect LeadConsentRecord rows for candidate leads.
        Returns: (leads_with_active_grant, granted_channels_by_lead, leads_with_revoked_or_denied)
        """
        granted_ids: Set[int] = set()
        granted_channels: Dict[int, Set[str]] = {}
        revoked_ids: Set[int] = set()
        if not lead_ids:
            return granted_ids, granted_channels, revoked_ids
        try:
            rows = (
                db.query(models.LeadConsentRecord)
                .filter(models.LeadConsentRecord.lead_id.in_(lead_ids))
                .order_by(models.LeadConsentRecord.id.desc())
                .all()
            )
            seen_pair: Set[Tuple[int, str]] = set()
            for row in rows:
                pair = (row.lead_id, str(row.channel or "").strip().lower())
                if pair in seen_pair:
                    continue
                seen_pair.add(pair)
                has_src = bool(row.consent_source and str(row.consent_source).strip())
                has_ts = row.consent_timestamp is not None
                if row.consent_granted and row.revoked_at is None and has_src and has_ts:
                    granted_ids.add(row.lead_id)
                    granted_channels.setdefault(row.lead_id, set()).add(pair[1])
                elif not row.consent_granted or row.revoked_at is not None:
                    revoked_ids.add(row.lead_id)
        except Exception:
            pass
        return granted_ids, granted_channels, revoked_ids

    @classmethod
    def _lead_canonical_sort_key(
        cls,
        lead: models.Lead,
        consented_lead_ids: Optional[Set[int]] = None,
    ) -> tuple:
        """
        Deterministic scoring function to select the authoritative canonical lead.
        Higher tuple values sort first.
        """
        # 1. Not already marked as duplicate
        not_dup = 0 if getattr(lead, "is_duplicate", False) else 1

        # 2. Prefer non-historical / actively engaged leads over historical imports
        non_historical = 0 if getattr(lead, "historical_import", False) else 1

        # 3. Prefer existing lead holding verified unrevoked consent evidence
        has_consent = 1 if (consented_lead_ids and lead.id in consented_lead_ids) else 0

        # 4. Active conversation lifecycle (not duplicate or closed)
        conv_state = (lead.conversation_state or "").upper()
        conv_active = 1 if conv_state not in ("DUPLICATE", "HISTORICAL", "COMPLETED", "INACTIVE") else 0

        # 5. Verified CRM match (TeleCRM ObjectId is 24 hex characters)
        lead_id_str = str(lead.lead_id or "")
        has_crm_id = 1 if (len(lead_id_str) == 24 and lead_id_str != lead.phone) else 0

        # 6. Prefer pre-existing CRM/portal leads over auto-created inbound_ placeholders
        not_auto_inbound = 0 if lead_id_str.startswith("inbound_") else 1

        # 7. Welcomed/engaged status
        welcomed = 1 if getattr(lead, "welcome_whatsapp_sent", False) else 0

        # 8. Most recent customer inbound message
        last_cust_msg = lead.last_customer_message_at or datetime.min.replace(tzinfo=timezone.utc)

        # 9. Most recent activity (last_seen_at or updated_at)
        last_active = lead.last_seen_at or lead.updated_at or datetime.min.replace(tzinfo=timezone.utc)

        # 10. Record creation timestamp
        created = lead.created_at or datetime.min.replace(tzinfo=timezone.utc)

        # 11. Deterministic tie-breaker: highest primary key id
        pk_id = lead.id or 0

        return (
            not_dup,
            non_historical,
            has_consent,
            conv_active,
            has_crm_id,
            not_auto_inbound,
            welcomed,
            last_cust_msg,
            last_active,
            created,
            pk_id,
        )

    @classmethod
    def _find_matching_leads(cls, db: Session, phone: str) -> List[models.Lead]:
        """
        Safely query candidate leads matching *phone* across formatting variations
        without unsafe substring/wildcard matching.
        """
        candidates = cls.get_candidate_phone_variants(phone)
        digit_variants = cls._get_digit_variants(phone)
        norm_target = normalize_phone(phone)

        stripped_phone_col = func.replace(
            func.replace(
                func.replace(
                    func.replace(
                        func.replace(
                            func.replace(
                                func.replace(models.Lead.phone, "whatsapp:", ""),
                                "+", "",
                            ),
                            "-", "",
                        ),
                        " ", "",
                    ),
                    "(", "",
                ),
                ")", "",
            ),
            ".", "",
        )

        filters = [
            models.Lead.phone.in_(candidates),
            models.Lead.lead_id.in_(candidates),
        ]
        if digit_variants:
            filters.append(stripped_phone_col.in_(digit_variants))

        raw_matches: List[models.Lead] = (
            db.query(models.Lead)
            .filter(or_(*filters))
            .all()
        )

        # Strict post-filter on exact canonical phone equality (never accept partial substring matches)
        verified: List[models.Lead] = []
        for lead in raw_matches:
            if getattr(lead, "deleted", False):
                continue
            lead_phone_norm = normalize_phone(getattr(lead, "phone", None))
            if norm_target and lead_phone_norm:
                if lead_phone_norm == norm_target:
                    verified.append(lead)
            elif getattr(lead, "lead_id", None) in candidates:
                verified.append(lead)
        return verified

    @classmethod
    def _assess_ambiguity(
        cls,
        matching_leads: List[models.Lead],
        granted_channels_by_lead: Dict[int, Set[str]],
        revoked_lead_ids: Set[int],
    ) -> Tuple[bool, Optional[str], bool]:
        """
        Detect whether multiple active leads for the same normalized phone are ambiguous
        (conflicting opt-out/revocation, distinct emails, distinct CRM IDs, or split consent grants).
        """
        active_leads = [l for l in matching_leads if not getattr(l, "is_duplicate", False)]
        if len(active_leads) <= 1:
            has_opt = any(
                getattr(l, "opted_out", False) or getattr(l, "marketing_opted_out", False) or (l.id in revoked_lead_ids)
                for l in matching_leads
            )
            return False, None, has_opt

        opt_out_flags = [
            bool(getattr(l, "opted_out", False) or getattr(l, "marketing_opted_out", False) or (l.id in revoked_lead_ids))
            for l in active_leads
        ]
        has_any_opt_out = any(opt_out_flags)
        if has_any_opt_out and not all(opt_out_flags):
            return True, "conflicting_opt_out_or_revocation_across_duplicates", True

        distinct_emails = {
            str(l.email).strip().lower()
            for l in active_leads
            if getattr(l, "email", None) and str(l.email).strip()
        }
        if len(distinct_emails) > 1:
            return True, "distinct_emails_sharing_phone", has_any_opt_out

        distinct_crm_ids = {
            str(l.lead_id).strip()
            for l in active_leads
            if getattr(l, "lead_id", None)
            and len(str(l.lead_id).strip()) == 24
            and str(l.lead_id).strip() != str(getattr(l, "phone", "") or "")
        }
        if len(distinct_crm_ids) > 1:
            return True, "multiple_crm_identities_sharing_phone", has_any_opt_out

        # Split active consent records across multiple leads on the same channel
        for ch in ("whatsapp", "email"):
            leads_with_ch = [lid for lid, chs in granted_channels_by_lead.items() if ch in chs]
            if len(leads_with_ch) > 1:
                return True, f"split_{ch}_consent_records_across_duplicates", has_any_opt_out

        return False, None, has_any_opt_out

    @classmethod
    def inspect_phone_matches(cls, db: Session, phone: str) -> PhoneMatchInspection:
        """
        Read-only deterministic inspection of all Lead records matching *phone*.
        Never mutates, merges, deletes, or transfers consent records.
        """
        norm = normalize_phone(phone)
        if not phone:
            return PhoneMatchInspection("", [], None, False)

        matching_leads = cls._find_matching_leads(db, phone)
        if not matching_leads:
            return PhoneMatchInspection(norm, [], None, False)

        lead_ids = [l.id for l in matching_leads if getattr(l, "id", None) is not None]
        consented_ids, granted_channels, revoked_ids = cls._load_active_consent_lead_ids(db, lead_ids)
        sorted_leads = sorted(
            matching_leads,
            key=lambda l: cls._lead_canonical_sort_key(l, consented_ids),
            reverse=True,
        )
        is_ambiguous, amb_reason, has_opt_conflict = cls._assess_ambiguity(
            sorted_leads, granted_channels, revoked_ids
        )
        return PhoneMatchInspection(
            normalized_phone=norm,
            matching_leads=sorted_leads,
            canonical_lead=sorted_leads[0],
            is_ambiguous=is_ambiguous,
            ambiguity_reason=amb_reason,
            has_conflicting_opt_out=has_opt_conflict,
        )

    @classmethod
    def resolve(
        cls,
        db: Session,
        phone: str,
        request_id: Optional[str] = None,
        *,
        auto_merge: Optional[bool] = None,
    ) -> Optional[models.Lead]:
        """
        Resolve phone string to a single canonical Lead record.
        Never deletes leads or transfers consent evidence between records.
        Ambiguous duplicate records are surfaced for review and never auto-merged.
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

        inspection = cls.inspect_phone_matches(db, phone)
        matching_leads = inspection.matching_leads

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

        canonical_lead = inspection.canonical_lead
        duplicate_leads = matching_leads[1:]

        logger.warning(
            f"{req_tag}CANONICAL_LEAD_DUPLICATES_DETECTED | phone={mask_phone(phone)} | "
            f"candidate_count={len(matching_leads)} | canonical_lead_id={canonical_lead.id} | "
            f"duplicate_lead_ids={[d.id for d in duplicate_leads]} | "
            f"ambiguous={inspection.is_ambiguous} | ambiguity_reason={inspection.ambiguity_reason}"
        )

        if inspection.is_ambiguous:
            logger.warning(
                f"{req_tag}AMBIGUOUS_DUPLICATE_LEADS_REVIEW_REQUIRED | phone={mask_phone(phone)} | "
                f"reason={inspection.ambiguity_reason} | lead_ids={[l.id for l in matching_leads]} | "
                f"action=skip_auto_merge_surface_for_review"
            )
            try:
                db.add(
                    models.AuditLog(
                        event_type="AMBIGUOUS_DUPLICATE_LEADS_REVIEW_REQUIRED",
                        lead_id=canonical_lead.id,
                        phone=inspection.normalized_phone[:20] if inspection.normalized_phone else None,
                        request_id=request_id,
                        details={
                            "reason": inspection.ambiguity_reason,
                            "candidate_lead_ids": [l.id for l in matching_leads],
                            "selected_canonical_lead_id": canonical_lead.id,
                        },
                        severity="warning",
                    )
                )
                db.commit()
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
            return canonical_lead

        should_merge = getattr(settings, "AUTO_MERGE_DUPLICATE_LEADS", True) if auto_merge is None else auto_merge
        if should_merge:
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
