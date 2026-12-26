"""
comm_utils.py — Communication utilities for Analytics Avenue CRM.

Provides:
  - normalize_name()          : Clean and title-case a lead's name
  - normalize_phone()         : Produce a clean E.164-style phone string
  - validate_email()          : Basic RFC-compliant email validation
  - get_source_label()        : Normalise CRM source strings to canonical labels
  - get_whatsapp_source_line(): Source-aware WhatsApp opening line
  - get_email_source_line()   : Source-aware email intro sentence
  - render_template()         : Load a template file and substitute {{key}} placeholders
  - load_template_or_inline() : Load file template with graceful fallback
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

# ── Template root ─────────────────────────────────────────────────────────────
# Resolves to  backend/templates/  regardless of the working directory.
_TEMPLATES_ROOT = Path(__file__).resolve().parent.parent.parent / "templates"


# ─────────────────────────────────────────────────────────────────────────────
# Name normalisation
# ─────────────────────────────────────────────────────────────────────────────

def normalize_name(raw: Optional[str]) -> str:
    """
    Return a clean, title-cased display name.

    Rules:
      - Strip leading/trailing whitespace
      - Collapse internal multiple spaces to single space
      - Title-case the result
      - Return "Valued Customer" if the result is empty or only punctuation/digits

    Examples:
      "  rahul sharma "  → "Rahul Sharma"
      "PRIYA MEHTA"      → "Priya Mehta"
      ""                 → "Valued Customer"
      None               → "Valued Customer"
    """
    if not raw:
        return "Valued Customer"
    cleaned = " ".join(raw.strip().split())
    if not cleaned or not re.search(r"[a-zA-Z]", cleaned):
        return "Valued Customer"
    return cleaned.title()


# ─────────────────────────────────────────────────────────────────────────────
# Phone normalisation
# ─────────────────────────────────────────────────────────────────────────────

def normalize_phone(raw: Optional[str]) -> str:
    """
    Return a clean numeric phone string suitable for WhatsApp.

    Rules:
      - Strip 'whatsapp:' prefix and zero-width / formatting characters
      - Remove +, spaces, dashes, parentheses, dots
      - Handle leading zeroes (0... or 0091...) and prepend 91 for Indian mobile numbers

    Examples:
      "+91 98765 43210"   → "919876543210"
      "+91-9025279547"    → "919025279547"
      "9876543210"        → "919876543210"
      "09876543210"       → "919876543210"
      "whatsapp:+91..."   → "91..."
      ""                  → ""
    """
    if not raw:
        return ""
    cleaned = str(raw).replace("whatsapp:", "")
    cleaned = re.sub(r"[\s\-\(\)\.\+\u200b-\u200f\ufeff]+", "", cleaned).strip()

    # Strip international 00 prefix before country code 91 (e.g. 00919025279547)
    if len(cleaned) == 14 and cleaned.startswith("0091") and cleaned[4] in "6789":
        cleaned = cleaned[2:]
    # Strip leading zero for 11-digit Indian phone (e.g. 09876543210)
    elif len(cleaned) == 11 and cleaned.startswith("0") and cleaned[1] in "6789":
        cleaned = cleaned[1:]
    # Strip leading zero after 91 (e.g. 9109876543210)
    elif len(cleaned) == 13 and cleaned.startswith("910") and cleaned[3] in "6789":
        cleaned = "91" + cleaned[3:]

    # Prefix 91 for bare 10-digit Indian numbers starting with 6-9
    if len(cleaned) == 10 and cleaned.isdigit():
        cleaned = "91" + cleaned
    return cleaned


def format_e164_phone(raw: Optional[str]) -> str:
    """Return canonical E.164 representation with leading '+' (e.g. '+919025279547')."""
    norm = normalize_phone(raw)
    if not norm:
        return ""
    return f"+{norm}" if not norm.startswith("+") else norm


# Common dummy numbers that predictably fail on Meta Cloud API
_KNOWN_DUMMY_NUMBERS = {
    "1234567890", "0123456789",
    "911234567890", "910123456789",
}


def validate_phone_number(raw: Optional[str]) -> Tuple[bool, str, Optional[str]]:
    """
    Validate and normalize phone number before WhatsApp delivery to prevent
    predictable 131049/131026/131030 Meta delivery failures due to malformed input.

    Returns:
        (is_valid: bool, normalized_phone: str, error_reason: Optional[str])
    """
    if not raw or not str(raw).strip():
        return False, "", "phone_empty"

    normalized = normalize_phone(raw)

    if not normalized.isdigit():
        return False, normalized, "contains_non_digits"

    # Reject obvious dummy repeated digits (e.g. 0000000000, 9999999999, 1111111111)
    if len(set(normalized)) <= 1:
        return False, normalized, "dummy_repeated_digits"

    # Reject known sequence dummies
    if normalized in _KNOWN_DUMMY_NUMBERS:
        return False, normalized, "dummy_sequential_number"

    # Total E.164 length check (10 to 15 digits)
    num_len = len(normalized)
    if num_len < 10 or num_len > 15:
        return False, normalized, f"invalid_phone_length_{num_len}"

    # Indian number specific validation (country code 91)
    if normalized.startswith("91") and num_len == 12:
        national_part = normalized[2:]
        if len(set(national_part)) <= 1:
            return False, normalized, "dummy_repeated_digits"
        # In India, mobile numbers MUST start with 6, 7, 8, or 9
        if national_part[0] not in ("6", "7", "8", "9"):
            return False, normalized, f"invalid_indian_mobile_prefix_{national_part[0]}"
    elif normalized.startswith("91") and num_len != 12:
        return False, normalized, f"invalid_indian_phone_length_{num_len}"
    else:
        # International numbers
        if normalized.startswith("0"):
            return False, normalized, "country_code_cannot_start_with_zero"

    return True, normalized, None



# ─────────────────────────────────────────────────────────────────────────────
# Email validation
# ─────────────────────────────────────────────────────────────────────────────

# Simple but effective RFC-5322-ish pattern (no DNS lookup)
_EMAIL_RE = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*\.[a-zA-Z]{2,}$"
)


def validate_email(addr: Optional[str]) -> bool:
    """
    Return True if *addr* looks like a valid email address.

    Checks:
      - Not None / empty
      - Contains exactly one '@'
      - Matches a minimal RFC-5322 pattern
      - Total length ≤ 254 characters (RFC-5321 limit)
    """
    if not addr or "@" not in addr or len(addr) > 254:
        return False
    return bool(_EMAIL_RE.match(addr.strip()))


def get_cc_recipients(
    to_email: Optional[str] = None,
    cc_override: Optional[Union[str, List[str]]] = None,
) -> List[str]:
    """
    Resolve and validate CC recipient email addresses for outbound emails.
    Excludes the primary recipient (to_email) to prevent duplicate delivery or SMTP bounce.
    """
    DEFAULT_CC = (
        "madhu.consultant@analyticsavenue.in, "
        "vetri.consultant@analyticsavenue.in, "
        "subramanidatascientist@gmail.com, "
        "suba.consultant@analyticsavenue.in, "
        "Lavanya.consultant@analyticsavenue.in"
    )
    if cc_override is not None:
        raw_cc = cc_override
    else:
        try:
            from app.config import settings
            raw_cc = getattr(settings, "SMTP_CC_EMAIL", DEFAULT_CC)
        except Exception:
            raw_cc = os.getenv("SMTP_CC_EMAIL", DEFAULT_CC)

    if not raw_cc:
        return []

    if isinstance(raw_cc, str):
        candidates = [
            item.strip()
            for item in raw_cc.replace(";", ",").split(",")
            if item.strip()
        ]
    elif isinstance(raw_cc, (list, tuple, set)):
        candidates = [
            str(item).strip()
            for item in raw_cc
            if item and str(item).strip()
        ]
    else:
        candidates = []

    norm_to = ""
    if to_email:
        import email.utils
        _, parsed_to = email.utils.parseaddr(to_email)
        norm_to = (parsed_to or to_email).strip().lower()

    valid_cc: List[str] = []
    seen = set()

    for candidate in candidates:
        import email.utils
        _, parsed_addr = email.utils.parseaddr(candidate)
        clean_addr = (parsed_addr or candidate).strip()
        norm_addr = clean_addr.lower()

        if norm_addr and norm_addr != norm_to and norm_addr not in seen:
            if validate_email(clean_addr):
                valid_cc.append(clean_addr)
                seen.add(norm_addr)
            else:
                logger.warning(f"INVALID_CC_EMAIL_SKIPPED | cc_email={candidate!r}")

    return valid_cc


# ─────────────────────────────────────────────────────────────────────────────
# Source canonicalisation
# ─────────────────────────────────────────────────────────────────────────────

# Maps raw source values (lower-cased) to canonical display labels
_SOURCE_MAP: Dict[str, str] = {
    "facebook":         "Facebook",
    "fb":               "Facebook",
    "facebook ads":     "Facebook",
    "facebook lead":    "Facebook",
    "website":          "Website",
    "web":              "Website",
    "landing page":     "Website",
    "google":           "Google",
    "google ads":       "Google",
    "google sheets":    "Google Sheets",
    "sheets":           "Google Sheets",
    "whatsapp":         "WhatsApp",
    "whatsapp chat":    "WhatsApp",
    "manual":           "Manual Entry",
    "manual entry":     "Manual Entry",
    "manual lead":      "Manual Entry",
    "telecrm":          "TeleCRM",
    "tele crm":         "TeleCRM",
    "crm":              "TeleCRM",
    "inbound":          "Inbound",
    "referral":         "Referral",
    "instagram":        "Instagram",
    "linkedin":         "LinkedIn",
}


# Canonical normalized lead source values (Phase 2)
CANONICAL_LEAD_SOURCES = ("FACEBOOK", "INSTAGRAM", "MANUAL", "WEBSITE", "OTHER", "UNKNOWN")


def _extract_nested_value(containers: List[Dict], *keys: str):
    """Return the first non-empty value found across ordered dict containers."""
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in keys:
            if key in container and container[key] is not None:
                val = container[key]
                if isinstance(val, str):
                    if val.strip():
                        return val.strip()
                else:
                    return val
    return None


def _parse_iso_timestamp_safe(val) -> Optional[str]:
    """Parse Unix seconds/ms or ISO string into UTC ISO-8601 string without inventing one."""
    from datetime import datetime, timezone
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        dt = val if val.tzinfo else val.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(val, (int, float)):
        try:
            sec = val / 1000.0 if val > 1e12 else float(val)
            return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
        except Exception:
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            try:
                num = float(s)
                sec = num / 1000.0 if num > 1e12 else num
                return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
            except Exception:
                return None
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        except Exception:
            return None
    return None


def normalize_lead_source(raw_source: Optional[str], raw_payload: Optional[Dict] = None) -> str:
    """
    Normalize a raw lead source string (and optional payload metadata) into one of:
      FACEBOOK | INSTAGRAM | MANUAL | WEBSITE | OTHER | UNKNOWN
    """
    candidates: List[str] = []
    if raw_source and str(raw_source).strip():
        candidates.append(str(raw_source).strip())

    if isinstance(raw_payload, dict):
        fields = raw_payload.get("fields") if isinstance(raw_payload.get("fields"), dict) else {}
        for c in (fields, raw_payload):
            for key in ("platform", "source", "lead_source", "leadSource", "utm_source", "channel", "origin"):
                v = c.get(key)
                if v and str(v).strip():
                    candidates.append(str(v).strip())
        # Detect Facebook/Instagram leadgen metadata if source text is generic/missing
        has_fb_meta = any(
            (fields.get(k) or raw_payload.get(k))
            for k in ("fb_campaign_id", "facebook_campaign_id", "fb_ad_id", "facebook_ad_id", "fb_form_id", "facebook_form_id", "leadgen_form_id")
        )
    else:
        has_fb_meta = False

    for cand in candidates:
        low = cand.lower()
        # Check Instagram first (some strings say "meta instagram" or "ig_lead")
        if any(tok in low for tok in ("instagram", "ig ", "ig_", "ig-", "insta")) or low == "ig":
            return "INSTAGRAM"
        if any(tok in low for tok in ("facebook", "fb ", "fb_", "fb-", "meta lead", "fb_lead", "lead_ads", "leadgen")) or low == "fb":
            return "FACEBOOK"
        if any(tok in low for tok in ("manual", "admin entry", "admin_entry", "walk-in", "walk in", "added by")):
            return "MANUAL"
        if any(tok in low for tok in ("website", "web form", "web_form", "landing page", "landing_page", "web_lead", "portal")) or low == "web":
            return "WEBSITE"

    if has_fb_meta:
        return "FACEBOOK"

    # Generic CRM/sync placeholders with no actual channel provenance
    if not candidates:
        return "UNKNOWN"
    meaningful = [
        c for c in candidates
        if c.lower() not in ("unknown", "n/a", "na", "none", "-", "telecrm", "tele crm", "crm")
    ]
    if not meaningful:
        return "UNKNOWN"
    return "OTHER"


def extract_field_data_channel_consent(
    raw_payload: Optional[Dict],
    channel: str,
    *,
    raw_source: Optional[str] = None,
) -> Optional[Dict]:
    """
    Extract an explicit, channel-specific consent grant or denial from Facebook/TeleCRM
    `field_data` / `form_fields` entries without ever fabricating permission evidence.

    Rules:
      - Pure contact fields (e.g. `email`, `phone`, `whatsapp_number`, `full_name`) are ignored.
      - Generic enquiry fields (e.g. `enquiry_course`) are ignored.
      - Entry name/text MUST explicitly mention BOTH the target channel AND explicit
        permission/opt-in/consent language (e.g. `whatsapp_opt_in`, `email_consent`,
        "receive updates on WhatsApp", "agree to email updates").
      - Selection MUST be explicitly affirmative or explicitly negative.
      - Conflicting entries fail closed with `conflict=True` and `granted=False`.
    """
    norm_ch = str(channel or "").strip().lower()
    if norm_ch not in ("email", "whatsapp"):
        return None
    if not isinstance(raw_payload, dict):
        return None

    payload = raw_payload
    if isinstance(payload.get("raw_payload"), dict) and "fields" not in payload and "consent" not in payload:
        payload = payload["raw_payload"]

    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    form_data = payload.get("form_data") if isinstance(payload.get("form_data"), dict) else {}
    meta_block = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    fb_block = payload.get("facebook") if isinstance(payload.get("facebook"), dict) else {}
    custom_fields = fields.get("custom_fields") if isinstance(fields.get("custom_fields"), dict) else (
        payload.get("custom_fields") if isinstance(payload.get("custom_fields"), dict) else {}
    )
    containers = [fields, custom_fields, form_data, meta_block, fb_block, payload]

    form_fields_list = (
        payload.get("field_data")
        or fields.get("field_data")
        or form_data.get("field_data")
        or meta_block.get("field_data")
        or fb_block.get("field_data")
        or payload.get("form_fields")
        or fields.get("form_fields")
        or form_data.get("form_fields")
        or (fields.get("custom_fields") if isinstance(fields.get("custom_fields"), list) else None)
        or (payload.get("custom_fields") if isinstance(payload.get("custom_fields"), list) else None)
        or []
    )
    if not isinstance(form_fields_list, list) or not form_fields_list:
        return None

    source_norm = normalize_lead_source(raw_source, payload)
    fb_form_id = _extract_nested_value(
        containers, "fb_form_id", "facebook_form_id", "meta_form_id", "leadgen_form_id", "form_id"
    )
    default_src = _extract_nested_value(
        containers,
        *(f"{p}_consent_source" for p in ([norm_ch] + (["wa"] if norm_ch == "whatsapp" else []))),
        "consent_source", "opt_in_source",
    ) or (
        f"facebook_lead_form:{str(fb_form_id).strip()}"
        if (fb_form_id and source_norm in ("FACEBOOK", "INSTAGRAM"))
        else None
    )
    ch_aliases = [norm_ch] + (["wa"] if norm_ch == "whatsapp" else [])
    default_ts_raw = _extract_nested_value(
        containers,
        *(f"{p}_{s}" for p in ch_aliases for s in ("consent_timestamp", "consent_at")),
        "consent_timestamp", "consent_at", "opt_in_timestamp", "consent_given_at",
        "leadgen_created_time", "form_submitted_at", "source_timestamp",
    )
    default_ev_ref = _extract_nested_value(
        containers,
        *(f"{p}_{s}" for p in ch_aliases for s in ("consent_evidence_reference", "consent_evidence_ref", "evidence_reference", "evidence_ref", "consent_evidence")),
        "consent_evidence_reference", "consent_evidence_ref", "evidence_reference", "evidence_ref", "consent_evidence",
    )

    affirmative_tokens = {
        "true", "yes", "1", "opted_in", "granted", "consented", "approved",
        "agree", "agreed", "checked", "i agree", "i consent",
        "yes, i agree", "yes i agree", "yes, i consent", "yes i consent",
        "yes_i_agree", "yes_i_consent", "yes, please", "yes, send me updates",
        "yes, contact me", "yes, contact me on whatsapp", "yes, email me",
    }
    negative_tokens = {
        "false", "no", "0", "opted_out", "denied", "unsubscribed", "revoked",
        "disagree", "declined", "no, thanks", "no thanks", "no, do not contact",
        "no do not contact", "i disagree", "do not contact", "opt out",
    }
    explicit_perm_phrases = (
        "consent", "opt_in", "opt-in", "optin", "permission", "agree", "receive",
        "updates", "contact me", "subscribe", "send me", "marketing", "notifications",
    )
    contact_only_names = {
        "email", "email_address", "emailaddress", "work_email", "user_email",
        "phone", "phone_number", "phonenumber", "mobile", "mobile_number",
        "whatsapp", "whatsapp_number", "wa_number", "contact_number", "full_name", "name",
    }

    matches: List[Dict] = []
    for entry in form_fields_list:
        if not isinstance(entry, dict):
            continue
        q_name = str(entry.get("name") or entry.get("question") or entry.get("label") or entry.get("key") or "").strip()
        q_text = str(entry.get("permission_text") or entry.get("text") or entry.get("question") or entry.get("label") or q_name).strip()
        if not q_name and not q_text:
            continue

        name_key = q_name.lower().strip()
        if name_key in contact_only_names and q_text.lower().strip() == name_key:
            continue

        q_low = f"{q_name} {q_text}".lower()
        has_perm_intent = any(p in q_low for p in explicit_perm_phrases)
        if not has_perm_intent:
            continue

        if norm_ch == "whatsapp":
            matches_channel = ("whatsapp" in q_low) or bool(re.search(r"\bwa\b|wa_", q_low))
        else:
            matches_channel = ("email" in q_low) or ("e-mail" in q_low)
        if not matches_channel:
            continue

        raw_vals = entry.get("values")
        if isinstance(raw_vals, list):
            selection = ", ".join(str(v) for v in raw_vals if v is not None).strip()
        else:
            selection = str(entry.get("value") if entry.get("value") is not None else entry.get("selection") or "").strip()
        sel_low = selection.lower()
        if sel_low in affirmative_tokens:
            granted_val: Optional[bool] = True
        elif sel_low in negative_tokens:
            granted_val = False
        else:
            granted_val = None

        entry_src = entry.get("source") or entry.get("consent_source") or default_src
        entry_ts_raw = entry.get("timestamp") or entry.get("consent_timestamp") or default_ts_raw
        entry_ts_iso = _parse_iso_timestamp_safe(entry_ts_raw)
        entry_ev = (
            entry.get("evidence_reference")
            or entry.get("evidence_ref")
            or default_ev_ref
            or (f"facebook_form:{str(fb_form_id).strip()}:{q_name}" if fb_form_id else f"field_data:{q_name}")
        )
        matches.append({
            "granted": granted_val,
            "raw_selection": selection,
            "permission_text": q_text,
            "source": str(entry_src).strip() if entry_src and str(entry_src).strip() else None,
            "timestamp": entry_ts_iso,
            "timestamp_raw": entry_ts_raw,
            "evidence_ref": str(entry_ev).strip() if entry_ev and str(entry_ev).strip() else None,
            "field_name": q_name,
        })

    if not matches:
        return None

    parsed_vals = [m["granted"] for m in matches]
    has_true = True in parsed_vals
    has_false = False in parsed_vals
    has_ambig = None in parsed_vals
    if has_true and has_false:
        return {
            "granted": False,
            "conflict": True,
            "ambiguous": False,
            "raw_selection": matches[0]["raw_selection"],
            "permission_text": matches[0]["permission_text"],
            "source": matches[0]["source"],
            "timestamp": matches[0]["timestamp"],
            "timestamp_raw": matches[0]["timestamp_raw"],
            "evidence_ref": matches[0]["evidence_ref"],
            "field_name": matches[0]["field_name"],
        }
    if has_ambig:
        return {
            "granted": None,
            "conflict": False,
            "ambiguous": True,
            "raw_selection": matches[0]["raw_selection"],
            "permission_text": matches[0]["permission_text"],
            "source": matches[0]["source"],
            "timestamp": matches[0]["timestamp"],
            "timestamp_raw": matches[0]["timestamp_raw"],
            "evidence_ref": matches[0]["evidence_ref"],
            "field_name": matches[0]["field_name"],
        }
    # Prefer the match with complete provenance if multiple identical entries exist
    chosen = next((m for m in matches if m["source"] and m["timestamp"]), matches[0])
    chosen["conflict"] = False
    chosen["ambiguous"] = False
    return chosen


def extract_source_and_permission_metadata(
    raw_source: Optional[str],
    raw_payload: Optional[Dict] = None,
) -> Dict:
    """
    Extract normalized source, Meta/Facebook IDs, source timestamp, and
    communication permission evidence verbatim from a TeleCRM/manual payload.

    Invariants:
      - Never infers permission from phone number or email address presence.
      - Distinguishes an enquiry submission (ENQUIRY_ONLY) from an explicit
        agreement to receive subsequent communications (EXPLICIT_AGREEMENT).
      - Never fabricates timestamps, sources, or permission texts.
    """
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    if isinstance(payload.get("raw_payload"), dict) and "fields" not in payload and "consent" not in payload:
        payload = payload["raw_payload"]

    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    form_data = payload.get("form_data") if isinstance(payload.get("form_data"), dict) else {}
    meta_block = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    fb_block = payload.get("facebook") if isinstance(payload.get("facebook"), dict) else {}
    custom_fields = fields.get("custom_fields") if isinstance(fields.get("custom_fields"), dict) else (
        payload.get("custom_fields") if isinstance(payload.get("custom_fields"), dict) else {}
    )
    containers = [fields, custom_fields, form_data, meta_block, fb_block, payload]

    source_norm = normalize_lead_source(raw_source, payload)

    fb_campaign_id = _extract_nested_value(
        containers, "fb_campaign_id", "facebook_campaign_id", "meta_campaign_id", "campaign_id", "utm_campaign_id", "ad_campaign_id"
    )
    fb_ad_id = _extract_nested_value(
        containers, "fb_ad_id", "facebook_ad_id", "meta_ad_id", "ad_id", "adset_id"
    )
    fb_form_id = _extract_nested_value(
        containers, "fb_form_id", "facebook_form_id", "meta_form_id", "leadgen_form_id", "form_id"
    )
    ts_raw = _extract_nested_value(
        containers,
        "source_timestamp", "leadgen_created_time", "form_submitted_at", "created_time",
        "submitted_at", "created_on", "createdAt", "created_at", "createDate",
    )
    source_timestamp = _parse_iso_timestamp_safe(ts_raw)

    # Preserve permission evidence verbatim without fabricating consent
    nested_consent = payload.get("consent") if isinstance(payload.get("consent"), dict) else {}
    evidence: Dict = {
        "lead_source": source_norm,
        "original_source": (raw_source or "").strip() or None,
        "fb_campaign_id": str(fb_campaign_id).strip() if fb_campaign_id is not None else None,
        "fb_ad_id": str(fb_ad_id).strip() if fb_ad_id is not None else None,
        "fb_form_id": str(fb_form_id).strip() if fb_form_id is not None else None,
        "source_timestamp": source_timestamp,
        "channels": {},
        "raw_form_questions": [],
        "enquiry_submitted": False,
    }

    # Inspect FB/IG field_data / form_fields / custom_fields arrays for exact question text & selection
    form_fields_list = (
        payload.get("field_data")
        or fields.get("field_data")
        or form_data.get("field_data")
        or meta_block.get("field_data")
        or fb_block.get("field_data")
        or payload.get("form_fields")
        or fields.get("form_fields")
        or form_data.get("form_fields")
        or (fields.get("custom_fields") if isinstance(fields.get("custom_fields"), list) else None)
        or (payload.get("custom_fields") if isinstance(payload.get("custom_fields"), list) else None)
        or []
    )
    affirmative_tokens = {
        "true", "yes", "1", "opted_in", "granted", "consented", "approved",
        "agree", "agreed", "checked", "i agree", "i consent",
        "yes, i agree", "yes i agree", "yes, i consent", "yes i consent",
        "yes_i_agree", "yes_i_consent", "yes, please", "yes, send me updates",
        "yes, contact me", "yes, contact me on whatsapp", "yes, email me",
    }
    negative_tokens = {
        "false", "no", "0", "opted_out", "denied", "unsubscribed", "revoked",
        "disagree", "declined", "no, thanks", "no thanks", "no, do not contact",
        "no do not contact", "i disagree", "do not contact", "opt out",
    }
    permission_keywords = (
        "consent", "opt_in", "opt-in", "optin", "permission", "agree", "receive",
        "updates", "contact me", "subscribe", "send me", "marketing", "notifications",
    )
    enquiry_only_keywords = ("enquiry", "inquiry", "submit", "interested", "request info", "callback", "brochure", "demo", "course")
    contact_only_names = {
        "email", "email_address", "emailaddress", "work_email", "user_email",
        "phone", "phone_number", "phonenumber", "mobile", "mobile_number",
        "whatsapp", "whatsapp_number", "wa_number", "contact_number", "full_name", "name",
    }

    if isinstance(form_fields_list, list):
        for entry in form_fields_list:
            if not isinstance(entry, dict):
                continue
            q_name = str(entry.get("name") or entry.get("question") or entry.get("label") or entry.get("key") or "").strip()
            q_text = str(entry.get("permission_text") or entry.get("text") or entry.get("question") or entry.get("label") or q_name).strip()
            raw_vals = entry.get("values")
            if isinstance(raw_vals, list):
                selection = ", ".join(str(v) for v in raw_vals if v is not None).strip()
            else:
                selection = str(entry.get("value") if entry.get("value") is not None else entry.get("selection") or "").strip()
            if not q_name and not q_text:
                continue
            q_low = f"{q_name} {q_text}".lower()
            sel_low = selection.lower()
            is_contact_field = q_name.lower().strip() in contact_only_names and q_text.lower().strip() == q_name.lower().strip()
            if not is_contact_field and any(k in q_low for k in permission_keywords):
                if sel_low in affirmative_tokens:
                    cls_tag = "EXPLICIT_AGREEMENT"
                elif sel_low in negative_tokens:
                    cls_tag = "DENIED"
                else:
                    cls_tag = "AMBIGUOUS"
            elif any(k in q_low for k in enquiry_only_keywords):
                cls_tag = "ENQUIRY_ONLY"
                evidence["enquiry_submitted"] = True
            else:
                cls_tag = "FORM_FIELD"
            evidence["raw_form_questions"].append({
                "name": q_name,
                "permission_text": q_text,
                "selection": selection,
                "classification": cls_tag,
                "source": entry.get("source") or _extract_nested_value(containers, "consent_source", "opt_in_source") or (
                    f"facebook_form:{fb_form_id}" if (fb_form_id and source_norm in ("FACEBOOK", "INSTAGRAM")) else None
                ),
                "timestamp": _parse_iso_timestamp_safe(
                    entry.get("timestamp") or _extract_nested_value(containers, "consent_timestamp", "opt_in_timestamp", "consent_given_at", "source_timestamp")
                ),
            })

    # Per-channel evidence summary (strictly factual, no inference)
    for ch in ("email", "whatsapp"):
        ch_aliases = [ch] + (["wa"] if ch == "whatsapp" else [])
        ch_nested = nested_consent.get(ch)
        ch_granted_raw = None
        ch_text = None
        ch_src = None
        ch_ts = None
        ch_ref = None
        ch_rev = None
        ch_scope = None
        if isinstance(ch_nested, dict):
            ch_granted_raw = ch_nested.get(
                "granted",
                ch_nested.get("opt_in", ch_nested.get("selection", ch_nested.get("status"))),
            )
            ch_text = ch_nested.get("permission_text") or ch_nested.get("consent_text") or ch_nested.get("disclaimer_text")
            ch_src = ch_nested.get("source") or ch_nested.get("consent_source")
            ch_ts = ch_nested.get("timestamp") or ch_nested.get("at") or ch_nested.get("consent_timestamp")
            ch_rev = ch_nested.get("revoked_at")
            ch_scope = ch_nested.get("scope") or ch_nested.get("permission_scope")
            ch_ref = (
                ch_nested.get("evidence_reference")
                or ch_nested.get("evidence_ref")
                or ch_nested.get("consent_evidence")
                or ch_nested.get("proof_id")
                or ch_nested.get("consent_id")
                or ch_nested.get("form_submission_id")
            )
        elif ch_nested is not None:
            ch_granted_raw = ch_nested

        if ch_granted_raw is None:
            key_names = (
                (
                    "email_consent", "email_opt_in", "email_optin", "opt_in_email",
                    "marketing_email_consent", "consent_email", "email_marketing_consent",
                    "newsletter_consent", "email_permission", "email_consent_status",
                    "email_opt_in_status", "receive_email_updates",
                    "Email Consent", "Email Opt-In", "Email Opt-in", "Email Permission",
                )
                if ch == "email"
                else (
                    "whatsapp_consent", "whatsapp_opt_in", "whatsapp_optin", "opt_in_whatsapp",
                    "wa_consent", "wa_opt_in", "wa_optin", "marketing_whatsapp_consent",
                    "consent_whatsapp", "whatsapp_marketing_consent", "whatsapp_permission",
                    "wa_permission", "whatsapp_consent_status", "wa_consent_status",
                    "whatsapp_opt_in_status", "wa_opt_in_status", "receive_whatsapp_updates",
                    "WhatsApp Consent", "WhatsApp Opt-In", "WhatsApp Opt-in", "WhatsApp Permission",
                )
            )
            ch_granted_raw = _extract_nested_value(containers, *key_names)
        if not ch_text:
            ch_text = _extract_nested_value(
                containers,
                *(f"{p}_{s}" for p in ch_aliases for s in ("permission_text", "consent_text", "disclaimer_text")),
                "permission_text", "consent_text", "disclaimer_text",
            )
        if not ch_src:
            ch_src = _extract_nested_value(
                containers,
                *(f"{p}_consent_source" for p in ch_aliases),
                "consent_source", "opt_in_source",
            )
            if not ch_src and fb_form_id and source_norm in ("FACEBOOK", "INSTAGRAM") and ch_granted_raw is not None:
                ch_src = f"facebook_lead_form:{str(fb_form_id).strip()}"
        if not ch_ts:
            ch_ts = _extract_nested_value(
                containers,
                *(f"{p}_{s}" for p in ch_aliases for s in ("consent_timestamp", "consent_at")),
                "consent_timestamp", "consent_at", "opt_in_timestamp", "consent_given_at",
            )
        if not ch_rev:
            ch_rev = _extract_nested_value(
                containers,
                *(f"{p}_revoked_at" for p in ch_aliases),
                "revoked_at",
            )
        if not ch_ref:
            ch_ref = _extract_nested_value(
                containers,
                *(f"{p}_{s}" for p in ch_aliases for s in ("consent_evidence_reference", "consent_evidence_ref", "evidence_reference", "evidence_ref", "consent_evidence")),
                "consent_evidence_reference", "consent_evidence_ref", "evidence_reference", "evidence_ref", "consent_evidence",
            )

        # Fallback to explicit channel-specific permission entries in FB/IG field_data
        fd_match = None
        if ch_granted_raw is None:
            fd_match = extract_field_data_channel_consent(payload, ch, raw_source=raw_source)
            if fd_match is not None:
                ch_granted_raw = fd_match.get("raw_selection")
                ch_text = ch_text or fd_match.get("permission_text")
                ch_src = ch_src or fd_match.get("source")
                ch_ts = ch_ts or fd_match.get("timestamp")
                ch_ref = ch_ref or fd_match.get("evidence_ref")

        ch_ts_iso = _parse_iso_timestamp_safe(ch_ts)
        ch_rev_iso = _parse_iso_timestamp_safe(ch_rev)
        sel_str = str(ch_granted_raw).strip().lower() if ch_granted_raw is not None else None
        if fd_match is not None and fd_match.get("conflict"):
            sel_bool = False
        elif isinstance(ch_granted_raw, bool):
            sel_bool = ch_granted_raw
        elif sel_str in affirmative_tokens:
            sel_bool = True
        elif sel_str in negative_tokens:
            sel_bool = False
        else:
            sel_bool = None

        if ch_rev_iso is not None:
            classification = "REVOKED"
        elif fd_match is not None and fd_match.get("conflict"):
            classification = "CONFLICTING"
        elif sel_bool is True and ch_src and ch_ts_iso:
            classification = "EXPLICIT_AGREEMENT"
        elif sel_bool is True:
            classification = "INCOMPLETE_PROVENANCE"
        elif sel_bool is False:
            classification = "DENIED"
        elif evidence["enquiry_submitted"]:
            classification = "ENQUIRY_ONLY"
        elif ch_granted_raw is not None:
            classification = "AMBIGUOUS"
        else:
            classification = "MISSING"

        scope_val = (
            str(ch_scope).strip()
            if ch_scope and str(ch_scope).strip()
            else (f"marketing_{ch}" if classification in ("EXPLICIT_AGREEMENT", "DENIED", "REVOKED", "INCOMPLETE_PROVENANCE") else None)
        )
        evidence["channels"][ch] = {
            "selection": ch_granted_raw if ch_granted_raw is None or isinstance(ch_granted_raw, (bool, int, float, str)) else str(ch_granted_raw),
            "permission_text": str(ch_text).strip() if ch_text else None,
            "source": str(ch_src).strip() if ch_src else None,
            "timestamp": ch_ts_iso,
            "revoked_at": ch_rev_iso,
            "scope": scope_val,
            "evidence_ref": str(ch_ref).strip() if ch_ref else None,
            "classification": classification,
        }

    return {
        "source_normalized": source_norm,
        "fb_campaign_id": evidence["fb_campaign_id"],
        "fb_ad_id": evidence["fb_ad_id"],
        "fb_form_id": evidence["fb_form_id"],
        "source_timestamp": source_timestamp,
        "permission_evidence": evidence,
    }


def get_source_label(raw: Optional[str]) -> str:
    """
    Return a human-readable, canonical source label.

    Examples:
      "FACEBOOK"       → "Facebook"
      "google ads"     → "Google"
      "manual entry"   → "Manual Entry"
      ""               → "Direct"
      None             → "Direct"
    """
    if not raw or not raw.strip():
        return "Direct"
    key = raw.strip().lower()
    return _SOURCE_MAP.get(key, raw.strip().title())


# ─────────────────────────────────────────────────────────────────────────────
# Source-aware opening lines
# ─────────────────────────────────────────────────────────────────────────────

# WhatsApp opening lines per canonical source
_WA_SOURCE_LINES: Dict[str, str] = {
    "Facebook":     "Thank you for reaching out to us via *Facebook*.",
    "Google":       "Thank you for finding us through *Google* and reaching out.",
    "Google Sheets":"Thank you for connecting with *Analytics Avenue*.",
    "Website":      "Thank you for visiting our *website* and getting in touch with us.",
    "WhatsApp":     "Thank you for messaging us directly on *WhatsApp*.",
    "Manual Entry": "Thank you for connecting with *Analytics Avenue Research and Development*.",
    "TeleCRM":      "Thank you for your interest in *Analytics Avenue*.",
    "Instagram":    "Thank you for reaching out to us via *Instagram*.",
    "LinkedIn":     "Thank you for connecting with us on *LinkedIn*.",
    "Referral":     "Thank you for being referred to *Analytics Avenue*.",
    "Direct":       "Thank you for connecting with *Analytics Avenue Research and Development*.",
}

# Email intro sentences per canonical source
_EMAIL_SOURCE_LINES: Dict[str, str] = {
    "Facebook":     "You connected with us via <strong>Facebook</strong>, and we are delighted to follow up.",
    "Google":       "You found us through <strong>Google</strong> — we are glad you reached out.",
    "Google Sheets":"Thank you for submitting your details through our registration form.",
    "Website":      "You reached out through our <strong>website</strong>, and we are glad you did.",
    "WhatsApp":     "You contacted us on <strong>WhatsApp</strong>, and we wanted to follow up by email.",
    "Manual Entry": "Your details were added to our system by the <strong>Analytics Avenue team</strong>.",
    "TeleCRM":      "Your enquiry was received through our <strong>CRM system</strong>.",
    "Instagram":    "You reached out to us via <strong>Instagram</strong> — thank you for connecting.",
    "LinkedIn":     "You connected with us on <strong>LinkedIn</strong> — thank you for reaching out.",
    "Referral":     "You were referred to us — welcome to <strong>Analytics Avenue</strong>.",
    "Direct":       "You connected with us at <strong>Analytics Avenue Research and Development</strong>.",
}


def get_whatsapp_source_line(source: Optional[str]) -> str:
    """Return the source-specific WhatsApp opening sentence."""
    label = get_source_label(source)
    return _WA_SOURCE_LINES.get(label, _WA_SOURCE_LINES["Direct"])


def get_email_source_line(source: Optional[str]) -> str:
    """Return the source-specific email intro sentence (may contain HTML)."""
    label = get_source_label(source)
    return _EMAIL_SOURCE_LINES.get(label, _EMAIL_SOURCE_LINES["Direct"])


# ─────────────────────────────────────────────────────────────────────────────
# Template rendering
# ─────────────────────────────────────────────────────────────────────────────

def render_template(relative_path: str, context: Dict[str, str]) -> Optional[str]:
    """
    Load a template file and substitute ``{{key}}`` placeholders.

    Parameters
    ----------
    relative_path : Path relative to the ``templates/`` directory.
                    Example: ``"email/welcome.html"`` or ``"whatsapp/greeting.txt"``
    context       : Dictionary mapping placeholder names to replacement values.

    Returns
    -------
    Rendered string, or None if the file cannot be read.

    The substitution is non-destructive: any ``{{key}}`` that has no entry
    in *context* is left unchanged, so callers can do multi-pass rendering.
    """
    template_path = _TEMPLATES_ROOT / relative_path
    try:
        text = template_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning(
            f"TEMPLATE_NOT_FOUND | path={template_path} | "
            "falling back to inline template"
        )
        return None
    except OSError as exc:
        logger.error(f"TEMPLATE_READ_ERROR | path={template_path} | error={exc}")
        return None

    for key, value in context.items():
        text = text.replace("{{" + key + "}}", value or "")

    return text


def load_template_or_inline(
    relative_path: str,
    context: Dict[str, str],
    inline_fallback: str,
) -> str:
    """
    Try to render a file template; fall back to *inline_fallback* if unavailable.

    This ensures the system always produces a message even if the template
    directory is misconfigured in production.
    """
    rendered = render_template(relative_path, context)
    if rendered is not None:
        return rendered

    # Apply context substitution to the inline fallback too
    result = inline_fallback
    for key, value in context.items():
        result = result.replace("{{" + key + "}}", value or "")
    return result


def mask_phone(phone: Optional[str]) -> str:
    """Masks phone number for safe logging: e.g. +91 9876543210 -> +91 98****3210."""
    if not phone:
        return "UNKNOWN_PHONE"
    digits = [c for c in phone if c.isdigit()]
    if len(digits) < 6:
        return "****"
    cleaned = "".join(digits)
    return f"+{cleaned[:4]}****{cleaned[-4:]}"


def mask_email(email: Optional[str]) -> str:
    """Masks email for safe logging: e.g. deepak@example.com -> d***@example.com."""
    if not email or "@" not in email:
        return "UNKNOWN_EMAIL"
    parts = email.split("@")
    user, domain = parts[0], parts[1]
    if len(user) <= 1:
        masked_user = "*"
    else:
        masked_user = f"{user[0]}***"
    return f"{masked_user}@{domain}"


def mask_secret(secret: Optional[str], keep_prefix: int = 4, keep_suffix: int = 2) -> str:
    """Masks secret tokens and keys: e.g. gsk_1234567890abcdef -> gsk_****ef."""
    if not secret:
        return "[NOT_SET]"
    if len(secret) <= (keep_prefix + keep_suffix):
        return "****"
    return f"{secret[:keep_prefix]}****{secret[-keep_suffix:]}"

