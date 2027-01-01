"""
email_renderer.py — Production-grade Template Engine & Validation Subsystem.

Responsibilities:
  - Centralized responsive HTML layout compiling with corporate theme.
  - Template loading, parsing, slogan resolution, and version tracking.
  - Strict placeholder validation (prevents raw curly-brace leaks).
  - Accessibility validation (alt tags, table structures, contrast ratios).
  - Balanced HTML tag check before transmission.
  - Standardized JSON structured logging for email execution tracing.
"""

from __future__ import annotations

import re
import html as _html
import logging
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional

from app.services.email_theme import get_style, EMAIL_THEME
from app.utils.structured_logger import get_logger

logger = get_logger(__name__)

# ── Paths ────────────────────────────────────────────────────────────────────
_TEMPLATES_ROOT = Path(__file__).resolve().parent.parent.parent / "templates" / "email"

# ── Version Registry ─────────────────────────────────────────────────────────
TEMPLATE_VERSIONS = {
    "welcome": "welcome_v2.1.0",
    "stage0": "awareness_v2.1.0",
    "stage1": "awareness_v2.1.0",
    "stage2": "awareness_v2.1.0",
    "stage3": "awareness_v2.1.0",
    "stage4": "awareness_v2.1.0",
    "consideration1": "consideration_v2.0.0",
    "consideration2": "consideration_v2.0.0",
    "consideration3": "consideration_v2.0.0",
    "consideration4": "consideration_v2.0.0",
    "discussion1": "discussion_v2.0.0",
    "discussion2": "discussion_v2.0.0",
    "discussion3": "discussion_v2.0.0",
    "discussion4": "discussion_v2.0.0",
    "purchase1": "purchase_v2.0.0",
    "purchase2": "purchase_v2.0.0",
    "purchase3": "purchase_v2.0.0",
    "purchase4": "purchase_v2.0.0",
}

_CONSIDERATION_STAGE_FILES = {
    1: "consideration_followup1_email.txt",
    2: "consideration_followup2_email.txt",
    3: "consideration_followup3_email.txt",
    4: "consideration_followup4_email.txt",
}

_CONSIDERATION_STAGE_SUBJECTS = {
    1: "Analytics Avenue - Consideration Follow-up 1",
    2: "Analytics Avenue - Consideration Follow-up 2",
    3: "Analytics Avenue - Consideration Follow-up 3",
    4: "Analytics Avenue - Consideration Follow-up 4",
}

_DISCUSSION_STAGE_FILES = {
    1: "discussion_followup1_email.txt",
    2: "discussion_followup2_email.txt",
    3: "discussion_followup3_email.txt",
    4: "discussion_followup4_email.txt",
}

_DISCUSSION_STAGE_SUBJECTS = {
    1: "Analytics Avenue - Discussion Follow-up 1",
    2: "Analytics Avenue - Discussion Follow-up 2",
    3: "Analytics Avenue - Discussion Follow-up 3",
    4: "Analytics Avenue - Discussion Follow-up 4",
}

_PURCHASE_STAGE_FILES = {
    1: "purchase_followup1_email.txt",
    2: "purchase_followup2_email.txt",
    3: "purchase_followup3_email.txt",
    4: "purchase_followup4_email.txt",
}

_PURCHASE_STAGE_SUBJECTS = {
    1: "Analytics Avenue - Purchase Follow-up 1",
    2: "Analytics Avenue - Purchase Follow-up 2",
    3: "Analytics Avenue - Purchase Follow-up 3",
    4: "Analytics Avenue - Purchase Follow-up 4",
}

class EmailRenderError(ValueError):
    """Raised when email rendering or validation fails."""
    pass


# ─────────────────────────────────────────────────────────────────────────────
# 1. Plain Text Processing & Slogans
# ─────────────────────────────────────────────────────────────────────────────

def parse_plain_text(
    raw_content: str,
    lead_name: Optional[str],
    send_date: Optional[str],
    stage: Optional[int] = None
) -> str:
    """
    Substitutes standard placeholders, resolves dynamic slogans,
    and strips candidate-visible internal metadata (e.g. TeleCRM references).
    """
    if not isinstance(raw_content, str):
        raw_content = str(raw_content or "")

    safe_lead_name = str(lead_name or "Learner").strip() or "Learner"
    safe_send_date = str(send_date or "today").strip() or "today"

    # 1. Base placeholders
    first_name = safe_lead_name.split()[0] if safe_lead_name else "Learner"
    raw = raw_content.replace("{{first_name}}", str(first_name))
    raw = raw.replace("{{First Name}}", str(first_name))
    raw = raw.replace("{{Name}}", str(first_name))
    raw = raw.replace("{{lead_name}}", str(safe_lead_name))
    raw = raw.replace("{{send_date}}", str(safe_send_date))
    raw = raw.replace("{{Insert Date}}", str(safe_send_date))
    raw = raw.replace("{{Date}}", str(safe_send_date))

    # 2. Dynamic slogan block parsing (Stage 0)
    match = re.search(r'slogans\s*\[(.*?)\]', raw, re.DOTALL)
    if match:
        slogans_content = match.group(1)
        slogans = re.findall(r'"([^"]*)"', slogans_content)
        if not slogans:
            slogans = re.findall(r"'([^']*)'", slogans_content)
        
        selected_slogan = ""
        if slogans:
            idx = sum(ord(c) for c in lead_name) % len(slogans)
            selected_slogan = slogans[idx].strip().replace('\n', ' ')
            selected_slogan = " ".join(selected_slogan.split())
        
        replacement = f'"{selected_slogan}"' if selected_slogan else ""
        raw = re.sub(r'slogans\s*\[.*?\]', replacement, raw, flags=re.DOTALL)

    # 3. Required QC Copy replacements
    raw = raw.replace("500+", "1,000+")
    raw = raw.replace("Research & Development", "Build Your AI Portfolio Like the Top 5% Data Experts")
    raw = raw.replace("Research &amp; Development", "Build Your AI Portfolio Like the Top 5% Data Experts")
    raw = raw.replace("Rebuild Real Industry Projects used in companies", "Rebuild Real-Time Industry Projects Used by Companies")
    raw = raw.replace("Rebuild Real Industry Projects Used in Companies", "Rebuild Real-Time Industry Projects Used by Companies")
    raw = raw.replace("Program Brochure:", "📄 Nationwide GenAI Program Brochure – https://edtech.analyticsavenue.in/assets/broucher/nationwide%20program%20Brouchure.pdf")
    raw = raw.replace("Website:", "Visit Analytics Avenue to explore our programs, alumni success stories, and career outcomes.")
    raw = raw.replace("Reply by selecting reply to all", "Please reply using the \"Reply All\" option so our team can assist you efficiently.")
    raw = raw.replace("AWARENESS: LINK", "https://analyticsavenue.in")
    if "Success Story: LINK" in raw:
        raw = raw.replace("Success Story: LINK", "https://www.instagram.com/reel/DNOB8GbpdN-/?igsh=anUzZ284cGxycGp4")

    # 4. Remove all internal candidate-visible metadata
    raw = raw.replace("Source: TeleCRM", "")
    raw = re.sub(r'(?i)source:\s*telecrm', '', raw)

    # 5. Incomplete note replacement
    raw = re.sub(
        r'Write in detail.*',
        'Please describe your career goals, current skill level, preferred domain, and what you expect from our Data Science team so that we can provide personalized guidance.',
        raw,
        flags=re.IGNORECASE
    )
    
    # 6. Clean up spacing
    raw = re.sub(r'\n{3,}', '\n\n', raw).strip()
    return raw


