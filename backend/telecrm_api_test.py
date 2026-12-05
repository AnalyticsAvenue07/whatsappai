"""
telecrm_api_test.py
===================
Phase 1-4: Discover the working TeleCRM endpoint and auth format.

Run from the backend directory:
    python telecrm_api_test.py

Logs every status code and response body for every endpoint/method/auth
combination so you can identify the first 200.
"""

import asyncio
import json
import os
import sys
import io
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

# Force UTF-8 stdout on Windows to avoid cp1252 UnicodeEncodeError
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# ── Load env ──────────────────────────────────────────────────────────────────
load_dotenv()

ACCESS_TOKEN    = os.getenv("TELECRM_ACCESS_TOKEN", "").strip()
ENTERPRISE_ID   = os.getenv("TELECRM_ENTERPRISE_ID", "").strip()

DIVIDER = "=" * 70

def banner(title: str) -> None:
    print(f"\n{DIVIDER}")
    print(f"  {title}")
    print(DIVIDER)

# ── Phase 1: Token sanity ─────────────────────────────────────────────────────
banner("PHASE 1 — Token / Config Inspection")
print(f"ENTERPRISE_ID : {ENTERPRISE_ID!r}")
print(f"ACCESS_TOKEN  : {ACCESS_TOKEN!r}")
print()

if not ACCESS_TOKEN:
    print("[FATAL] TELECRM_ACCESS_TOKEN is empty in .env — aborting.")
    sys.exit(1)

if not ENTERPRISE_ID:
    print("[WARN]  TELECRM_ENTERPRISE_ID is empty — URL-based paths will be skipped.")

# Token format check
parts = ACCESS_TOKEN.split(":")
print(f"Token parts   : {len(parts)}")
for i, p in enumerate(parts):
    print(f"  Part {i+1}: len={len(p)}  value={p[:20]}...")

# ── Phase 2: Build candidate endpoints ───────────────────────────────────────
banner("PHASE 2 — Candidate Endpoints")

EID = ENTERPRISE_ID  # short alias

ENDPOINTS = []

if EID:
    ENDPOINTS += [
        # ── Known public-doc pattern (autoupdatelead — push only) ──────────
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/autoupdatelead",
         "auto-update-lead (public doc)"),

        # ── /lead/search variants ──────────────────────────────────────────
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/search",
         "lead/search POST"),
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/search",
         "lead/search GET"),

        # ── /leads (plural) ────────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads",
         "leads GET"),
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads",
         "leads POST"),

        # ── /lead (singular) ──────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead",
         "lead GET"),
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead",
         "lead POST"),

        # ── /lead/list ─────────────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/list",
         "lead/list GET"),
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/list",
         "lead/list POST"),

        # ── /lead/all ──────────────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/all",
         "lead/all GET"),

        # ── /leads/search ─────────────────────────────────────────────────
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/search",
         "leads/search POST"),
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/search",
         "leads/search GET"),

        # ── /leads/list ────────────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/list",
         "leads/list GET"),

        # ── sync/pull endpoints ────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/sync",
         "lead/sync GET"),
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/sync",
         "lead/sync POST"),
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/pull",
         "leads/pull GET"),
        ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/pull",
         "leads/pull POST"),

        # ── v2 prefix ─────────────────────────────────────────────────────
        ("GET",  f"https://app.telecrm.in/api/v2/enterprise/{EID}/leads",
         "v2/leads GET"),
        ("POST", f"https://app.telecrm.in/api/v2/enterprise/{EID}/leads",
         "v2/leads POST"),
        ("POST", f"https://app.telecrm.in/api/v2/enterprise/{EID}/lead/search",
         "v2/lead/search POST"),

        # ── contacts (some CRMs expose leads as contacts) ─────────────────
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/contact",
         "contact GET"),
        ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/contacts",
         "contacts GET"),
    ]

# Auth headers to try for each endpoint
AUTH_VARIANTS = [
    ("raw-token",        {"Authorization": ACCESS_TOKEN}),
    ("x-access-token",   {"x-access-token": ACCESS_TOKEN}),
    ("Bearer",           {"Authorization": f"Bearer {ACCESS_TOKEN}"}),
    ("Token",            {"Authorization": f"Token {ACCESS_TOKEN}"}),
    ("x-auth-token",     {"x-auth-token": ACCESS_TOKEN}),
    ("api-key header",   {"x-api-key": ACCESS_TOKEN}),
]

# Generic JSON payloads (used for POST)
POST_PAYLOADS = [
    {"page": 1, "limit": 5},
    {"page": 1, "pageSize": 5},
    {"limit": 5, "sort": "-createdAt"},
    {"filters": {}, "page": 1, "limit": 5},
    {},
]

# GET query params
GET_PARAMS = [
    {"limit": 5},
    {"limit": 5, "page": 1},
    {"limit": 5, "sort": "-createdAt"},
    {},
]

# ── Phase 3: Execute probe ────────────────────────────────────────────────────
banner("PHASE 3 — Live API Probe")

results = []

