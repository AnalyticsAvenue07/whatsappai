"""
telecrm_sync_deep_probe.py
==========================
Targeted investigation of TeleCRM's sync/pull mechanism.

Key observations from previous probe:
  - POST /leads   -> 400 "Insufficient Information"  (token WORKS, body wrong)
  - POST /lead    -> 400 "Insufficient Information"  (token WORKS, body wrong)
  - GET  /lead/search  -> 403 NOT_AUTHORIZED
  - GET  /lead/sync    -> 403 NOT_AUTHORIZED

Strategy:
1. Test POST /autoupdatelead with a real body to confirm token auth
2. Test GET /lead/sync with multiple query param structures
3. Test POST /lead with different bodies to look for a "get" action
4. Check if there's a "pull" action parameter in the body
5. Try /lead/search with POST and body containing special action fields

Run: python telecrm_sync_deep_probe.py
"""

import asyncio
import io
import json
import os
import sys
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

load_dotenv()

TOKEN  = os.getenv("TELECRM_ACCESS_TOKEN", "").strip()
EID    = os.getenv("TELECRM_ENTERPRISE_ID", "").strip()
BASE   = f"https://app.telecrm.in/api/b1/enterprise/{EID}"

DIV = "=" * 70

print(DIV)
print("  TeleCRM Sync Deep Probe")
print(DIV)
print(f"Token  : {TOKEN[:20]}...:{TOKEN.split(':')[-1][:8]}...")
print(f"EID    : {EID}")
print()

AUTH_HDR = {"Authorization": TOKEN, "Content-Type": "application/json"}


async def test(client, method, path, label, body=None, params=None):
    url = BASE + path
    try:
        if method == "GET":
            r = await client.get(url, headers=AUTH_HDR, params=params or {})
        else:
            r = await client.request(method, url, headers=AUTH_HDR, json=body or {}, params=params or {})

        try:
            body_text = r.json()
            body_str = json.dumps(body_text)[:600]
        except Exception:
            body_str = r.text[:600]

        tag = "[OK] " if r.status_code == 200 else f"[{r.status_code}]"
        print(f"{tag}  {method:6s}  {path:<35s}  {label}")
        if r.status_code != 404:
            print(f"         Body: {body_str}")
            print()
        return r.status_code, body_str
    except Exception as e:
        print(f"[ERR]  {method}  {path}  {label}  err={e}")
        return None, str(e)