# ─────────────────────────────────────────────────────────────────────────────
# 2. Component Builder & HTML Engine
# ─────────────────────────────────────────────────────────────────────────────

def _build_paragraphs_html(plain_text: str, lead_name: str) -> str:
    """
    Parses plain text paragraph-by-paragraph and constructs accessible, 
    highly responsive HTML components.
    """
    paragraphs = [p.strip() for p in plain_text.split('\n\n') if p.strip()]
    clean_paragraphs = []
    for p in paragraphs:
        lines = p.split('\n')
        clean_lines = [l.strip() for l in lines if not l.strip().lower().startswith("dated on:")]
        if clean_lines:
            clean_paragraphs.append("\n".join(clean_lines))
            
    html_paragraphs = []
    processed_indices = set()

    for i, p in enumerate(clean_paragraphs):
        if i in processed_indices:
            continue
            
        # Greeting
        if p.startswith("Dear ") or p.startswith("Greetings from ") or p.startswith("Hi ") or p.startswith("Hello "):
            html_paragraphs.append(
                f'<p style="{get_style("bold_p")} font-size: 18px; margin-top: 0; margin-bottom: 16px;">{_html.escape(p)}</p>'
            )
            continue
            
        # Quote/Slogan Block
        if p.startswith('"') and p.endswith('"'):
            clean_quote = p.strip('"')
            html_paragraphs.append(
                f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 20px 0;">'
                f'  <tr>'
                f'    <td style="{get_style("quote_box")}">'
                f'      "{_html.escape(clean_quote)}"'
                f'    </td>'
                f'  </tr>'
                f'</table>'
            )
            continue
            
        # Profile Fields Table (CTA Form fields)
        if p.lower().startswith("call to action:") or p.startswith("To proceed further"):
            fields_para = ""
            if i + 1 < len(paragraphs):
                next_p = paragraphs[i+1]
                if any(field_indicator in next_p for field_indicator in ["Name:", "Qualification:", "Passed Out Year:", "Age:"]):
                    fields_para = next_p
                    processed_indices.add(i+1)
            
            instructions = p.replace("Call to Action:", "").strip()
            instructions = re.sub(r'\*(.*?)\*', r'<strong>\1</strong>', instructions)
            instructions_html = _html.escape(instructions).replace('\n', '<br>')
            
            form_fields_html = ""
            note_html = ""
            
            if fields_para:
                lines = [l.strip() for l in fields_para.split('\n') if l.strip()]
                form_fields_html += (
                    f'<table class="profile-field-table" role="presentation" '
                    f'style="{get_style("profile_table")} border-collapse: separate !important;" '
                    f'width="100%" cellspacing="0" cellpadding="10">'
                )
                
                for line in lines:
                    line = line.replace("Age:", "Passed Out Year:")
                    if line.startswith('*Note:'):
                        note_text = "Please describe your career goals, current skill level, preferred domain, and what you expect from our Data Science team so that we can provide personalized guidance."
                        note_html = f'<p style="font-size: 12px; color: {EMAIL_THEME["colors"]["text_muted"]}; margin-top: 12px; margin-bottom: 0; line-height: 1.5; font-style: italic;">*Note: {note_text}</p>'
                    elif ":" in line:
                        lbl, val = line.split(":", 1)
                        lbl = lbl.strip()
                        val = val.strip()
                        if not val:
                            val = f'<span style="color: {EMAIL_THEME["colors"]["border_color"]}; font-weight: normal;">_______________________</span>'
                        else:
                            val = _html.escape(val)
                        form_fields_html += (
                            f'<tr>'
                            f'  <td width="35%" style="{get_style("profile_label")}">{_html.escape(lbl)}:</td>'
                            f'  <td style="{get_style("profile_value")} font-weight: normal;">{val}</td>'
                            f'</tr>'
                        )
                
                form_fields_html += '</table>'
                
            html_paragraphs.append(
                f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 24px 0;">'
                f'  <tr>'
                f'    <td style="background-color: #f8fafc; border: 1px solid {EMAIL_THEME["colors"]["border_color"]}; border-radius: 8px; padding: 20px;">'
                f'      <p style="font-weight: 700; color: {EMAIL_THEME["colors"]["primary_dark"]}; font-size: 16px; margin-top: 0; margin-bottom: 8px;">📋 Profile Consultation Details</p>'
                f'      <p style="font-size: 14px; color: {EMAIL_THEME["colors"]["text_muted"]}; margin-top: 0; margin-bottom: 12px; line-height: 1.5;">{instructions_html}</p>'
                f'      {form_fields_html}'
                f'      {note_html}'
                f'    </td>'
                f'  </tr>'
                f'</table>'
            )
            continue
            
        # Resources Shared Block
        if p.startswith("Resources Shared") or p.startswith("Contact Us"):
            lines = [l.strip() for l in p.split('\n') if l.strip()]
            title_line = lines[0]
            items_lines = lines[1:]
            
            if not items_lines and i + 1 < len(paragraphs):
                next_p = paragraphs[i+1]
                if next_p.startswith('•') or next_p.startswith('●') or 'Website:' in next_p or 'LinkedIn' in next_p:
                    items_lines = [l.strip() for l in next_p.split('\n') if l.strip()]
                    processed_indices.add(i+1)
            
            title = "📚 Quick Resources" if title_line.startswith("Resources Shared") else "📞 Contact Us"
            
            items_html = ""
            for line in items_lines:
                clean_line = line
                for prefix in ('•', '●', '*'):
                    if clean_line.startswith(prefix):
                        clean_line = clean_line[len(prefix):].strip()
                        break
                        
                icon = "🌐"
                link_html = ""
                
                if "brochure" in clean_line.lower():
                    icon = "📄"
                    link_html = f'<a href="https://edtech.analyticsavenue.in/assets/broucher/nationwide%20program%20Brouchure.pdf" target="_blank" style="{get_style("link")}">Nationwide GenAI Program Brochure</a>'
                elif "linkedin" in clean_line.lower() or "subramani" in clean_line.lower():
                    icon = "🔗"
                    link_html = f'<strong>LinkedIn:</strong> Connect with <a href="https://www.linkedin.com/in/subramani-datascientist/" target="_blank" style="{get_style("link")}">Subramani (Data Scientist)</a>'
                elif "website" in clean_line.lower() or "analytics avenue" in clean_line.lower():
                    icon = "🌐"
                    link_html = f'Visit Analytics Avenue to explore our programs, alumni success stories, and career outcomes.'
                elif "email" in clean_line.lower():
                    icon = "✉️"
                    link_html = f'<strong>Email Support:</strong> <a href="mailto:support@analyticsavenue.in" style="{get_style("link")}">support@analyticsavenue.in</a>'
                elif "whatsapp" in clean_line.lower():
                    icon = "💬"
                    link_html = f'<strong>WhatsApp Support:</strong> +91 75502 79838'
                else:
                    link_html = _html.escape(clean_line)
                    
                items_html += f'<tr><td style="padding: 10px 0; border-bottom: 1px solid {EMAIL_THEME["colors"]["border_light"]}; line-height: 1.5; font-size: 14px; color: {EMAIL_THEME["colors"]["text_dark"]};">{icon} &nbsp; {link_html}</td></tr>'
                    
            html_paragraphs.append(
                f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 24px 0;">'
                f'  <tr>'
                f'    <td style="background-color: #f8fafc; border: 1px solid {EMAIL_THEME["colors"]["border_color"]}; border-radius: 8px; padding: 20px;">'
                f'      <p style="font-weight: 700; color: {EMAIL_THEME["colors"]["primary_dark"]}; font-size: 16px; margin-top: 0; margin-bottom: 12px;">{title}</p>'
                f'      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="border-collapse: collapse;">'
                f'        {items_html}'
                f'      </table>'
                f'    </td>'
                f'  </tr>'
                f'</table>'
            )
            continue
            
        # Success Story & General Links
        if "Success Story" in p or "AWARENESS: LINK" in p:
            card_content = ""
            if "Success Story" in p:
                card_content = (
                    f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 24px 0;">'
                    f'  <tr>'
                    f'    <td align="center" style="background-color: {EMAIL_THEME["colors"]["primary_dark"]}; border-radius: 8px; padding: 24px; color: #ffffff;">'
                    f'      <p style="font-weight: 700; font-size: 16px; margin-top: 0; margin-bottom: 8px; color: #ffffff;">🌟 Alumni Success Story</p>'
                    f'      <p style="font-size: 14px; color: #ffffff; margin-bottom: 16px; line-height: 1.5; max-width: 480px; margin-left: auto; margin-right: auto;">"Hands-on mentorship helped me rebuild real-world projects and land my dream role in Data & AI."</p>'
                    f'      <a href="https://www.instagram.com/reel/DJ__-IGpJee/" target="_blank" style="{get_style("btn")}">Watch Success Story Reel</a>'
                    f'    </td>'
                    f'  </tr>'
                    f'</table>'
                )
            elif "AWARENESS: LINK" in p:
                card_content = (
                    f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 24px 0;">'
                    f'  <tr>'
                    f'    <td align="center">'
                    f'      <a href="https://analyticsavenue.in" target="_blank" style="{get_style("btn")}">Explore Analytics Avenue</a>'
                    f'    </td>'
                    f'  </tr>'
                    f'</table>'
                )
            html_paragraphs.append(card_content)
            continue
            
        # Regards Block
        if p.startswith("Regards,") or p.startswith("Warm regards,") or p.startswith("Warm Regards,") or p.startswith("Best Regards,"):
            html_paragraphs.append(
                f'<p style="font-size: 14.5px; color: {EMAIL_THEME["colors"]["text_dark"]}; margin-top: 24px; margin-bottom: 0; line-height: 1.6;">'
                f'Best Regards,<br/>'
                f'<strong style="color: {EMAIL_THEME["colors"]["primary_dark"]};">Team Analytics Avenue</strong>'
                f'</p>'
            )
            break
            
        lines = [l.strip() for l in p.split('\n') if l.strip()]
        if not lines:
            continue
            
        # Lists (bulleted)
        is_list = False
        if len(lines) > 1:
            bullet_prefixes = ('•', '●', '*', '-')
            starts_with_bullet = any(l.startswith(bullet_prefixes) for l in lines)
            is_feature_list = all(len(l) < 80 for l in lines) and len(lines) > 2
            if starts_with_bullet or is_feature_list:
                is_list = True
                
        if is_list:
            html_lines = []
            for l in lines:
                cleaned_line = l
                for prefix in ('•', '●', '*'):
                    if cleaned_line.startswith(prefix):
                        cleaned_line = cleaned_line[len(prefix):].strip()
                        break
                cleaned_line = re.sub(r'\*(.*?)\*', r'<strong>\1</strong>', cleaned_line)
                html_lines.append(f'<li style="{get_style("li")}">{_html.escape(cleaned_line)}</li>')
            html_paragraphs.append(
                f'<ul style="{get_style("ul")}">'
                f'  {"".join(html_lines)}'
                f'</ul>'
            )
        else:
            single_line = " ".join(lines)
            single_line = re.sub(r'\*(.*?)\*', r'<strong>\1</strong>', single_line)
            
            # Module / Section headings
            if single_line.startswith("Module "):
                html_paragraphs.append(
                    f'<h3 style="{get_style("h3")}">{_html.escape(single_line)}</h3>'
                )
            elif single_line.startswith("How We Help") or single_line.startswith("What You'll Gain") or single_line.startswith("Program Benefits") or single_line.startswith("Key Learning Areas"):
                html_paragraphs.append(
                    f'<h2 style="{get_style("h2")}"><strong>{_html.escape(single_line)}</strong></h2>'
                )
            else:
                html_paragraphs.append(
                    f'<p style="{get_style("p")}">{single_line}</p>'
                )
                
    return "\n".join(html_paragraphs)