async def probe_endpoint(client: httpx.AsyncClient, method: str, url: str, label: str,
                          auth_label: str, auth_headers: dict):
    base_headers = {"Content-Type": "application/json", **auth_headers}
    payload_list = POST_PAYLOADS if method == "POST" else [None]
    param_list   = GET_PARAMS    if method == "GET"  else [{}]

    # Try first payload/param combo
    payload = payload_list[0]
    params  = param_list[0]

    try:
        if method == "GET":
            r = await client.get(url, headers=base_headers, params=params)
        else:
            r = await client.post(url, headers=base_headers, json=payload)

        body_preview = r.text[:500] if r.text else "(empty)"
        record = {
            "method":     method,
            "url":        url,
            "label":      label,
            "auth":       auth_label,
            "status":     r.status_code,
            "body":       body_preview,
            "payload":    payload,
            "params":     params if method == "GET" else None,
        }
        results.append(record)

        if r.status_code == 200:
            status_icon = "[OK]"
        elif r.status_code in (401, 403):
            status_icon = "[AUTH]"
        elif r.status_code == 404:
            status_icon = "[404]"
        else:
            status_icon = "[WARN]"
        print(f"{status_icon}  [{r.status_code}] {method:4s}  {label:<30s}  auth={auth_label}")
        if r.status_code != 404:
            # Print body for non-404s (more interesting)
            print(f"         Body: {body_preview[:200]}")

        return record

    except Exception as exc:
        print(f"[ERR]  {method:4s}  {label:<30s}  auth={auth_label}  err={exc}")
        return None


async def run_probe():
    print(f"\nTotal combinations to test: {len(ENDPOINTS)} endpoints × {len(AUTH_VARIANTS)} auth = {len(ENDPOINTS)*len(AUTH_VARIANTS)}")
    print("(Only first payload/param variant shown for brevity — if endpoint returns 200, all variants will be tested)\n")

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for method, url, label in ENDPOINTS:
            for auth_label, auth_headers in AUTH_VARIANTS:
                await probe_endpoint(client, method, url, label, auth_label, auth_headers)

    # ── Phase 4: Identify winners ─────────────────────────────────────────
    banner("PHASE 4 — Results Summary")

    successful = [r for r in results if r and r["status"] == 200]
    auth_errors = [r for r in results if r and r["status"] in (401, 403)]
    not_found   = [r for r in results if r and r["status"] == 404]

    print(f"[OK]   HTTP 200 (SUCCESS)   : {len(successful)}")
    print(f"[AUTH] HTTP 401/403 (AUTH)  : {len(auth_errors)}")
    print(f"[404]  HTTP 404 (NOT FOUND) : {len(not_found)}")
    print()

    if successful:
        print("=" * 70)
        print("  WORKING ENDPOINTS FOUND:")
        print("=" * 70)
        for r in successful:
            print(f"\n  Method      : {r['method']}")
            print(f"  URL         : {r['url']}")
            print(f"  Auth Header : {r['auth']}")
            print(f"  Payload     : {json.dumps(r['payload'], indent=4) if r['payload'] else r['params']}")
            print(f"  Response    : {r['body'][:800]}")
        return successful

    elif auth_errors:
        print("🔐  Got 401/403 responses — token is RECOGNIZED but rejected.")
        print("    This means the endpoint exists but auth header is wrong.")
        print("\n  Auth-error endpoints:")
        seen = set()
        for r in auth_errors:
            key = f"{r['method']} {r['url']}"
            if key not in seen:
                seen.add(key)
                print(f"    {r['method']} {r['url']}")
                print(f"       First auth tried: {r['auth']}  body={r['body'][:200]}")
    else:
        print("❌  All endpoints returned 404. The endpoint pattern is unknown.")
        print("    Recommendation: Log into TeleCRM dashboard > Settings > Sync API")
        print("    and copy the exact endpoint URL from there.")

    return successful


# ── Deep-test successful endpoint with all auth + payload variants ────────────
async def deep_test(url: str, method: str, auth_label: str, auth_headers: dict):
    banner(f"DEEP TEST — {method} {url}")
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        base_headers = {"Content-Type": "application/json", **auth_headers}

        variants = POST_PAYLOADS if method == "POST" else GET_PARAMS
        for variant in variants:
            print(f"\n  Payload/Params: {variant}")
            try:
                if method == "GET":
                    r = await client.get(url, headers=base_headers, params=variant)
                else:
                    r = await client.post(url, headers=base_headers, json=variant)
                print(f"  Status : {r.status_code}")
                try:
                    body = r.json()
                    print(f"  Body   : {json.dumps(body, indent=4)[:2000]}")
                except Exception:
                    print(f"  Body   : {r.text[:1000]}")
            except Exception as exc:
                print(f"  Error  : {exc}")


async def main():
    winners = await run_probe()

    if winners:
        # Deep-test the first successful combination
        w = winners[0]
        # Map auth_label back to headers
        auth_map = {label: hdrs for label, hdrs in AUTH_VARIANTS}
        auth_hdrs = auth_map.get(w["auth"], {})
        await deep_test(w["url"], w["method"], w["auth"], auth_hdrs)

    # ── Write results to file ─────────────────────────────────────────────
    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_file = f"telecrm_probe_results_{ts}.json"
    with open(out_file, "w") as f:
        json.dump([r for r in results if r], f, indent=2)
    print(f"\n[DONE]  Full results saved to: {out_file}")
    print(f"    Run: type {out_file}")


asyncio.run(main())
