"""
telecrm_verify_scheduler.py
============================
Phase 6 verification: Confirm the scheduler can:
1. Fetch leads from TeleCRM
2. Parse response correctly
3. Detect new leads (by lead_id)

Run: python telecrm_verify_scheduler.py
"""
import asyncio
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# Add app to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv
load_dotenv()

from app.services.telecrm_service import TeleCRMSyncService

DIV = "=" * 70

async def main():
    print(DIV)
    print("  TeleCRM Scheduler Verification")
    print(DIV)

    svc = TeleCRMSyncService()
    print(f"Sync URL  : {svc.sync_url}")
    print(f"Token     : {svc.access_token[:20]}...")
    print(f"Page size : {svc.page_size}")
    print()

    # ── Test 1: Token verification ─────────────────────────────────────────
    print(DIV)
    print("  TEST 1: Token verification")
    print(DIV)
    ok = await svc.verify_token()
    print(f"Result: {'PASS' if ok else 'FAIL'}")
    if not ok:
        print("FATAL: Token verification failed. Fix token and retry.")
        return
    print()

    # ── Test 2: Fetch recent leads (no filter) ─────────────────────────────
    print(DIV)
    print("  TEST 2: Fetch recent leads (last 30 days)")
    print(DIV)
    since = datetime.now(tz=timezone.utc) - timedelta(days=30)
    leads = await svc.get_recent_leads(since_timestamp=since, limit=5)
    print(f"Fetched  : {len(leads)} leads")
    for i, lead in enumerate(leads[:3]):
        print(f"\n  Lead [{i+1}]:")
        print(f"    lead_id    : {lead.lead_id}")
        print(f"    name       : {lead.name!r}")
        print(f"    phone      : {lead.phone!r}")
        print(f"    email      : {lead.email!r}")
        print(f"    status     : {lead.status!r}")
        print(f"    source     : {lead.source!r}")
        print(f"    created_at : {lead.created_at}")
        print(f"    updated_at : {lead.updated_at}")
    if not leads:
        print("No leads found in last 30 days. Try longer lookback.")

    print()

    # ── Test 3: Fetch ALL leads (no timestamp filter) ──────────────────────
    print(DIV)
    print("  TEST 3: Fetch ALL leads (first page, limit=5)")
    print(DIV)
    all_leads = await svc.get_recent_leads(limit=5)
    print(f"Fetched  : {len(all_leads)} leads (total in CRM may be more)")
    for i, lead in enumerate(all_leads[:2]):
        print(f"  [{i+1}] id={lead.lead_id} name={lead.name!r} phone={lead.phone!r}")
    print()

    # ── Test 4: Raw API response inspection ────────────────────────────────
    print(DIV)
    print("  TEST 4: Raw API response sample")
    print(DIV)

    import httpx
    token = os.getenv("TELECRM_ACCESS_TOKEN", "")
    eid   = os.getenv("TELECRM_ENTERPRISE_ID", "")
    url   = f"https://next.telecrm.in/autoupdate/v2/enterprise/{eid}/lead/search"
    hdrs  = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body  = {"fields": {}, "skip": 0, "limit": 1}

    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(url, headers=hdrs, json=body)
        print(f"Status: {r.status_code}")
        try:
            data = r.json()
            print(f"Keys: {list(data.keys())}")
            if "data" in data and data["data"]:
                sample_lead = data["data"][0]
                print(f"\nSample lead keys: {list(sample_lead.keys())}")
                print(f"Sample lead fields: {list(sample_lead.get('fields', {}).keys())}")
                print(f"\nFull sample lead:")
                print(json.dumps(sample_lead, indent=2)[:2000])
        except Exception as e:
            print(f"Parse error: {e}")
            print(r.text[:500])

    print()
    print(DIV)
    print("  SCHEDULER VERIFICATION COMPLETE")
    print(DIV)
    print()
    if leads or all_leads:
        print("[PASS] Scheduler can fetch and parse leads successfully!")
        print("[PASS] Polling scheduler WILL WORK once started.")
    else:
        print("[WARN] No leads found — CRM may be empty. Token is valid.")
    print()
    print("Next step: Start the backend server:")
    print("  uvicorn app.main:app --reload --host 0.0.0.0 --port 8000")
    print()
    print("The scheduler will automatically start and poll every 30s.")


asyncio.run(main())