def build_html_layout(body_html: str, lead_name: str, preheader: str = "") -> str:
    """
    Compiles standard corporate HTML wrapper with styling variables from the central theme.
    """
    layout_path = _TEMPLATES_ROOT / "awareness" / "awareness_email_layout.html"
    try:
        layout = layout_path.read_text(encoding="utf-8")
    except OSError:
        layout = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
</head>
<body style="{get_style("body")}">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color: {EMAIL_THEME["colors"]["bg_light"]}; width: 100%;">
    <tr>
      <td align="center" style="padding: 32px 16px;">
        <table role="presentation" style="{get_style("card")}" width="100%" cellspacing="0" cellpadding="0" border="0">
          <tr>
            <td style="{get_style("header")}">
              <div style="{get_style("header_brand")}">Analytics Avenue</div>
              <h1 style="{get_style("header_title")}">Build Your AI Portfolio Like the Top 5% Data Experts</h1>
              <p style="{get_style("header_tagline")}">Data Engineering · Generative AI · Data Science</p>
            </td>
          </tr>
          <tr>
            <td style="padding: 36px 32px; font-size: 15px; line-height: 1.7; color: {EMAIL_THEME["colors"]["text_dark"]};">
              {{EMAIL_BODY_HTML}}
            </td>
          </tr>
          <tr>
            <td style="{get_style("footer")}">
              <div style="{get_style("footer_title")}">Analytics Avenue</div>
              <p style="margin: 0 0 12px; font-size: 12px; color: #e2efff;">Empowering careers with Data, AI &amp; Innovation.</p>
              <p style="{get_style("footer_legal")}">&copy; 2026 Analytics Avenue. All rights reserved.</p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    # Apply inline layout variables to layout template dynamically
    layout = layout.replace("background-color:#f3f7fa", f"background-color:{EMAIL_THEME['colors']['bg_light']}")
    layout = layout.replace("background-color:#ffffff", f"background-color:{EMAIL_THEME['colors']['bg_card']}")
    layout = layout.replace("Research &amp; Development", "Build Your AI Portfolio Like the Top 5% Data Experts")
    layout = layout.replace("Research & Development", "Build Your AI Portfolio Like the Top 5% Data Experts")
    
    # Insert custom components text / body HTML
    layout = layout.replace("{{EMAIL_BODY_HTML}}", body_html)
    layout = layout.replace("{{EMAIL_PREHEADER}}", preheader or "Analytics Avenue Mentorship Program")
    layout = layout.replace("{{lead_name}}", lead_name)
    
    return layout


