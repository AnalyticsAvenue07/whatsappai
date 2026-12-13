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

