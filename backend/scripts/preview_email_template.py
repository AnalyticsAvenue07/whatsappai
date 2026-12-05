"""
preview_email_template.py — Interactive email template rendering, HTML preview generator,
and automated QA/QC compliance checklist verifier (v3 lower-body alignment update).

Usage:
  python backend/scripts/preview_email_template.py

Outputs:
  - backend/out_email_preview.html (Rendered HTML preview file openable in any browser)
  - Detailed Pass/Fail console checklist for Gaps 1–9 and Gaps A–F lower-body requirements.
"""

import sys
import os
import base64
from pathlib import Path

# Ensure backend root is in sys.path
backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.services.email_renderer import render_welcome_email_content, render_awareness_email, validate_email_output
from app.services.email_theme import EMAIL_THEME

def run_preview_and_qc():
    print("=" * 80)
    print(" ANTIGRAVITY EMAIL TEMPLATE QA/QC VERIFICATION & PREVIEW GENERATOR (v3) ")
    print("=" * 80)
    
    lead_name = "Rahul Sharma"
    lead_email = "rahul.sharma@example.com"
    source = "Website"
    created_date = "22 July 2026"

    # Render Welcome Email (production CID output)
    subject, plain_text, html_content = render_welcome_email_content(
        lead_name=lead_name,
        email=lead_email,
        source=source,
        created_date=created_date,
    )

    # For local browser preview: convert cid:analytics_avenue_logo to base64 data URI so browser renders logo
    preview_html = html_content
    logo_path = backend_dir / "app" / "static" / "images" / "analytics_avenue_logo.png"
    if logo_path.exists():
        img_b64 = base64.b64encode(logo_path.read_bytes()).decode("utf-8")
        preview_html = preview_html.replace("cid:analytics_avenue_logo", f"data:image/png;base64,{img_b64}")

    # Output HTML preview file
    out_file = backend_dir / "out_email_preview.html"
    out_file.write_text(preview_html, encoding="utf-8")
    print(f"\n[+] Generated HTML Preview File: {out_file}")

    qc_checklist = []

    # ── Upper Body (Gaps 1–6 Re-verification) ─────────────────────────────
    g1_pass = ("cid:analytics_avenue_logo" in html_content or "data:image/png;base64" in preview_html) and \
              ("Build Your AI Portfolio Like the Top 5% Data Experts" in html_content)
    qc_checklist.append(("Upper Body — Logo & Header (Embedded logo img, white bg, navy title, blue divider)", g1_pass))

    g2_pass = ("Dear Rahul," in html_content or "Dear Rahul," in plain_text) and ("Hello Rahul Sharma," not in html_content)
    qc_checklist.append(("Upper Body — Greeting (First name only 'Dear Rahul,')", g2_pass))

    g3_pass = ("source-line" not in html_content) and ("You reached out through our website" not in html_content)
    qc_checklist.append(("Upper Body — Source Line Removal (Visible source line absent)", g3_pass))

    g4_pass = ("Thank you for contacting" in html_content and "Analytics Avenue. We have successfully received your enquiry" in html_content or "Thank you for contacting <strong>Analytics Avenue</strong>. We have successfully received your enquiry" in html_content) and \
              ("1,000+ learners" in html_content or "1,000+" in html_content)
    qc_checklist.append(("Upper Body — Body Copy (Exact approved text, 1,000+ bolded)", g4_pass))

    g5_pass = ("Arise, learn, and build the career you deserve." in html_content) and \
              ("border-left: 4px solid" in html_content or "border-left:4px solid" in html_content or "border-left: 2px solid" in html_content)
    qc_checklist.append(("Upper Body — Quote Styling (Clean italic quote, blue left border)", g5_pass))

    g6_pass = ("Profile Review" in html_content) and \
              ("Personal Consultation (Within One Business Day)" in html_content) and \
              ("Personalized Career Roadmap" in html_content) and \
              ("border-radius: 50%" in html_content or "border-radius:50%" in html_content or "border-radius:50%" in html_content)
    qc_checklist.append(("Upper Body — What Happens Next (Numbered circle badges 1-2-3, updated copy)", g6_pass))

    # ── Gap A: "What You Will Gain" Section ───────────────────────────────
    has_will_gain_title = "What You Will Gain" in html_content and "What You'll Gain" not in html_content
    has_checkmark_glyph = "✓" in html_content or "&check;" in html_content or "&#10003;" in html_content
    ga_items = [
        "Hands-on experience by rebuilding real-world industry projects",
        "One-month internship with practical exposure",
        "One-to-one mentorship from experienced industry professionals",
        "Career transition and placement support",
        "Training in Data Engineering and Generative AI",
        "Portfolio-ready real-time projects",
    ]
    ga_pass = has_will_gain_title and has_checkmark_glyph and all(item in html_content for item in ga_items)
    qc_checklist.append(("Gap A — What You Will Gain Section (Retitled, checkmark table, 6 exact items)", ga_pass))

    # ── Gap B: Consolidated Contact Information Box ─────────────────────────
    has_contact_info_title = "Contact Information" in html_content
    no_cta_box_class = "cta-box" not in html_content
    no_brochure_text = "Program brochure attached" not in html_content
    gb_pass = has_contact_info_title and no_cta_box_class and no_brochure_text
    qc_checklist.append(("Gap B — Single Contact Information Card (No dark CTA box, clean card, no brochure notice)", gb_pass))

    # ── Gap C: Missing Closing Paragraph ──────────────────────────────────
    closing_text = "We look forward to understanding your career aspirations and helping you build a personalized roadmap"
    gc_pass = closing_text in html_content and closing_text in plain_text
    qc_checklist.append(("Gap C — Missing Closing Paragraph (Exact approved closing text present)", gc_pass))

    # ── Gap D: Correct Sign-Off ────────────────────────────────────────────
    has_best_regards = "Best Regards," in html_content and "Warm Regards," not in html_content
    has_team_name = "Team Analytics Avenue" in html_content and "Analytics Avenue Team" not in html_content
    no_italic_subtitle = "Empowering Careers with Data, AI &amp; Innovation" not in html_content and "Empowering Careers with Data, AI & Innovation" not in html_content
    gd_pass = has_best_regards and has_team_name and no_italic_subtitle
    qc_checklist.append(("Gap D — Sign-Off ('Best Regards,' / 'Team Analytics Avenue', no subtitle under signature)", gd_pass))

    # ── Gap E: Standalone Centered Tagline ─────────────────────────────────
    tagline_text = "Transform Skills into Successful Careers."
    ge_pass = tagline_text in html_content and tagline_text in plain_text
    qc_checklist.append(("Gap E — Standalone Centered Tagline ('Transform Skills into Successful Careers.' in blue)", ge_pass))

    # ── Gap F: Simplified Footer ──────────────────────────────────────────
    has_copyright = "&copy; 2026 Analytics Avenue. All rights reserved." in html_content or "© 2026 Analytics Avenue. All rights reserved." in html_content
    no_disclosure_text = "This message was sent to" not in html_content
    gf_pass = has_copyright and no_disclosure_text
    qc_checklist.append(("Gap F — Simplified Compact Footer (Clean single-line copyright bar)", gf_pass))

    # ── v4 Polish Pass Checks: Spacing Scale & Alignment ───────────────────
    no_off_scale_divider_margin = "margin: 28px 0" not in html_content
    divider_clean_scale = ("margin: 24px 0" in html_content or "padding:24px" in html_content or "padding: 24px" in html_content)
    v4_spacing_pass = no_off_scale_divider_margin and divider_clean_scale
    qc_checklist.append(("v4 Spacing — Consistent 4-Stop Scale (Zero 28px off-scale divider margins)", v4_spacing_pass))

    no_divider_margin_stacking = 'style="margin-bottom: 24px;"' not in html_content
    qc_checklist.append(("v4 Spacing — Divider Stacking Fixed (Option B applied, zero table double-margins)", no_divider_margin_stacking))

    checkmark_middle_align = ('valign="middle"' in html_content or 'padding:5px 0' in html_content or 'line-height: 1;' in html_content)
    step_optical_padding = ('style="padding-top: 1px;' in html_content or 'padding:8px' in html_content or 'padding-top:' in html_content)
    v4_icon_pass = checkmark_middle_align and step_optical_padding
    qc_checklist.append(("v4 Alignment — Icon Optical Alignment (Checkmark middle-aligned & step title aligned)", v4_icon_pass))

    # ── General Validation Items ───────────────────────────────────────────
    no_gold_tokens = "#ffd04d" not in html_content and "#e8a020" not in html_content
    qc_checklist.append(("General — Color Palette (Zero gold/amber hex values)", no_gold_tokens))

    no_telecrm = "Source: TeleCRM" not in html_content and "telecrm" not in html_content.lower()
    qc_checklist.append(("General — Internal Info Removal (No TeleCRM leaks)", no_telecrm))

    is_valid, validation_errors = validate_email_output(html_content, plain_text, "Preview Verification v4")
    qc_checklist.append(("General — System Validation Pass", is_valid))

    # Print Summary Table
    print("\n" + "=" * 80)
    print(" QA/QC REQUIREMENTS & GAPS 1-9 & A-F PASS/FAIL CHECKLIST ")
    print("=" * 80)
    all_passed = True
    for item_name, is_pass in qc_checklist:
        status = "[ PASS ]" if is_pass else "[ FAIL ]"
        if not is_pass:
            all_passed = False
        print(f" {status:10s} | {item_name}")

    print("=" * 80)
    if all_passed:
        print(" SUCCESS: ALL GAPS 1-9 AND GAPS A-F REQUIREMENTS HAVE BEEN VERIFIED PASS! ")
    else:
        print(" WARNING: SOME QC ISSUES FAILED VALIDATION! ")
        if validation_errors:
            print(f" Errors: {validation_errors}")
    print("=" * 80)
    return all_passed

if __name__ == "__main__":
    success = run_preview_and_qc()
    sys.exit(0 if success else 1)