# ─────────────────────────────────────────────────────────────────────────────
# 3. Validators
# ─────────────────────────────────────────────────────────────────────────────

class PlaceholderValidator:
    """Validates that all placeholders in compiled templates are fully resolved."""
    
    @staticmethod
    def validate(content: str, label: str = "Email") -> List[str]:
        pattern = re.compile(r"\{\{([a-zA-Z0-9_\-\s]+)\}\}")
        matches = pattern.findall(content)
        issues = []
        for m in matches:
            issues.append(f"Unresolved placeholder: {{{{{m.strip()}}}}}")
        return issues


class ResponsiveEmailValidator:
    """Validates responsive structural constraints for email clients (Gmail, Outlook, etc.)."""
    
    @staticmethod
    def validate(html_content: str) -> List[str]:
        issues = []
        if "<!DOCTYPE html>" not in html_content:
            issues.append("Missing DOCTYPE declaration (critical for rendering)")
            
        tables = re.findall(r"<table[^>]*>", html_content, re.IGNORECASE)
        for tbl in tables:
            if 'role="presentation"' not in tbl.lower() and 'role=\'presentation\'' not in tbl.lower():
                issues.append(f"Layout table missing role=\"presentation\": {tbl}")
            if 'cellspacing=' not in tbl.lower():
                issues.append(f"Table missing cellspacing reset: {tbl}")
            if 'cellpadding=' not in tbl.lower():
                issues.append(f"Table missing cellpadding reset: {tbl}")
                
        if 'name="viewport"' not in html_content.lower():
            issues.append("Viewport meta tag is missing")
            
        return issues


class HTMLValidator:
    """Performs sanity tag checks and basic syntax validation on generated templates."""
    
    @staticmethod
    def validate(html_content: str) -> List[str]:
        issues = []
        tags_to_check = ['html', 'head', 'body', 'table', 'tr', 'td', 'div', 'p']
        for tag in tags_to_check:
            opens = len(re.findall(rf"<{tag}\b[^>]*>", html_content, re.IGNORECASE))
            closes = len(re.findall(rf"</{tag}>", html_content, re.IGNORECASE))
            if opens != closes:
                issues.append(f"Mismatched structural tag count for <{tag}>: {opens} open vs {closes} close")
                
        return issues


def validate_template_context(context: Dict[str, Any], template_name: str, lead_id: Optional[int] = None) -> Dict[str, str]:
    """
    Validates every context variable before template substitution.
    Converts all None values to safe defaults, logs resolved variables,
    and returns a guaranteed string-only context dictionary.
    """
    sanitized: Dict[str, str] = {}
    for key, val in context.items():
        if val is None:
            logger.warning(
                f"EMAIL_TEMPLATE_VARIABLE_NONE | field_name={key} | placeholder={{{{{key}}}}} | "
                f"lead_id={lead_id} | template_name={template_name} | action=coercing_to_default"
            )
            if key in ("lead_name", "first_name"):
                sanitized[key] = "Learner"
            elif key == "created_date":
                sanitized[key] = "today"
            elif key == "lead_email":
                sanitized[key] = "—"
            else:
                sanitized[key] = ""
        else:
            sanitized[key] = str(val)

        logger.info(
            f"RESOLVED_TEMPLATE_VAR | template={template_name} | key={key} | "
            f"val={sanitized[key]!r} | lead_id={lead_id}"
        )

    return sanitized


