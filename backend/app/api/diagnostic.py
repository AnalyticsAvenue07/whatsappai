"""
Phase 8 — Webhook Diagnostic Dashboard

GET /diagnostic  → rich HTML page showing:
  • Last webhook received timestamp
  • Last lead processed
  • Webhook pipeline health
  • Public tunnel URL detection
  • Live reachability probe results
"""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app import models
from app.api.webhooks import _webhook_health
from app.config import settings
from app.database import get_db

import os
import hashlib

logger = logging.getLogger(__name__)

router = APIRouter(tags=["diagnostic"])

async def _probe_bridge_send(bridge_url: str, timeout: float = 5.0) -> Dict[str, Any]:
    """POST a probe to /send with empty body to verify route is registered and reachable."""
    t0 = asyncio.get_event_loop().time()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(f"{bridge_url}/send", json={}, headers={"X-Correlation-ID": "diag-probe"})
        latency = round((asyncio.get_event_loop().time() - t0) * 1000)
        # It is registered if it hits our handler (400, 503, 500), but not 404
        is_registered = r.status_code in (400, 503, 500)
        return {
            "reachable": True,
            "status_code": r.status_code,
            "latency_ms": latency,
            "is_registered": is_registered,
            "response": r.text[:300],
        }
    except Exception as exc:
        latency = round((asyncio.get_event_loop().time() - t0) * 1000)
        return {
            "reachable": False,
            "status_code": None,
            "latency_ms": latency,
            "is_registered": False,
            "error": str(exc)[:200],
        }

def _get_local_bridge_hash() -> str | None:
    """Compute SHA-256 hash of the local host's whatsapp-bridge/index.js if accessible."""
    paths = [
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "whatsapp-bridge", "index.js")),
        os.path.abspath("../whatsapp-bridge/index.js"),
        os.path.abspath("whatsapp-bridge/index.js"),
        "/app/whatsapp-bridge/index.js",
    ]
    for path in paths:
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    return hashlib.sha256(f.read()).hexdigest()
            except Exception:
                pass
    return None

# ── Tunnel detection helpers ──────────────────────────────────────────────────

async def _detect_ngrok_url() -> str | None:
    """Query ngrok's local API (port 4040) to find the active public URL."""
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            r = await client.get("http://localhost:4040/api/tunnels")
            data = r.json()
            for tunnel in data.get("tunnels", []):
                if tunnel.get("proto") == "https":
                    return tunnel["public_url"]
            for tunnel in data.get("tunnels", []):
                return tunnel.get("public_url")
    except Exception:
        pass
    return None


async def _probe_url(url: str, timeout: float = 5.0) -> Dict[str, Any]:
    """HTTP probe: returns status_code, latency_ms, reachable."""
    t0 = asyncio.get_event_loop().time()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.get(url)
        latency = round((asyncio.get_event_loop().time() - t0) * 1000)
        return {"reachable": True, "status_code": r.status_code, "latency_ms": latency}
    except Exception as exc:
        latency = round((asyncio.get_event_loop().time() - t0) * 1000)
        return {"reachable": False, "status_code": None, "latency_ms": latency, "error": str(exc)[:120]}


async def _probe_webhook(url: str, token: str, timeout: float = 5.0) -> Dict[str, Any]:
    """POST a synthetic ping to the webhook endpoint and capture the response."""
    payload = {
        "eventName": "diagnostic_ping",
        "lead": {"_id": "diagnostic-probe", "name": "Diagnostic Probe"},
    }
    t0 = asyncio.get_event_loop().time()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.post(
                url,
                json=payload,
                headers={"x-telecrm-token": token, "content-type": "application/json"},
            )
        latency = round((asyncio.get_event_loop().time() - t0) * 1000)
        return {
            "reachable": True,
            "status_code": r.status_code,
            "latency_ms": latency,
            "response": r.text[:300],
        }
    except Exception as exc:
        latency = round((asyncio.get_event_loop().time() - t0) * 1000)
        return {
            "reachable": False,
            "status_code": None,
            "latency_ms": latency,
            "error": str(exc)[:200],
        }


def _fmt_ts(ts: str | None) -> str:
    if not ts:
        return '<span class="never">Never received</span>'
    try:
        dt = datetime.fromisoformat(ts)
        ago_sec = int((datetime.now(tz=timezone.utc) - dt).total_seconds())
        if ago_sec < 60:
            ago = f"{ago_sec}s ago"
        elif ago_sec < 3600:
            ago = f"{ago_sec // 60}m {ago_sec % 60}s ago"
        else:
            ago = f"{ago_sec // 3600}h {(ago_sec % 3600) // 60}m ago"
        return f'<span class="ts">{ts}</span> <span class="ago">({ago})</span>'
    except Exception:
        return f'<span class="ts">{ts}</span>'


def _status_badge(ok: bool, ok_label: str = "OK", fail_label: str = "FAIL") -> str:
    cls = "badge-ok" if ok else "badge-fail"
    label = ok_label if ok else fail_label
    return f'<span class="badge {cls}">{label}</span>'


# ── Diagnostic page route ─────────────────────────────────────────────────────