async def main():
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:

        # ── SECTION 1: Confirm token works at all ──────────────────────────
        print(DIV)
        print("  SECTION 1: Confirm token is valid (push test)")
        print(DIV)

        # Test autoupdatelead with minimal valid body
        await test(client, "POST", "/autoupdatelead",
                   "min valid body - phone only",
                   body={"fields": {"name": "Test Lead", "phone": "919999999999"}})

        await test(client, "POST", "/autoupdatelead",
                   "fields + phoneNumber",
                   body={"phoneNumber": "919999999999", "fields": {"name": "Test Lead"}})

        # ── SECTION 2: Try GET /lead/sync with many param variants ─────────
        print(DIV)
        print("  SECTION 2: GET /lead/sync - all param variants")
        print(DIV)

        sync_param_variants = [
            ("no params", {}),
            ("limit only", {"limit": 5}),
            ("page+limit", {"page": 1, "limit": 5}),
            ("pageSize", {"pageSize": 5}),
            ("size", {"size": 5}),
            ("count", {"count": 5}),
            ("perPage", {"perPage": 5}),
            ("offset+limit", {"offset": 0, "limit": 5}),
            ("skip+limit", {"skip": 0, "limit": 5}),
            ("sort desc", {"limit": 5, "sort": "-createdAt"}),
            ("sort asc", {"limit": 5, "sort": "createdAt"}),
            ("status filter", {"limit": 5, "status": "new"}),
            ("since timestamp", {"limit": 5, "since": "2020-01-01T00:00:00Z"}),
            ("fromDate", {"limit": 5, "fromDate": "2020-01-01"}),
            ("startDate", {"limit": 5, "startDate": "2020-01-01"}),
            ("action=list", {"action": "list", "limit": 5}),
            ("type=pull", {"type": "pull", "limit": 5}),
        ]

        for label, params in sync_param_variants:
            await test(client, "GET", "/lead/sync", label, params=params)

        # ── SECTION 3: POST /lead with "read" action bodies ────────────────
        print(DIV)
        print("  SECTION 3: POST /lead - read/list action bodies")
        print(DIV)

        post_bodies = [
            ("list action", {"action": "list", "limit": 5}),
            ("get action", {"action": "get", "limit": 5}),
            ("search action", {"action": "search", "limit": 5}),
            ("fetch action", {"action": "fetch", "limit": 5}),
            ("page+limit", {"page": 1, "limit": 5}),
            ("empty", {}),
            ("type list", {"type": "list"}),
            ("query empty", {"query": {}, "limit": 5}),
            ("filter empty", {"filter": {}, "limit": 5}),
            ("filters empty", {"filters": {}, "limit": 5}),
            ("search empty query", {"search": ""}),
        ]

        for label, body in post_bodies:
            await test(client, "POST", "/lead", label, body=body)

        # ── SECTION 4: POST /lead/search with alternative bodies ───────────
        # NOTE: This returns 404 normally, but let's try with proper TeleCRM query format
        print(DIV)
        print("  SECTION 4: POST /lead/search - TeleCRM query format")
        print(DIV)

        search_bodies = [
            ("TeleCRM Mongo query", {
                "query": {"createdAt": {"$gte": "2020-01-01T00:00:00Z"}},
                "limit": 5
            }),
            ("fields projection", {"fields": ["name", "phone", "email"], "limit": 5}),
            ("populated body", {
                "page": 1,
                "limit": 5,
                "sort": {"createdAt": -1},
                "search": ""
            }),
            ("sort object", {"sort": {"createdAt": -1}, "limit": 5}),
        ]

        for label, body in search_bodies:
            await test(client, "POST", "/lead/search", label, body=body)

        # ── SECTION 5: Try undocumented paths ─────────────────────────────
        print(DIV)
        print("  SECTION 5: Undocumented endpoint paths")
        print(DIV)

        extra_paths = [
            ("GET", "/lead/fetch", "GET /lead/fetch", {}),
            ("GET", "/lead/get", "GET /lead/get", {}),
            ("GET", "/lead/export", "GET /lead/export", {}),
            ("GET", "/lead/bulk", "GET /lead/bulk", {}),
            ("GET", "/lead/data", "GET /lead/data", {}),
            ("POST", "/lead/fetch", "POST /lead/fetch", {"limit": 5}),
            ("POST", "/lead/get", "POST /lead/get", {"limit": 5}),
            ("GET", "/sync/lead", "GET /sync/lead", {}),
            ("GET", "/sync/leads", "GET /sync/leads", {}),
            ("POST", "/sync/lead", "POST /sync/lead", {"limit": 5}),
            ("GET", "/pull/lead", "GET /pull/lead", {}),
            ("GET", "/report/lead", "GET /report/lead", {}),
            ("GET", "/analytics/lead", "GET /analytics/lead", {}),
        ]

        for method, path, label, body in extra_paths:
            if method == "GET":
                await test(client, "GET", path, label, params={"limit": 5})
            else:
                await test(client, "POST", path, label, body=body)

        # ── SECTION 6: Try with different enterprise URL prefix ────────────
        print(DIV)
        print("  SECTION 6: Alternative base URL patterns")
        print(DIV)

        alt_urls = [
            f"https://app.telecrm.in/api/b1/sync/{EID}/lead",
            f"https://app.telecrm.in/api/b1/sync/{EID}/leads",
            f"https://app.telecrm.in/sync/api/b1/enterprise/{EID}/lead",
            f"https://app.telecrm.in/api/b1/enterprise/{EID}/sync/leads",
            f"https://app.telecrm.in/api/b1/enterprise/{EID}/data/lead",
        ]

        for url in alt_urls:
            try:
                r = await client.get(url, headers=AUTH_HDR, params={"limit": 5})
                tag = "[OK]" if r.status_code == 200 else f"[{r.status_code}]"
                body_str = r.text[:200]
                print(f"{tag}  GET  {url}")
                if r.status_code != 404:
                    print(f"       Body: {body_str}")
                    print()
            except Exception as e:
                print(f"[ERR]  {url}  err={e}")

    print()
    print(DIV)
    print("  PROBE COMPLETE")
    print(DIV)
    print()
    print("INTERPRETATION GUIDE:")
    print("  [200] = Working endpoint found!")
    print("  [400] Insufficient Information = Token works, wrong body format")
    print("  [400] Bad Request = Token works, but data invalid")
    print("  [403] NOT_AUTHORIZED = Token recognized but no permission")
    print("  [401] Unauthorized = Wrong auth scheme (Bearer expected)")
    print("  [404] = Endpoint doesn't exist")
    print()
    print("If autoupdatelead returned 400 (not 403) -> token IS valid for writes.")
    print("If all GET lead endpoints return 403 -> token lacks READ permission.")
    print("Action: Generate a SYNC TOKEN from TeleCRM > Settings > API.")


asyncio.run(main())