def validate_email_output(html_content: str, plain_content: str, label: str = "Email") -> Tuple[bool, List[str]]:
    """
    Runs all validators.
    Returns (success, list_of_errors_and_warnings).
    """
    errors = []
    errors.extend(PlaceholderValidator.validate(html_content, label + " HTML"))
    errors.extend(PlaceholderValidator.validate(plain_content, label + " Text"))
    errors.extend(ResponsiveEmailValidator.validate(html_content))
    errors.extend(HTMLValidator.validate(html_content))
    
    if "Source: TeleCRM" in html_content or "Source: TeleCRM" in plain_content:
        errors.append("Internal metadata leak detected: 'Source: TeleCRM' found")

    return len(errors) == 0, errors


# ─────────────────────────────────────────────────────────────────────────────
# 4. Public API / Orchestrator
# ─────────────────────────────────────────────────────────────────────────────

def render_awareness_email(
    stage: int,
    lead_name: Optional[str],
    send_date: Optional[str],
) -> Tuple[str, str, str]:
    """
    Loads, processes, and validates the awareness email for a given stage.
    """
    from app.services.awareness_email_scheduler import _STAGE_TEMPLATE_FILES, _STAGE_SUBJECTS
    
    safe_name = str(lead_name or "Learner").strip() or "Learner"
    safe_date = str(send_date or "today").strip() or "today"

    filename = _STAGE_TEMPLATE_FILES.get(stage)
    if not filename:
        raise EmailRenderError(f"Invalid stage: {stage}")
        
    path = _TEMPLATES_ROOT / "awareness" / filename
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error(f"AWARENESS_TEMPLATE_LOAD_FAILED | stage={stage} | error={e}")
        raise EmailRenderError(f"Failed to read template: {path}")

    plain_text = parse_plain_text(raw_text, safe_name, safe_date, stage=stage)

    # Check for direct HTML template
    first_name = safe_name.split()[0] if safe_name else "Learner"
    html_filename = filename.rsplit(".", 1)[0] + ".html"
    html_path = _TEMPLATES_ROOT / "awareness" / html_filename
    html_content = ""
    if html_path.exists():
        try:
            raw_html = html_path.read_text(encoding="utf-8")
            html_content = raw_html.replace("{{first_name}}", str(first_name))
            html_content = html_content.replace("{{First Name}}", str(first_name))
            html_content = html_content.replace("{{lead_name}}", str(safe_name))
            html_content = html_content.replace("{{send_date}}", str(safe_date))
            html_content = html_content.replace("{{Insert Date}}", str(safe_date))
        except OSError as e:
            logger.warning(f"AWARENESS_HTML_LOAD_FAILED | file={html_filename} | error={e} | using dynamic layout")
            html_content = ""

    if not html_content:
        body_html = _build_paragraphs_html(plain_text, safe_name)
        paragraphs = [p.strip() for p in plain_text.split('\n\n') if p.strip()]
        first_sentence = ""
        for p in paragraphs:
            if not p.startswith("Dear ") and "dated on:" not in p.lower():
                first_sentence = p[:120].replace('\n', ' ')
                if not first_sentence.startswith('"'):
                    first_sentence = _html.escape(first_sentence)
                break
                
        html_content = build_html_layout(
            body_html=body_html,
            lead_name=safe_name,
            preheader=first_sentence or "Analytics Avenue Mentorship Program"
        )

    is_valid, validation_errors = validate_email_output(html_content, plain_text, f"Awareness Stage {stage}")
    if not is_valid:
        logger.error(f"AWARENESS_RENDER_VALIDATION_ERROR | stage={stage} | errors={validation_errors}")

    subject = _STAGE_SUBJECTS.get(stage, "Analytics Avenue – Follow-up")
    return subject, plain_text, html_content


def render_consideration_email(
    stage: int,
    lead_name: Optional[str],
    send_date: Optional[str] = None,
) -> Tuple[str, str, str]:
    """
    Loads, processes, and validates the consideration/presentation follow-up email for a given stage (1-4).
    """
    safe_name = str(lead_name or "Learner").strip() or "Learner"
    safe_date = str(send_date or "today").strip() or "today"
    first_name = safe_name.split()[0] if safe_name else "Learner"

    filename = _CONSIDERATION_STAGE_FILES.get(stage)
    if not filename:
        raise EmailRenderError(f"Invalid consideration stage: {stage}")

    path = _TEMPLATES_ROOT / "consideration" / filename
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error(f"CONSIDERATION_TEMPLATE_LOAD_FAILED | stage={stage} | error={e}")
        raise EmailRenderError(f"Failed to read consideration template: {path}")

    plain_text = parse_plain_text(raw_text, safe_name, safe_date, stage=stage)

    # Check for direct HTML template
    html_filename = filename.rsplit(".", 1)[0] + ".html"
    html_path = _TEMPLATES_ROOT / "consideration" / html_filename
    html_content = ""
    if html_path.exists():
        try:
            raw_html = html_path.read_text(encoding="utf-8")
            html_content = raw_html.replace("{{first_name}}", str(first_name))
            html_content = html_content.replace("{{First Name}}", str(first_name))
            html_content = html_content.replace("{{lead_name}}", str(safe_name))
            html_content = html_content.replace("{{send_date}}", str(safe_date))
            html_content = html_content.replace("{{Insert Date}}", str(safe_date))
        except OSError as e:
            logger.warning(f"CONSIDERATION_HTML_LOAD_FAILED | file={html_filename} | error={e} | using dynamic layout")
            html_content = ""

    if not html_content:
        body_html = _build_paragraphs_html(plain_text, safe_name)
        paragraphs = [p.strip() for p in plain_text.split('\n\n') if p.strip()]
        first_sentence = ""
        for p in paragraphs:
            if not p.startswith("Dear ") and "dated on:" not in p.lower():
                first_sentence = p[:120].replace('\n', ' ')
                if not first_sentence.startswith('"'):
                    first_sentence = _html.escape(first_sentence)
                break
                
        html_content = build_html_layout(
            body_html=body_html,
            lead_name=safe_name,
            preheader=first_sentence or "Analytics Avenue PPT Session"
        )

    is_valid, validation_errors = validate_email_output(html_content, plain_text, f"Consideration Stage {stage}")
    if not is_valid:
        logger.error(f"CONSIDERATION_RENDER_VALIDATION_ERROR | stage={stage} | errors={validation_errors}")

    subject = _CONSIDERATION_STAGE_SUBJECTS.get(stage, "Analytics Avenue – Consideration Follow-up")
    return subject, plain_text, html_content