@router.get("/diagnostic", response_class=HTMLResponse, include_in_schema=False)
async def diagnostic_dashboard(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """
    GET /diagnostic — Phase 8 webhook diagnostic dashboard.
    Performs live probes and renders HTML report.
    """
    now_utc = datetime.now(tz=timezone.utc).isoformat()

    # ── DB stats ──────────────────────────────────────────────────────────
    total_leads = db.query(models.Lead).count()
    latest_lead = (
        db.query(models.Lead)
        .order_by(models.Lead.created_at.desc())
        .first()
    )

    # ── Tunnel detection ──────────────────────────────────────────────────
    tunnel_url = await _detect_ngrok_url()

    # ── Public reachability probes ─────────────────────────────────────────
    local_health = await _probe_url("http://localhost:8000/health")
    local_webhook_status = await _probe_url("http://localhost:8000/webhooks/telecrm/status")

    public_health: Dict[str, Any] = {}
    public_webhook: Dict[str, Any] = {}
    webhook_post_local: Dict[str, Any] = {}
    webhook_post_public: Dict[str, Any] = {}

    token = settings.TELECRM_ACCESS_TOKEN or ""

    webhook_post_local = await _probe_webhook(
        "http://localhost:8000/webhooks/telecrm", token
    )

    if tunnel_url:
        public_health = await _probe_url(f"{tunnel_url}/health")
        public_webhook = await _probe_url(f"{tunnel_url}/webhooks/telecrm/status")
        webhook_post_public = await _probe_webhook(
            f"{tunnel_url}/webhooks/telecrm", token
        )

    # ── WhatsApp Bridge probes ──────────────────────────────────────────────
    bridge_url = settings.WHATSAPP_BRIDGE_URL
    bridge_status = {"reachable": False, "status_code": None}
    bridge_groups = {"reachable": False, "groups": [], "count": 0}
    bridge_send_probe = await _probe_bridge_send(bridge_url)

    # Fetch status and group list from bridge
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r_status = await client.get(f"{bridge_url}/status")
            if r_status.status_code == 200:
                bridge_status = {"reachable": True, "status_code": 200, **r_status.json()}
            
            r_groups = await client.get(f"{bridge_url}/groups")
            if r_groups.status_code == 200:
                bridge_groups = {"reachable": True, "status_code": 200, **r_groups.json()}
    except Exception as e:
        bridge_status["error"] = str(e)

    # Compare code hashes
    local_hash = _get_local_bridge_hash()
    container_hash = bridge_status.get("code_hash", "unknown")
    hash_matched = False
    if local_hash and container_hash != "unknown":
        hash_matched = (local_hash == container_hash)

    # Check WhatsApp group matching
    target_group = settings.CRM_UPDATES_GROUP_NAME
    group_found_exact = False
    group_found_similar = []
    available_groups = bridge_groups.get("groups", [])
    for g in available_groups:
        subj = g.get("subject", "")
        if subj == target_group:
            group_found_exact = True
        elif subj.strip().lower() == target_group.strip().lower():
            group_found_similar.append(subj)

    # ── Health summary ─────────────────────────────────────────────────────
    wh = _webhook_health
    last_received = wh.get("last_webhook_received")
    last_event = wh.get("last_event_type") or "—"
    last_lead_id = wh.get("last_lead_id") or "—"

    backend_ok = local_health.get("reachable", False)
    tunnel_ok = bool(tunnel_url) and public_health.get("reachable", False)
    bridge_ok = bridge_status.get("reachable", False) and bridge_status.get("status") == "connected"

    overall_ok = backend_ok and tunnel_ok and last_received is not None and bridge_ok

    # Webhook URL TeleCRM should be configured to
    webhook_telecrm_url = f"{tunnel_url}/webhooks/telecrm" if tunnel_url else "TUNNEL NOT RUNNING — no public URL"

    # ── Render HTML ────────────────────────────────────────────────────────
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <title>Webhook & WhatsApp Diagnostic Dashboard</title>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet"/>
  <style>
    :root {{
      --bg: #0d1117;
      --surface: #161b22;
      --surface2: #21262d;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --green: #3fb950;
      --red: #f85149;
      --yellow: #d29922;
      --blue: #58a6ff;
      --purple: #bc8cff;
      --orange: #f0883e;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg);
      color: var(--text);
      font-family: 'Inter', sans-serif;
      font-size: 14px;
      line-height: 1.6;
      min-height: 100vh;
    }}
    header {{
      background: linear-gradient(135deg, #1a1f2e 0%, #0d1117 100%);
      border-bottom: 1px solid var(--border);
      padding: 24px 32px;
      display: flex;
      align-items: center;
      gap: 16px;
    }}
    .header-icon {{ font-size: 32px; }}
    header h1 {{ font-size: 22px; font-weight: 700; color: var(--text); }}
    header p {{ color: var(--muted); font-size: 13px; margin-top: 2px; }}
    .overall-status {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 14px;
      border-radius: 20px;
      font-weight: 600;
      font-size: 13px;
      margin-left: auto;
    }}
    .status-healthy {{ background: rgba(63,185,80,0.15); color: var(--green); border: 1px solid rgba(63,185,80,0.3); }}
    .status-degraded {{ background: rgba(248,81,73,0.15); color: var(--red); border: 1px solid rgba(248,81,73,0.3); }}
    .dot {{ width: 8px; height: 8px; border-radius: 50%; }}
    .dot-green {{ background: var(--green); box-shadow: 0 0 6px var(--green); animation: pulse 2s infinite; }}
    .dot-red {{ background: var(--red); }}
    @keyframes pulse {{
      0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.4; }}
    }}
    main {{ max-width: 1200px; margin: 0 auto; padding: 32px; }}
    .grid {{ display: grid; gap: 24px; }}
    .grid-2 {{ grid-template-columns: 1fr 1fr; }}
    .grid-3 {{ grid-template-columns: 1fr 1fr 1fr; }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
      transition: border-color 0.2s;
    }}
    .card:hover {{ border-color: var(--blue); }}
    .card-header {{
      padding: 16px 20px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
      font-size: 13px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }}
    .card-header .icon {{ font-size: 16px; }}
    .card-body {{ padding: 20px; }}
    .row {{
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      padding: 10px 0;
      border-bottom: 1px solid rgba(48,54,61,0.5);
      gap: 12px;
      min-height: 40px;
    }}
    .row:last-child {{ border-bottom: none; padding-bottom: 0; }}
    .row-label {{ color: var(--muted); font-size: 13px; min-width: 160px; flex-shrink: 0; }}
    .row-value {{ color: var(--text); font-size: 13px; text-align: right; word-break: break-all; }}
    .mono {{ font-family: 'JetBrains Mono', monospace; font-size: 12px; }}
    .badge {{
      display: inline-flex;
      align-items: center;
      padding: 2px 10px;
      border-radius: 12px;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.3px;
    }}
    .badge-ok {{ background: rgba(63,185,80,0.15); color: var(--green); border: 1px solid rgba(63,185,80,0.25); }}
    .badge-fail {{ background: rgba(248,81,73,0.15); color: var(--red); border: 1px solid rgba(248,81,73,0.25); }}
    .badge-warn {{ background: rgba(210,153,34,0.15); color: var(--yellow); border: 1px solid rgba(210,153,34,0.25); }}
    .badge-info {{ background: rgba(88,166,255,0.15); color: var(--blue); border: 1px solid rgba(88,166,255,0.25); }}
    .never {{ color: var(--red); font-style: italic; }}
    .ts {{ color: var(--text); font-family: 'JetBrains Mono', monospace; font-size: 11px; }}
    .ago {{ color: var(--muted); font-size: 11px; }}
    .big-stat {{
      text-align: center;
      padding: 20px;
    }}
    .big-stat .number {{ font-size: 42px; font-weight: 700; line-height: 1; }}
    .big-stat .label {{ color: var(--muted); font-size: 12px; margin-top: 6px; }}
    .number-green {{ color: var(--green); }}
    .number-red {{ color: var(--red); }}
    .number-blue {{ color: var(--blue); }}
    .alert-box {{
      padding: 14px 18px;
      border-radius: 8px;
      margin-bottom: 24px;
      font-weight: 500;
      display: flex;
      align-items: center;
      gap: 10px;
    }}
    .alert-critical {{
      background: rgba(248,81,73,0.1);
      border: 1px solid rgba(248,81,73,0.4);
      color: var(--red);
    }}
    .alert-ok {{
      background: rgba(63,185,80,0.1);
      border: 1px solid rgba(63,185,80,0.4);
      color: var(--green);
    }}
    .probe-result {{
      background: var(--surface2);
      border-radius: 6px;
      padding: 10px 14px;
      margin-top: 8px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 11px;
      color: var(--muted);
      line-height: 1.8;
    }}
    .section-title {{
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 1px;
      color: var(--muted);
      margin: 32px 0 16px;
    }}
    .url-box {{
      background: var(--surface2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 14px 18px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 13px;
      color: var(--blue);
      word-break: break-all;
      margin-top: 8px;
    }}
    .refresh-note {{
      text-align: center;
      color: var(--muted);
      font-size: 12px;
      margin-top: 32px;
      padding-top: 20px;
      border-top: 1px solid var(--border);
    }}
    @media (max-width: 768px) {{
      .grid-2, .grid-3 {{ grid-template-columns: 1fr; }}
      main {{ padding: 16px; }}
      header {{ padding: 16px; flex-wrap: wrap; }}
    }}
  </style>
</head>
<body>
<header>
  <div class="header-icon">🔬</div>
  <div>
    <h1>Webhook & WhatsApp Diagnostic Dashboard</h1>
    <p>Phase 8 & Observability Upgrade · Generated: {now_utc} · Auto-refreshes every 30s</p>
  </div>
  <div class="overall-status {'status-healthy' if overall_ok else 'status-degraded'}">
    <div class="dot {'dot-green' if overall_ok else 'dot-red'}"></div>
    {'PIPELINE HEALTHY' if overall_ok else 'PIPELINE DEGRADED'}
  </div>
</header>

<main>

{"" if overall_ok else f'''<div class="alert-box alert-critical">
  ⚠️ <strong>CRITICAL:</strong> Webhook pipeline is not functioning correctly.
  {"Backend is DOWN — FastAPI server not running." if not backend_ok else ""}
  {"Tunnel is DOWN or unreachable — TeleCRM cannot reach this server." if not tunnel_ok else ""}
  {"No webhooks have ever been received." if not last_received else ""}
  {"WhatsApp Bridge is disconnected or offline." if not bridge_ok else ""}
</div>'''}

<!-- ── Top stats row ─────────────────────────────────────── -->
<div class="grid grid-3">
  <div class="card">
    <div class="card-header"><span class="icon">🗄️</span> Total Leads in DB</div>
    <div class="card-body big-stat">
      <div class="number {'number-green' if total_leads > 0 else 'number-red'}">{total_leads}</div>
      <div class="label">leads in PostgreSQL</div>
    </div>
  </div>
  <div class="card">
    <div class="card-header"><span class="icon">📡</span> Backend Status</div>
    <div class="card-body big-stat">
      <div class="number {'number-green' if backend_ok else 'number-red'}">{'✓' if backend_ok else '✗'}</div>
      <div class="label">{'FastAPI is RUNNING on :8000' if backend_ok else 'FastAPI is DOWN — port 8000 not responding'}</div>
    </div>
  </div>
  <div class="card">
    <div class="card-header"><span class="icon">🌐</span> Public Tunnel</div>
    <div class="card-body big-stat">
      <div class="number {'number-green' if tunnel_ok else 'number-red'}">{'✓' if tunnel_ok else '✗'}</div>
      <div class="label">{'Tunnel active &amp; reachable' if tunnel_ok else 'No tunnel or unreachable'}</div>
    </div>
  </div>
</div>

<!-- ── WhatsApp Bridge Observability ────────────────────── -->
<div class="section-title">💬 WhatsApp Bridge Diagnostics & Observability</div>
<div class="grid grid-2">
  <div class="card">
    <div class="card-header"><span class="icon">💬</span> Bridge Connection & Route Status</div>
    <div class="card-body">
      <div class="row">
        <span class="row-label">Bridge Status</span>
        <span class="row-value">{_status_badge(bridge_status.get('reachable', False) and bridge_status.get('status') == 'connected')} <span class="ts">{bridge_status.get('status', 'offline').upper()}</span></span>
      </div>
      <div class="row">
        <span class="row-label">POST /send Route</span>
        <span class="row-value">{_status_badge(bridge_send_probe.get('is_registered', False))} <span class="mono">{bridge_send_probe.get('status_code', '—')} | {bridge_send_probe.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="row">
        <span class="row-label">Bridge Uptime</span>
        <span class="row-value">{int(bridge_status.get('uptime', 0))}s</span>
      </div>
      <div class="row">
        <span class="row-label">LID Map Size</span>
        <span class="row-value">{bridge_status.get('lid_map_size', 0)} entries</span>
      </div>
    </div>
  </div>

  <div class="card">
    <div class="card-header"><span class="icon">🐳</span> Docker Container Stale Code Check</div>
    <div class="card-body">
      <div class="row">
        <span class="row-label">Host index.js Hash</span>
        <span class="row-value mono" style="font-size:10px">{local_hash[:32] if local_hash else 'Not found on host'}</span>
      </div>
      <div class="row">
        <span class="row-label">Container index.js Hash</span>
        <span class="row-value mono" style="font-size:10px">{container_hash[:32]}</span>
      </div>
      <div class="row">
        <span class="row-label">Container Status</span>
        <span class="row-value">
          {_status_badge(hash_matched, "UP TO DATE", "STALE CODE (REBUILD NEEDED)" if local_hash else "UNKNOWN")}
        </span>
      </div>
    </div>
  </div>
</div>

<div class="section-title" style="margin-top:16px">👥 WhatsApp Group Validation</div>
<div class="card">
  <div class="card-header"><span class="icon">🛡️</span> Configured Group Name: "{target_group}"</div>
  <div class="card-body">
    <div class="row">
      <span class="row-label">Exact Match in Bridge</span>
      <span class="row-value">{_status_badge(group_found_exact, "EXACT MATCH FOUND", "NOT FOUND")}</span>
    </div>
    {f'''<div class="row" style="color:var(--orange)">
      <span class="row-label">⚠️ Casing/Spacing Mismatch</span>
      <span class="row-value">Found similar groups: {', '.join(f'"{g}"' for g in group_found_similar)}</span>
    </div>''' if not group_found_exact and group_found_similar else ''}
    <div class="row">
      <span class="row-label">Participating Groups ({bridge_groups.get('count', 0)})</span>
      <span class="row-value" style="font-size:11px;color:var(--muted)">{', '.join(g.get('subject','') for g in available_groups) or 'None'}</span>
    </div>
  </div>
</div>

<!-- ── Webhook Health ────────────────────────────────────── -->
<div class="section-title">📨 Webhook Health (in-memory, resets on restart)</div>
<div class="grid grid-2">
  <div class="card">
    <div class="card-header"><span class="icon">⏱️</span> Last Webhook Received</div>
    <div class="card-body">
      <div class="row">
        <span class="row-label">Timestamp</span>
        <span class="row-value">{_fmt_ts(last_received)}</span>
      </div>
      <div class="row">
        <span class="row-label">Event Type</span>
        <span class="row-value mono">{last_event}</span>
      </div>
      <div class="row">
        <span class="row-label">Lead ID</span>
        <span class="row-value mono">{last_lead_id}</span>
      </div>
      <div class="row">
        <span class="row-label">Last Greeting WA</span>
        <span class="row-value">{_fmt_ts(wh.get('last_successful_greeting_whatsapp'))}</span>
      </div>
      <div class="row">
        <span class="row-label">Last Greeting Email</span>
        <span class="row-value">{_fmt_ts(wh.get('last_successful_greeting_email'))}</span>
      </div>
      <div class="row">
        <span class="row-label">Last CRM Notify</span>
        <span class="row-value">{_fmt_ts(wh.get('last_successful_crm_notification'))}</span>
      </div>
    </div>
  </div>

  <div class="card">
    <div class="card-header"><span class="icon">🗂️</span> Latest Lead in Database</div>
    <div class="card-body">
      {"<div class='row'><span class='row-label'>Name</span><span class='row-value'>" + (latest_lead.name or '—') + "</span></div>" if latest_lead else ""}
      {"<div class='row'><span class='row-label'>TeleCRM ID</span><span class='row-value mono'>" + (latest_lead.lead_id or '—') + "</span></div>" if latest_lead else ""}
      {"<div class='row'><span class='row-label'>Phone</span><span class='row-value'>" + (latest_lead.phone or '—') + "</span></div>" if latest_lead else ""}
      {"<div class='row'><span class='row-label'>Created At</span><span class='row-value'>" + _fmt_ts(latest_lead.created_at.isoformat() if latest_lead.created_at else None) + "</span></div>" if latest_lead else ""}
      {"<div class='row'><span class='row-label'>Status</span><span class='row-value'>" + (latest_lead.status or '—') + "</span></div>" if latest_lead else ""}
      {"<div style='color: var(--red); padding: 10px 0; font-style: italic;'>No leads in database.</div>" if not latest_lead else ""}
    </div>
  </div>
</div>

<!-- ── Tunnel & URL config ───────────────────────────────── -->
<div class="section-title">🔗 Tunnel & URL Configuration</div>
<div class="card">
  <div class="card-header"><span class="icon">🚇</span> Active Tunnel</div>
  <div class="card-body">
    <div class="row">
      <span class="row-label">Detected Tunnel URL</span>
      <span class="row-value mono">{tunnel_url or '<span class="never">Not detected — ngrok/localtunnel not running</span>'}</span>
    </div>
    <div class="row">
      <span class="row-label">Tunnel Reachable</span>
      <span class="row-value">{_status_badge(tunnel_ok)}</span>
    </div>
    <div class="row">
      <span class="row-label">⚠️ Configure TeleCRM to POST to</span>
      <span class="row-value mono" style="color: var(--orange)">{webhook_telecrm_url}</span>
    </div>
  </div>
</div>

<!-- ── Reachability Probes ───────────────────────────────── -->
<div class="section-title">🔍 Reachability Probes (Live)</div>
<div class="grid grid-2">
  <div class="card">
    <div class="card-header"><span class="icon">🏠</span> Local Probes (localhost:8000)</div>
    <div class="card-body">
      <div class="row">
        <span class="row-label">GET /health</span>
        <span class="row-value">{_status_badge(local_health.get('reachable', False))} <span class="mono">{local_health.get('status_code', '—')} | {local_health.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="row">
        <span class="row-label">GET /webhooks/telecrm/status</span>
        <span class="row-value">{_status_badge(local_webhook_status.get('reachable', False))} <span class="mono">{local_webhook_status.get('status_code', '—')} | {local_webhook_status.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="row">
        <span class="row-label">POST /webhooks/telecrm</span>
        <span class="row-value">{_status_badge(webhook_post_local.get('reachable', False) and webhook_post_local.get('status_code') in (200,401,422))} <span class="mono">{webhook_post_local.get('status_code', '—')} | {webhook_post_local.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="probe-result">Response: {str(webhook_post_local.get('response', webhook_post_local.get('error', 'n/a')))[:200]}</div>
    </div>
  </div>

  <div class="card">
    <div class="card-header"><span class="icon">🌍</span> Public Probes (via tunnel)</div>
    <div class="card-body">
      {"<div style='color:var(--yellow);padding:10px 0'>⚠️ Tunnel not running — cannot probe public URLs</div>" if not tunnel_url else ""}
      {f'''<div class="row">
        <span class="row-label">GET /health</span>
        <span class="row-value">{_status_badge(public_health.get('reachable', False))} <span class="mono">{public_health.get('status_code', '—')} | {public_health.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="row">
        <span class="row-label">GET /webhooks/telecrm/status</span>
        <span class="row-value">{_status_badge(public_webhook.get('reachable', False))} <span class="mono">{public_webhook.get('status_code', '—')} | {public_webhook.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="row">
        <span class="row-label">POST /webhooks/telecrm</span>
        <span class="row-value">{_status_badge(webhook_post_public.get('reachable', False) and webhook_post_public.get('status_code') in (200,401,422))} <span class="mono">{webhook_post_public.get('status_code', '—')} | {webhook_post_public.get('latency_ms', '—')}ms</span></span>
      </div>
      <div class="probe-result">Response: {str(webhook_post_public.get('response', webhook_post_public.get('error', 'n/a')))[:200]}</div>''' if tunnel_url else ""}
    </div>
  </div>
</div>

<!-- ── Configuration summary ─────────────────────────────── -->
<div class="section-title">⚙️ Application Configuration</div>
<div class="card">
  <div class="card-header"><span class="icon">🔧</span> Settings</div>
  <div class="card-body">
    <div class="row">
      <span class="row-label">TeleCRM Enabled</span>
      <span class="row-value">{_status_badge(settings.TELECRM_ENABLED, 'YES', 'NO')}</span>
    </div>
    <div class="row">
      <span class="row-label">Auth Token Set</span>
      <span class="row-value">{_status_badge(bool(settings.TELECRM_ACCESS_TOKEN))} <span class="mono">prefix: {settings.TELECRM_ACCESS_TOKEN[:12] + '...' if settings.TELECRM_ACCESS_TOKEN else 'NOT SET'}</span></span>
    </div>
    <div class="row">
      <span class="row-label">HMAC Secret Set</span>
      <span class="row-value">{_status_badge(bool(settings.TELECRM_WEBHOOK_SECRET), 'YES', 'NO (token auth used)')}</span>
    </div>
    <div class="row">
      <span class="row-label">Auth Header Name</span>
      <span class="row-value mono">{settings.TELECRM_AUTH_HEADER_NAME}</span>
    </div>
    <div class="row">
      <span class="row-label">Enterprise ID</span>
      <span class="row-value mono">{settings.TELECRM_ENTERPRISE_ID or '—'}</span>
    </div>
    <div class="row">
      <span class="row-label">Database URL</span>
      <span class="row-value mono">{settings.DATABASE_URL[:60]}{'...' if len(settings.DATABASE_URL) > 60 else ''}</span>
    </div>
    <div class="row">
      <span class="row-label">WhatsApp Bridge URL</span>
      <span class="row-value mono">{settings.WHATSAPP_BRIDGE_URL}</span>
    </div>
    <div class="row">
      <span class="row-label">CRM Group (protected)</span>
      <span class="row-value mono">{settings.CRM_UPDATES_GROUP_NAME}</span>
    </div>
  </div>
</div>

<!-- ── Diagnosis ─────────────────────────────────────────── -->
<div class="section-title">🩺 Root-Cause Diagnosis</div>
<div class="card">
  <div class="card-header"><span class="icon">🔎</span> Diagnostics Check & Fix Guide</div>
  <div class="card-body">
    <div style="line-height: 1.9; color: var(--text);">
      {"<div class='alert-box alert-critical'>🔴 <strong>ROOT CAUSE:</strong> The WhatsApp Bridge is not running or unreachable at the configured URL. Check the node bridge process.</div>" if not bridge_status.get('reachable') else ""}
      {"<div class='alert-box alert-critical'>🔴 <strong>ROOT CAUSE:</strong> WhatsApp is NOT linked/connected on the bridge. Scan the QR code in the bridge logs.</div>" if bridge_status.get('reachable') and not bridge_ok else ""}
      {"<div class='alert-box alert-critical'>🔴 <strong>ROOT CAUSE:</strong> Webhook POST /send is NOT registered on the bridge (404 returned). Running bridge container code is stale. Rebuild needed.</div>" if bridge_status.get('reachable') and not bridge_send_probe.get('is_registered') else ""}
      {"<div class='alert-box alert-critical'>🔴 <strong>ROOT CAUSE:</strong> Target group exactly matching '" + target_group + "' was NOT found in WhatsApp participating groups. Double check spelling and spacing.</div>" if bridge_ok and not group_found_exact else ""}
      {"<div class='alert-box alert-critical'>🔴 <strong>ROOT CAUSE:</strong> The FastAPI backend is NOT running on port 8000.</div>" if not backend_ok else ""}
      {"<div class='alert-box alert-critical'>🔴 <strong>ROOT CAUSE:</strong> Public Tunnel is not running. TeleCRM cannot deliver events.</div>" if not tunnel_ok else ""}
      
      {"<div class='alert-box alert-ok'>✅ Backend, Tunnel, WhatsApp Bridge, and Target Group match are all healthy and connected! Webhook pipeline is ready.</div>" if backend_ok and tunnel_ok and bridge_ok and bridge_send_probe.get('is_registered') and group_found_exact else ""}

      <p style="margin-top: 12px; color: var(--muted); font-size: 13px;">
        <strong>Fix checklist:</strong><br/>
        1. Start backend: <code style="background:var(--surface2);padding:2px 6px;border-radius:4px">cd backend && venv\\Scripts\\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload</code><br/>
        2. Start bridge: <code style="background:var(--surface2);padding:2px 6px;border-radius:4px">cd whatsapp-bridge && npm run dev</code> (or rebuild docker image if stale: <code style="background:var(--surface2);padding:2px 6px;border-radius:4px">docker compose up -d --build whatsapp-bridge</code>)<br/>
        3. Check QR code / linkage: View the bridge stdout console logs to scan the QR terminal.<br/>
        4. Copy the ngrok HTTPS URL and set it in TeleCRM Settings.
      </p>
    </div>
  </div>
</div>

<div class="refresh-note">
  Auto-refreshing in <span id="countdown">30</span>s &nbsp;·&nbsp;
  <a href="/diagnostic" style="color:var(--blue)">Refresh now</a> &nbsp;·&nbsp;
  <a href="/webhooks/telecrm/status" style="color:var(--blue)">Raw JSON</a> &nbsp;·&nbsp;
  <a href="/docs" style="color:var(--blue)">API Docs</a>
</div>

</main>

<script>
  let secs = 30;
  const el = document.getElementById('countdown');
  setInterval(() => {{
    secs--;
    el.textContent = secs;
    if (secs <= 0) window.location.reload();
  }}, 1000);
</script>
</body>
</html>"""
    return HTMLResponse(content=html, status_code=200)


@router.get("/diagnostic/metrics")
async def get_diagnostic_metrics():
    """
    GET /diagnostic/metrics — Expose operational metrics for monitoring.
    """
    from app.services.metrics import get_metrics_registry
    registry = get_metrics_registry()
    metrics = registry.get_metrics()

    total_hits = metrics.faq_hits_count + metrics.llm_hits_count
    faq_hit_rate = metrics.faq_hits_count / total_hits if total_hits > 0 else 0.0
    llm_hit_rate = metrics.llm_hits_count / total_hits if total_hits > 0 else 0.0

    avg_response_time = metrics.total_llm_response_time_ms / metrics.llm_hits_count if metrics.llm_hits_count > 0 else 0.0
    avg_tokens = metrics.total_llm_tokens_used / metrics.llm_hits_count if metrics.llm_hits_count > 0 else 0.0

    return {
        "total_inbound_whatsapp_messages": metrics.inbound_whatsapp_count,
        "total_outbound_whatsapp_messages": metrics.outbound_whatsapp_count,
        "duplicate_messages_ignored": metrics.duplicates_ignored_count,
        "duplicate_emails_prevented": metrics.duplicates_emails_prevented,
        "faq_hits": metrics.faq_hits_count,
        "llm_hits": metrics.llm_hits_count,
        "faq_hit_rate": round(faq_hit_rate, 4),
        "llm_hit_rate": round(llm_hit_rate, 4),
        "average_response_time_ms": round(avg_response_time, 2),
        "average_tokens_used": round(avg_tokens, 2),
        "llm_failures": metrics.llm_failures_count,
        "email_delivery_failures": metrics.email_failures_count,
        "whatsapp_delivery_failures": metrics.whatsapp_failures_count,
    }


@router.get("/diagnostic/queue-health")
async def get_diagnostic_queue_health():
    """
    GET /diagnostic/queue-health — Expose dual-lane outbound queue metrics and worker statuses.
    """
    from app.services.outbound_queue import get_outbound_queue
    oq = get_outbound_queue()
    return oq.get_runtime_health_metrics()


@router.post("/diagnostic/reconcile-fresh-leads")
async def reconcile_fresh_leads_endpoint(
    lead_id: Optional[int] = None,
    batch_size: int = 50,
    dry_run: bool = False,
    force_unblock_cooldown: bool = False,
    db: Session = Depends(get_db),
):
    """
    POST /diagnostic/reconcile-fresh-leads
    Audits existing Fresh leads, detects missing greetings, and reconciles outreach state.
    """
    from app.services.greeting_service import reconcile_fresh_lead_outreach_state
    result = reconcile_fresh_lead_outreach_state(
        db=db,
        lead_id=lead_id,
        batch_size=batch_size,
        dry_run=dry_run,
        force_unblock_cooldown=force_unblock_cooldown,
    )
    return result


@router.post("/diagnostic/reconcile-campaigns")
async def reconcile_campaigns_endpoint(
    batch_size: int = 50,
    dry_run: bool = False,
    db: Session = Depends(get_db),
):
    """
    POST /diagnostic/reconcile-campaigns
    Self-heals failed campaign events (132001, missing template names, or param mismatches).
    """
    from app.services.campaign_scheduler import reconcile_failed_whatsapp_campaigns
    result = reconcile_failed_whatsapp_campaigns(
        db=db,
        dry_run=dry_run,
        batch_size=batch_size,
    )
    return result


@router.get("/diagnostic/meta-templates")
async def get_meta_templates_diagnostic():
    """
    GET /diagnostic/meta-templates
    Returns the canonical template registry catalog and live verification status.
    """
    from app.services.meta_template_registry import MetaTemplateRegistry
    all_specs = MetaTemplateRegistry.get_all_specs()
    specs_data = {
        stage: {
            "template_name": spec.meta_template_name,
            "category": spec.category,
            "language": spec.language,
            "expected_param_count": spec.expected_param_count,
            "variables": spec.variables,
            "status": spec.status,
        }
        for stage, spec in all_specs.items()
    }
    return {
        "registry": specs_data,
        "blacklisted_templates": list(MetaTemplateRegistry.KNOWN_INVALID_TEMPLATES),
    }


@router.get("/diagnostic/whatsapp-health")
async def whatsapp_health_diagnostic(db: Session = Depends(get_db)):
    """
    GET /diagnostic/whatsapp-health (Section 25).
    Exposes customer WhatsApp Meta health isolated from internal CRM group traffic.
    """
    from app.services.outbound_queue import get_outbound_queue
    from app.models import CommunicationEvent, LeadFollowupSchedule
    from sqlalchemy import or_, and_

    q = get_outbound_queue()
    q_metrics = q.get_runtime_health_metrics()

    customer_events = db.query(CommunicationEvent).filter(
        CommunicationEvent.channel == "whatsapp",
        or_(
            CommunicationEvent.queue_lane == "CUSTOMER_WHATSAPP_META",
            CommunicationEvent.queue_lane.is_(None),
        ),
    )

    customer_queued = customer_events.filter(CommunicationEvent.delivery_status == "QUEUED").count()
    customer_processing = customer_events.filter(CommunicationEvent.delivery_status == "PROCESSING").count()
    customer_sent = customer_events.filter(CommunicationEvent.delivery_status.in_(["SENT", "sent"])).count()
    customer_delivered = customer_events.filter(CommunicationEvent.delivery_status.in_(["DELIVERED", "delivered", "READ", "read"])).count()
    customer_failed = customer_events.filter(CommunicationEvent.delivery_status.in_(["FAILED", "failed", "DEAD_LETTER", "QUEUE_ENQUEUE_FAILED"])).count()
    customer_suppressed = customer_events.filter(CommunicationEvent.delivery_status == "SUPPRESSED").count()
    customer_opted_out = customer_events.filter(CommunicationEvent.delivery_status == "OPTED_OUT").count()

    audit_snap = q.get_queue_audit_snapshot(db)
    live_queued_db_count = audit_snap["live_total"]
    stale_queued_db_count = audit_snap["stale_orphaned"]

    customer_131049 = customer_events.filter(CommunicationEvent.provider_error_code == 131049).count()
    customer_131026 = customer_events.filter(CommunicationEvent.provider_error_code == 131026).count()
    customer_132001 = customer_events.filter(CommunicationEvent.provider_error_code == 132001).count()

    last_sent_ev = customer_events.filter(CommunicationEvent.sent_at.isnot(None)).order_by(CommunicationEvent.sent_at.desc()).first()
    last_deliv_ev = customer_events.filter(CommunicationEvent.delivered_at.isnot(None)).order_by(CommunicationEvent.delivered_at.desc()).first()

    customer_last_dispatch = (
        last_sent_ev.sent_at.isoformat() if last_sent_ev and last_sent_ev.sent_at else q_metrics.get("customer_last_dispatched_at")
    )
    customer_last_delivery = (
        last_deliv_ev.delivered_at.isoformat() if last_deliv_ev and last_deliv_ev.delivered_at else q_metrics.get("customer_last_delivered_at")
    )

    pstate = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
    customer_meta_next_eligible_at = None
    pacing_cooldown_remaining_seconds = 0
    now_utc = datetime.now(tz=timezone.utc)
    if pstate and pstate.last_send_at:
        last_s = pstate.last_send_at if pstate.last_send_at.tzinfo else pstate.last_send_at.replace(tzinfo=timezone.utc)
        pacing_interval = getattr(settings, "WHATSAPP_SEND_INTERVAL_SECONDS", 300)
        next_dt = last_s + timedelta(seconds=pacing_interval)
        customer_meta_next_eligible_at = next_dt.isoformat()
        pacing_cooldown_remaining_seconds = max(0, int((next_dt - now_utc).total_seconds()))

    from app.services.greeting_service import get_fresh_greeting_eligibility_counts
    greeting_counts = get_fresh_greeting_eligibility_counts(db)
    missing_greeting_count = greeting_counts["missing"]

    fu_query = db.query(LeadFollowupSchedule)
    followups_pending = fu_query.filter(LeadFollowupSchedule.status == "PENDING").count()
    followups_deferred = fu_query.filter(LeadFollowupSchedule.status.in_(["DEFERRED", "DEFERRED_WINDOW_CLOSED"])).count()
    followups_sent = fu_query.filter(LeadFollowupSchedule.status.in_(["SENT", "PROCESSING"])).count()
    followups_delivered = fu_query.filter(LeadFollowupSchedule.status == "DELIVERED").count()

    return {
        "customer_queue_depth": q_metrics.get("customer_depth", 0),
        "customer_meta_depth": q_metrics.get("customer_depth", 0),
        "customer_oldest_age": q_metrics.get("customer_oldest_age", 0.0),
        "customer_queued": customer_queued,
        "live_queued_db_count": live_queued_db_count,
        "stale_queued_db_count": stale_queued_db_count,
        "customer_processing": customer_processing,
        "customer_meta_processing": customer_processing,
        "customer_sent": customer_sent,
        "customer_accepted": q_metrics.get("customer_accepted", customer_sent),
        "customer_delivered": customer_delivered,
        "customer_failed": customer_failed,
        "customer_suppressed": customer_suppressed,
        "customer_opted_out": customer_opted_out,
        "customer_131049": customer_131049,
        "customer_131026": customer_131026,
        "customer_132001": customer_132001,
        "customer_last_dispatch": customer_last_dispatch,
        "customer_last_delivery": customer_last_delivery,
        "customer_meta_next_eligible_at": customer_meta_next_eligible_at,
        "pacing_cooldown_remaining_seconds": pacing_cooldown_remaining_seconds,
        "pacing_interval_seconds": getattr(settings, "WHATSAPP_SEND_INTERVAL_SECONDS", 300),
        "max_sends_per_hour": getattr(settings, "WHATSAPP_MAX_SENDS_PER_HOUR", 8),
        "worker_running": bool(q.running),
        "active_customer_event_ids": sorted(q._active_customer_event_ids),
        "missing_greeting_count": missing_greeting_count,
        "followups_pending": followups_pending,
        "followups_deferred": followups_deferred,
        "followups_sent": followups_sent,
        "followups_delivered": followups_delivered,
    }


@router.get("/diagnostic/whatsapp-queue-audit")
async def whatsapp_queue_audit_endpoint(
    message_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """
    GET /diagnostic/whatsapp-queue-audit
    Read-only audit comparing QUEUED/PROCESSING CommunicationEvents against the
    live outbound queue and independently validating consent, opt-out, phone,
    template approval/language, and duplicate send state.
    """
    from app.services.outbound_queue import get_outbound_queue
    return get_outbound_queue().reconcile_queued_events(
        db,
        dry_run=True,
        requeue_eligible=False,
        message_type_filter=message_type,
    )


@router.post("/diagnostic/reconcile-queued-whatsapp")
async def reconcile_queued_whatsapp_endpoint(
    dry_run: bool = True,
    requeue_eligible: bool = False,
    message_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """
    POST /diagnostic/reconcile-queued-whatsapp
    Controlled reconciliation for stale/queued WhatsApp CommunicationEvents.
    Defaults to dry_run=True and requeue_eligible=False. Never bulk-sends
    without full eligibility checks and never marks unsent rows SENT.
    """
    from app.services.outbound_queue import get_outbound_queue
    return get_outbound_queue().reconcile_queued_events(
        db,
        dry_run=dry_run,
        requeue_eligible=requeue_eligible,
        message_type_filter=message_type,
    )


@router.post("/diagnostic/reconcile-failed-messages")
async def reconcile_failed_messages_endpoint(
    batch_size: int = 100,
    dry_run: bool = False,
    lead_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """
    POST /diagnostic/reconcile-failed-messages (Section 6).
    Reconciles all failed WhatsApp messages with provider error classification.
    """
    from app.services.failed_message_recovery import reconcile_failed_whatsapp_messages
    result = reconcile_failed_whatsapp_messages(
        db=db,
        dry_run=dry_run,
        batch_size=batch_size,
        lead_id=lead_id,
    )
    return result


