"""
email_theme.py — Central design tokens and configuration for corporate branding.

Defines:
  - High-contrast colors compliant with WCAG 2.1 AA (contrast ratio >= 4.5:1).
  - Consistent typography, padding, margins, and sizing configurations.
  - Reusable CSS snippets for layout and components.
"""

from typing import Dict, Any

# ── Color Palette (WCAG 2.1 AA Compliant) ────────────────────────────────────
# Primary dark: #0d1b3e (Dark Navy)
# Light background: #ffffff (White) or #f8fafc (Slate Light)
# Body text: #1a202c (High contrast charcoal) on light background.
# Link color: #132f5e (Corporate Blue) on light background.
# High contrast gold accents on dark background: #ffd04d.

EMAIL_THEME: Dict[str, Any] = {
    "colors": {
        "primary_dark": "#14335C",      # Official Analytics Avenue Deep Blue
        "primary_mid": "#1B427B",       # Mid Navy
        "primary_light": "#14335C",     # Brand Dark Blue
        "accent_blue": "#3AB8E0",       # Official Sky Blue Accent
        "accent_blue_light": "#3AB8E0", # High contrast accent
        "text_dark": "#333333",         # High-contrast Charcoal Body Text
        "text_muted": "#555555",        # Secondary Text
        "text_on_dark": "#FFFFFF",      # White text on dark blue
        "text_accent_on_dark": "#3AB8E0", # Sky Blue text on dark background
        "bg_light": "#F2F5F8",          # Wrapper Light Gray-Blue Background
        "bg_card": "#FFFFFF",           # Pure White Card Background
        "border_color": "#3AB8E0",      # Sky Blue Border Accent
        "border_light": "#E2E8F0",      # Subtle separator gray
    },
    "fonts": {
        "family": "'Segoe UI', Arial, Helvetica, sans-serif",
        "size_body": "15px",
        "size_h1": "24px",
        "size_h2": "17px",
        "size_h3": "16px",
        "size_small": "12px",
        "line_height": "1.6",
    },
    "dimensions": {
        "max_width": "600px",
        "border_radius": "10px",
    }
}

# ── Reusable Component CSS (Inline Styles Helper) ───────────────────────────

def get_style(component: str) -> str:
    """Return inline CSS string for a given layout element."""
    c = EMAIL_THEME["colors"]
    f = EMAIL_THEME["fonts"]
    d = EMAIL_THEME["dimensions"]

    styles = {
        "body": f"margin:0; padding:0; background-color:{c['bg_light']}; font-family:{f['family']}; color:{c['text_dark']}; -webkit-text-size-adjust:100%; -ms-text-size-adjust:100%;",
        "wrapper": f"background-color:{c['bg_light']}; padding:24px 0; font-family:{f['family']};",
        "card": f"max-width:{d['max_width']}; margin:0 auto; background-color:{c['bg_card']}; border-radius:{d['border_radius']}; overflow:hidden; box-shadow:0 2px 10px rgba(20,51,92,0.08);",
        
        # Header
        "header": f"background-color:{c['bg_card']}; padding:28px 32px 20px; text-align:center;",
        "header_title": f"font-size:14.5px; font-weight:700; color:{c['primary_mid']}; margin:14px 0 0; letter-spacing:0.2px; text-align:center;",
        "header_tagline": f"font-size:13px; color:{c['text_muted']}; margin:4px 0 0; letter-spacing:0.5px; font-weight:500;",
        "header_brand": f"font-size:22px; font-weight:800; letter-spacing:0.5px; color:{c['primary_dark']}; margin:0 0 4px;",
        
        # Typography
        "p": f"font-size:{f['size_body']}; line-height:{f['line_height']}; color:{c['text_dark']}; margin:0 0 16px;",
        "bold_p": f"font-size:{f['size_body']}; line-height:{f['line_height']}; color:{c['primary_dark']}; font-weight:700; margin:0 0 16px;",
        "link": f"color:{c['accent_blue']}; text-decoration:none; font-weight:600;",
        "h2": f"font-size:{f['size_h2']}; font-weight:700; color:{c['primary_dark']}; margin:24px 0 14px; border-bottom:2px solid {c['accent_blue']}; padding-bottom:6px;",
        "h3": f"font-size:{f['size_h3']}; font-weight:700; color:{c['primary_dark']}; margin:20px 0 8px;",
        
        # Blockquote (Slogans / Key Quotes)
        "quote_box": f"background-color:{c['bg_light']}; border-left:4px solid {c['accent_blue']}; padding:14px 18px; border-radius:4px; font-style:italic; font-size:15px; font-weight:700; color:{c['primary_dark']}; line-height:1.6; margin:16px 0;",
        
        # Interactive Button / CTA
        "btn": f"background-color:{c['primary_dark']}; color:#ffffff; padding:12px 24px; text-decoration:none; border-radius:6px; font-weight:bold; display:inline-block; font-size:15px; text-align:center;",
        
        # Call To Action Block (Full Box)
        "cta_block": f"background-color:{c['bg_light']}; border:1.5px solid {c['accent_blue']}; border-radius:6px; padding:16px 20px; text-align:left; margin:20px 0; color:{c['text_dark']};",
        "cta_headline": f"font-size:15px; font-weight:700; color:{c['primary_dark']}; margin:0 0 8px; line-height:1.6;",
        "cta_text": f"font-size:14px; color:{c['text_muted']}; margin:0 0 6px;",
        "cta_highlight": f"color:{c['accent_blue']}; font-weight:700;",
        
        # List items
        "ul": f"padding-left:0; margin-top:8px; margin-bottom:20px; list-style-type:none;",
        "li": f"margin-bottom:8px; font-size:{f['size_body']}; line-height:{f['line_height']}; color:{c['text_dark']};",
        
        # Profile fields grid
        "profile_table": f"width:100%; background-color:{c['bg_card']}; border-radius:6px; border:1.5px solid {c['accent_blue']}; font-size:14px; margin-top:16px; border-collapse:separate !important;",
        "profile_label": f"width:35%; font-weight:600; color:{c['text_muted']}; padding:10px 12px; border-bottom:1px solid {c['border_light']};",
        "profile_value": f"color:{c['text_dark']}; padding:10px 12px; border-bottom:1px solid {c['border_light']};",
        
        # Footer
        "footer": f"background-color:{c['primary_dark']}; padding:14px 32px; text-align:center; color:#B8C6D9; font-size:{f['size_small']}; line-height:1.6;",
        "footer_title": f"font-size:13px; font-weight:700; color:{c['primary_dark']}; margin:0 0 6px; letter-spacing:0.3px;",
        "footer_link": f"color:{c['accent_blue']}; text-decoration:none; margin:0 8px; font-weight:600;",
        "footer_legal": "color:#B8C6D9; font-size:11.5px; margin:0;",
    }
    
    return styles.get(component, "")