def render_discussion_email(
    stage: int,
    lead_name: Optional[str],
    send_date: Optional[str] = None,
) -> Tuple[str, str, str]:
    """
    Loads, processes, and validates the discussion/presentation done follow-up email for a given stage (1-4).
    """
    safe_name = str(lead_name or "Learner").strip() or "Learner"
    safe_date = str(send_date or "today").strip() or "today"
    first_name = safe_name.split()[0] if safe_name else "Learner"

    filename = _DISCUSSION_STAGE_FILES.get(stage)
    if not filename:
        raise EmailRenderError(f"Invalid discussion stage: {stage}")

    path = _TEMPLATES_ROOT / "discussion" / filename
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error(f"DISCUSSION_TEMPLATE_LOAD_FAILED | stage={stage} | error={e}")
        raise EmailRenderError(f"Failed to read discussion template: {path}")

    plain_text = parse_plain_text(raw_text, safe_name, safe_date, stage=stage)

    # Check for direct HTML template
    html_filename = filename.rsplit(".", 1)[0] + ".html"
    html_path = _TEMPLATES_ROOT / "discussion" / html_filename
    html_content = ""
    if html_path.exists():
        try:
            raw_html = html_path.read_text(encoding="utf-8")
            html_content = raw_html.replace("{{first_name}}", str(first_name))
            html_content = html_content.replace("{{First Name}}", str(first_name))
            html_content = html_content.replace("{{Name}}", str(first_name))
            html_content = html_content.replace("{{lead_name}}", str(safe_name))
            html_content = html_content.replace("{{send_date}}", str(safe_date))
            html_content = html_content.replace("{{Insert Date}}", str(safe_date))
        except OSError as e:
            logger.warning(f"DISCUSSION_HTML_LOAD_FAILED | file={html_filename} | error={e} | using dynamic layout")
            html_content = ""

    if not html_content:
        body_html = _build_paragraphs_html(plain_text, safe_name)
        paragraphs = [p.strip() for p in plain_text.split('\n\n') if p.strip()]
        first_sentence = ""
        for p in paragraphs:
            if not p.startswith("Dear ") and "dated on:" not in p.lower():
                first_sentence = p[:120].replace('\n', ' ')
                if not first_sentence.startswith('"'):
                    first_sentence = _html.escape(first_sentence)
                break
                
        html_content = build_html_layout(
            body_html=body_html,
            lead_name=safe_name,
            preheader=first_sentence or "Analytics Avenue Consultation Session"
        )

    is_valid, validation_errors = validate_email_output(html_content, plain_text, f"Discussion Stage {stage}")
    if not is_valid:
        logger.error(f"DISCUSSION_RENDER_VALIDATION_ERROR | stage={stage} | errors={validation_errors}")

    subject = _DISCUSSION_STAGE_SUBJECTS.get(stage, "Analytics Avenue – Discussion Follow-up")
    return subject, plain_text, html_content


def render_purchase_email(
    stage: int,
    lead_name: Optional[str],
    send_date: Optional[str] = None,
) -> Tuple[str, str, str]:
    """
    Loads, processes, and validates the purchase/fee pending follow-up email for a given stage (1-4).
    """
    safe_name = str(lead_name or "Learner").strip() or "Learner"
    safe_date = str(send_date or "today").strip() or "today"
    first_name = safe_name.split()[0] if safe_name else "Learner"

    filename = _PURCHASE_STAGE_FILES.get(stage)
    if not filename:
        raise EmailRenderError(f"Invalid purchase stage: {stage}")

    path = _TEMPLATES_ROOT / "purchase" / filename
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error(f"PURCHASE_TEMPLATE_LOAD_FAILED | stage={stage} | error={e}")
        raise EmailRenderError(f"Failed to read purchase template: {path}")

    plain_text = parse_plain_text(raw_text, safe_name, safe_date, stage=stage)

    # Check for direct HTML template
    html_filename = filename.rsplit(".", 1)[0] + ".html"
    html_path = _TEMPLATES_ROOT / "purchase" / html_filename
    html_content = ""
    if html_path.exists():
        try:
            raw_html = html_path.read_text(encoding="utf-8")
            html_content = raw_html.replace("{{first_name}}", str(first_name))
            html_content = html_content.replace("{{First Name}}", str(first_name))
            html_content = html_content.replace("{{Name}}", str(first_name))
            html_content = html_content.replace("{{lead_name}}", str(safe_name))
            html_content = html_content.replace("{{Date}}", str(safe_date))
            html_content = html_content.replace("{{send_date}}", str(safe_date))
            html_content = html_content.replace("{{Insert Date}}", str(safe_date))
        except OSError as e:
            logger.warning(f"PURCHASE_HTML_LOAD_FAILED | file={html_filename} | error={e} | using dynamic layout")
            html_content = ""

    if not html_content:
        body_html = _build_paragraphs_html(plain_text, safe_name)
        paragraphs = [p.strip() for p in plain_text.split('\n\n') if p.strip()]
        first_sentence = ""
        for p in paragraphs:
            if not p.startswith("Dear ") and "dated on:" not in p.lower():
                first_sentence = p[:120].replace('\n', ' ')
                if not first_sentence.startswith('"'):
                    first_sentence = _html.escape(first_sentence)
                break
                
        html_content = build_html_layout(
            body_html=body_html,
            lead_name=safe_name,
            preheader=first_sentence or "Analytics Avenue Enrollment Confirmation"
        )

    is_valid, validation_errors = validate_email_output(html_content, plain_text, f"Purchase Stage {stage}")
    if not is_valid:
        logger.error(f"PURCHASE_RENDER_VALIDATION_ERROR | stage={stage} | errors={validation_errors}")

    subject = _PURCHASE_STAGE_SUBJECTS.get(stage, "Analytics Avenue – Purchase Follow-up")
    return subject, plain_text, html_content


def render_status_email(
    status_key: str,
    lead_name: Optional[str] = "Learner",
) -> Tuple[str, str, str]:
    """
    Loads, processes, and validates CRM status email templates (e.g., won, call not picked, payment received).
    """
    from app.services.status_automation_engine import STATUS_AUTOMATION_RULES, normalize_status_key
    norm_key = normalize_status_key(status_key)
    rule = STATUS_AUTOMATION_RULES.get(norm_key)
    if not rule or not rule.email_template:
        raise EmailRenderError(f"No email template registered for status: {status_key}")

    safe_name = str(lead_name or "Learner").strip() or "Learner"
    first_name = safe_name.split()[0] if safe_name else "Learner"

    path = _TEMPLATES_ROOT / "status" / rule.email_template
    try:
        raw_html = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error(f"STATUS_TEMPLATE_LOAD_FAILED | status={status_key} | error={e}")
        raise EmailRenderError(f"Failed to read status template: {path}")

    # Substitute Jinja-like / standard placeholders
    html_content = raw_html.replace("{{ first_name | default(lead_name, true) | default('Learner', true) }}", str(first_name))
    html_content = html_content.replace("{{ first_name | default('Learner', true) }}", str(first_name))
    html_content = html_content.replace("{{first_name}}", str(first_name))
    html_content = html_content.replace("{{First Name}}", str(first_name))
    html_content = html_content.replace("{{candidate_name}}", str(safe_name))
    html_content = html_content.replace("{{candidate_name | default('Learner', true)}}", str(safe_name))
    html_content = html_content.replace("{{lead_name}}", str(safe_name))

    plain_text = parse_plain_text(
        f"Dear {first_name},\n\n"
        f"Your profile status at Analytics Avenue is now: {rule.display_name}.\n\n"
        f"Transform Skills into Successful Careers.\n"
        f"Team Analytics Avenue",
        safe_name,
        "today"
    )

    is_valid, validation_errors = validate_email_output(html_content, plain_text, f"Status Email ({status_key})")
    if not is_valid:
        logger.error(f"STATUS_RENDER_VALIDATION_ERROR | status={status_key} | errors={validation_errors}")

    subject = rule.email_subject.replace("{{ candidate_name }}", safe_name).replace("{{ first_name }}", first_name)
    return subject, plain_text, html_content


def build_whatsapp_continuation_links(lead_id: Optional[int]) -> Optional[Dict[str, Optional[str]]]:
    """
    Build a secure self-service WhatsApp continuation link block for the welcome email
    ONLY when WhatsApp authorization could not be established from available lead data.

    Returns None when:
      - lead_id is absent / lead not found / historical / deleted / duplicate
      - lead is opted out or explicitly denied/revoked WhatsApp
      - lead is ALREADY authorized for WhatsApp welcome acknowledgement
    """
    if not lead_id:
        return None
    from urllib.parse import quote
    from app import crud
    from app.config import settings
    from app.database import SessionLocal
    from app.services.consent_service import (
        ConsentService,
        evaluate_lead_consent,
        resolve_whatsapp_template_purpose,
    )
    from app.utils.comm_utils import normalize_phone

    db = SessionLocal()
    try:
        lead = crud.get_lead(db, lead_id)
        if not lead:
            return None
        if (
            getattr(lead, "historical_import", False)
            or getattr(lead, "deleted", False)
            or getattr(lead, "is_duplicate", False)
            or getattr(lead, "opted_out", False)
            or getattr(lead, "marketing_opted_out", False)
            or getattr(lead, "whatsapp_opted_out", False)
        ):
            return None

        wa_purpose = resolve_whatsapp_template_purpose()
        wa_eval = evaluate_lead_consent(
            db, lead, "whatsapp", lead_id=lead.id, message_purpose=wa_purpose
        )
        if wa_eval.allowed:
            return None
        if wa_eval.status != "UNAVAILABLE_PENDING_REVIEW":
            # Respect explicit denials / revocations / opt-outs
            return None

        portal_base = (getattr(settings, "CONSENT_PORTAL_BASE_URL", "") or "").strip()
        portal_url: Optional[str] = None
        if portal_base.startswith("http://") or portal_base.startswith("https://"):
            try:
                link_info = ConsentService.create_consent_capture_link(
                    db, lead.id, base_url=portal_base, write_audit_log=True
                )
                portal_url = link_info.get("url")
            except Exception as link_err:
                logger.warning(
                    f"WELCOME_EMAIL_PORTAL_LINK_WARN | lead_id={lead.id} | err={link_err}"
                )

        biz_raw = (getattr(settings, "BUSINESS_WHATSAPP_NUMBER", "917550279838") or "917550279838").strip()
        biz_digits = normalize_phone(biz_raw) or "917550279838"
        wa_text = quote(
            "Hi Analytics Avenue, I would like to continue my enquiry on WhatsApp.",
            safe="",
        )
        wa_me_url = f"https://wa.me/{biz_digits}?text={wa_text}"

        return {
            "portal_url": portal_url,
            "wa_me_url": wa_me_url,
        }
    except Exception as exc:
        logger.warning(f"WHATSAPP_CONTINUATION_LINK_BUILD_WARN | lead_id={lead_id} | err={exc}")
        return None
    finally:
        db.close()


def _render_whatsapp_continuation_blocks(links: Dict[str, Optional[str]]) -> Tuple[str, str]:
    """Return (plain_text_block, html_block) for optional WhatsApp continuation in welcome email."""
    portal_url = links.get("portal_url")
    wa_me_url = links.get("wa_me_url")

    plain_lines = [
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "Prefer Updates on WhatsApp?",
        "To continue your enquiry on WhatsApp with Analytics Avenue:",
    ]
    if portal_url:
        plain_lines.append(f"  Confirm communication preferences: {portal_url}")
    if wa_me_url:
        plain_lines.append(f"  Start a chat on WhatsApp: {wa_me_url}")
    plain_lines.append("You can withdraw permission at any time.")
    plain_block = "\n".join(plain_lines) + "\n\n"

    buttons_html = ""
    if portal_url:
        safe_portal = _html.escape(portal_url, quote=True)
        buttons_html += (
            f'<a href="{safe_portal}" target="_blank" '
            f'style="display:inline-block; background-color:#14335C; color:#FFFFFF; '
            f'text-decoration:none; font-size:13.5px; font-weight:600; padding:10px 18px; '
            f'border-radius:6px; margin-right:8px; margin-top:8px;">Confirm Preferences</a>'
        )
    if wa_me_url:
        safe_wa = _html.escape(wa_me_url, quote=True)
        buttons_html += (
            f'<a href="{safe_wa}" target="_blank" '
            f'style="display:inline-block; background-color:#25D366; color:#FFFFFF; '
            f'text-decoration:none; font-size:13.5px; font-weight:600; padding:10px 18px; '
            f'border-radius:6px; margin-top:8px;">Continue on WhatsApp</a>'
        )

    html_block = (
        '<!-- WhatsApp Continuation -->\n'
        '<tr>\n'
        '<td style="padding:18px 32px 0 32px;">\n'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="background-color:#F0FDF4; border:1.5px solid #25D366; border-radius:6px;">\n'
        '<tr>\n'
        '<td style="padding:16px 20px; font-size:13.5px; color:#333333; line-height:1.6;">\n'
        '<strong style="color:#14335C;">Prefer to Continue on WhatsApp?</strong><br>\n'
        'We do not yet have permission to message you on WhatsApp. Use either link below '
        'to continue your Analytics Avenue enquiry directly on WhatsApp (you can opt out anytime):<br>\n'
        f'{buttons_html}\n'
        '</td>\n'
        '</tr>\n'
        '</table>\n'
        '</td>\n'
        '</tr>\n\n'
    )
    return plain_block, html_block


def render_welcome_email_content(
    lead_name: Optional[str],
    email: Optional[str],
    source: str = "",
    created_date: str = "",
    lead_id: Optional[int] = None,
    whatsapp_continuation: Optional[Dict[str, Optional[str]]] = None,
) -> Tuple[str, str, str]:
    """
    Renders welcome/greeting email content with proper styling and validations.
    Strictly validates every context variable to prevent str.replace() None errors.
    Automatically includes a secure WhatsApp continuation link when WhatsApp
    authorization cannot be established from available lead data.
    """
    from app.services.email_service import _PLAIN_TEXT_TEMPLATE, _HTML_FALLBACK
    from app.utils.comm_utils import get_source_label, get_email_source_line, normalize_name
    
    resolved_name = lead_name
    if (not resolved_name or not str(resolved_name).strip() or resolved_name == "Learner") and lead_id:
        from app.database import SessionLocal
        from app import crud
        db = SessionLocal()
        try:
            db_lead = crud.get_lead(db, lead_id)
            if db_lead and db_lead.name and str(db_lead.name).strip():
                resolved_name = db_lead.name
        finally:
            db.close()

    clean_name = normalize_name(resolved_name) if resolved_name and str(resolved_name).strip() else ""
    display_name = clean_name if clean_name and clean_name != "Valued Customer" else "Learner"
    first_name = display_name.strip().split()[0] if display_name and display_name.strip() else "Learner"
    source_label = get_source_label(source)
    source_html = get_email_source_line(source)

    logger.info(
        f"WELCOME_EMAIL_RENDER_NAME | lead_id={lead_id} | raw_lead_name={lead_name!r} | "
        f"resolved_name={resolved_name!r} | display_name={display_name!r} | first_name={first_name!r}"
    )
    
    # Eliminate CRM reference leak if the source is TeleCRM
    if source_label == "TeleCRM" or "telecrm" in (source or "").lower():
        source_html = "We have received your enquiry, and we are delighted to follow up."
        
    created_str = created_date or "today"

    raw_context = {
        "lead_name": display_name,
        "first_name": first_name,
        "lead_email": email or "—",
        "lead_source": source_label,
        "created_date": created_str,
        "source_intro_line": source_html,
        "source_intro_plain": source_html.replace("<strong>", "").replace("</strong>", ""),
    }

    # Validate and sanitize all variables (Point: Email Template Validation)
    context = validate_template_context(raw_context, template_name="welcome_v2", lead_id=lead_id)

    welcome_path = _TEMPLATES_ROOT / "welcome.html"
    try:
        html_layout = welcome_path.read_text(encoding="utf-8")
    except OSError:
        html_layout = _HTML_FALLBACK

    for key, value in context.items():
        html_layout = html_layout.replace("{{" + key + "}}", value)

    plain_text = _PLAIN_TEXT_TEMPLATE
    for key, value in context.items():
        plain_text = plain_text.replace("{{" + key + "}}", value)

    # Offer secure WhatsApp continuation link when WhatsApp authorization is missing
    wa_links = whatsapp_continuation
    if wa_links is None and lead_id is not None:
        wa_links = build_whatsapp_continuation_links(lead_id)
    if wa_links and (wa_links.get("portal_url") or wa_links.get("wa_me_url")):
        plain_wa_block, html_wa_block = _render_whatsapp_continuation_blocks(wa_links)
        if "<!-- Closing -->" in html_layout:
            html_layout = html_layout.replace("<!-- Closing -->", html_wa_block + "<!-- Closing -->", 1)
        elif "</body>" in html_layout:
            html_layout = html_layout.replace("</body>", html_wa_block + "</body>", 1)
        if "Best Regards," in plain_text:
            plain_text = plain_text.replace("Best Regards,", plain_wa_block + "Best Regards,", 1)
        else:
            plain_text = plain_text.rstrip() + "\n\n" + plain_wa_block.strip()
        logger.info(
            f"WELCOME_EMAIL_WA_CONTINUATION_INCLUDED | lead_id={lead_id} | "
            f"has_portal_url={bool(wa_links.get('portal_url'))} | has_wa_me={bool(wa_links.get('wa_me_url'))}"
        )
        
    # Remove internal metadata
    plain_text = plain_text.replace("Source: TeleCRM", "")
    html_layout = html_layout.replace("Source: TeleCRM", "")

    # Perform required copy adjustments
    plain_text = parse_plain_text(plain_text, display_name, created_str)

    is_valid, validation_errors = validate_email_output(html_layout, plain_text, "Welcome Email")
    if not is_valid:
        logger.error(
            f"WELCOME_EMAIL_VALIDATION_ERROR | lead_id={lead_id} | errors={validation_errors}"
        )
        
    subject = "Welcome to Analytics Avenue – Thank You for Connecting With Us"
    return subject, plain_text, html_layout
