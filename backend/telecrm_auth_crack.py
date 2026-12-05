"""
telecrm_auth_crack.py
=====================
Targeted deep-test: crack the correct auth header for TeleCRM endpoints.

Key findings from Phase 3:
- GET /lead/search, /lead/list, /lead/all, /lead/sync -> 403 NOT_AUTHORIZED with raw-token
- POST /lead/search -> 403 NOT_AUTHORIZED with raw-token
- Bearer header -> 401 Unauthorized
- Endpoints ARE real (not 404) — auth format is wrong.

Strategy:
1. Try every auth header permutation on the known-real endpoints
2. Try the token with different formats (with/without prefix, split parts, etc.)
3. Check if there is a different token type needed (sync vs webhook token)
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

ACCESS_TOKEN  = os.getenv("TELECRM_ACCESS_TOKEN", "").strip()
ENTERPRISE_ID = os.getenv("TELECRM_ENTERPRISE_ID", "").strip()
EID = ENTERPRISE_ID

DIVIDER = "=" * 70

print(DIVIDER)
print("  TeleCRM Auth Crack — Deep Test")
print(DIVIDER)
print(f"Token    : {ACCESS_TOKEN!r}")
print(f"EnterID  : {EID!r}")
print()

# Parse token parts
parts = ACCESS_TOKEN.split(":")
part1 = parts[0] if len(parts) > 0 else ""
part2 = parts[1] if len(parts) > 1 else ""
print(f"Part1 (len={len(part1)}): {part1}")
print(f"Part2 (len={len(part2)}): {part2}")
print()

# NOTE: Part1 is 49 chars — probably a UUID (36) + unix timestamp appended
# cf7b2c87-fd80-41e2-87ef-75100bd6b8a6  1772020600706
# Let's extract just the UUID portion
part1_uuid = part1[:36]  # First 36 chars
part1_ts   = part1[36:]  # Remaining (timestamp?)
print(f"Part1 UUID-only (36): {part1_uuid}")
print(f"Part1 suffix (ts?):   {part1_ts}")
print()

# Build all token permutations to try
TOKEN_VARIANTS = {
    "full-token-raw":           ACCESS_TOKEN,
    "part1-only":               part1,
    "part2-only":               part2,
    "part1-uuid-only":          part1_uuid,
    "part1-uuid:part2":         f"{part1_uuid}:{part2}",
    "part2:part1":              f"{part2}:{part1}",
    "part1:part2-reversed":     f"{part2}:{part1_uuid}",
}

# Auth header formats to try for each token variant
def make_auth_headers(token):
    return {
        f"Authorization: {token}":               {"Authorization": token},
        f"Authorization: Bearer {token[:20]}...": {"Authorization": f"Bearer {token}"},
        f"x-access-token: {token[:20]}...":       {"x-access-token": token},
        f"x-auth-token: {token[:20]}...":         {"x-auth-token": token},
        f"x-api-key: {token[:20]}...":            {"x-api-key": token},
        f"Authorization: Token {token[:20]}...":  {"Authorization": f"Token {token}"},
        f"apikey: {token[:20]}...":               {"apikey": token},
        f"token: {token[:20]}...":                {"token": token},
    }

# Endpoints that are known to exist (not 404)
REAL_ENDPOINTS = [
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/search"),
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/list"),
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/all"),
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/sync"),
    ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/search"),
    ("POST", f"https://app.telecrm.in/api/b1/enterprise/{EID}/lead/list"),
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads"),
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/list"),
    ("GET",  f"https://app.telecrm.in/api/b1/enterprise/{EID}/leads/search"),
]

GET_PARAMS   = {"limit": 5, "page": 1}
POST_PAYLOAD = {"page": 1, "limit": 5}

results_all = []

async def test_combo(client, method, url, header_label, headers, token_label):
    all_headers = {"Content-Type": "application/json", **headers}
    try:
        if method == "GET":
            r = await client.get(url, headers=all_headers, params=GET_PARAMS)
        else:
            r = await client.post(url, headers=all_headers, json=POST_PAYLOAD)

        endpoint_short = url.split(f"{EID}/")[-1]
        body = r.text[:300]
        tag = "[OK]" if r.status_code == 200 else f"[{r.status_code}]"

        print(f"{tag}  {method:4s}  /{endpoint_short:<25s}  token={token_label:<22s}  hdr={header_label}")
        if r.status_code not in (404, 403, 401) or r.status_code == 200:
            print(f"       Body: {body}")

        rec = {
            "status": r.status_code,
            "method": method,
            "url": url,
            "token_variant": token_label,
            "auth_header": header_label,
            "body": body,
        }
        results_all.append(rec)
        return rec

    except Exception as e:
        print(f"[ERR]  {method:4s}  {url}  err={e}")
        return None


async def main():
    print("\nStarting auth crack — testing all token variants x header formats x endpoints\n")

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for token_label, token_value in TOKEN_VARIANTS.items():
            auth_options = make_auth_headers(token_value)
            for header_label, headers in auth_options.items():
                for method, url in REAL_ENDPOINTS:
                    rec = await test_combo(client, method, url, header_label, headers, token_label)
                    if rec and rec["status"] == 200:
                        print("\n" + DIVIDER)
                        print("  *** SUCCESS: HTTP 200 FOUND! ***")
                        print(DIVIDER)
                        print(f"  Method       : {rec['method']}")
                        print(f"  URL          : {rec['url']}")
                        print(f"  Token variant: {rec['token_variant']}")
                        print(f"  Auth header  : {rec['auth_header']}")
                        print(f"  Body preview : {rec['body'][:500]}")
                        return  # Stop on first 200

    # Summary
    print("\n" + DIVIDER)
    print("  SUMMARY")
    print(DIVIDER)
    successful = [r for r in results_all if r and r["status"] == 200]
    auth_403   = [r for r in results_all if r and r["status"] == 403]
    auth_401   = [r for r in results_all if r and r["status"] == 401]

    print(f"HTTP 200 : {len(successful)}")
    print(f"HTTP 403 : {len(auth_403)}")
    print(f"HTTP 401 : {len(auth_401)}")
    print()

    if auth_403:
        print("=== Endpoints returning 403 NOT_AUTHORIZED (token format closest match) ===")
        seen = set()
        for r in auth_403:
            key = f"{r['url']}|{r['token_variant']}"
            if key not in seen:
                seen.add(key)
                print(f"  URL={r['url'].split(EID+'/')[-1]} | token={r['token_variant']} | hdr={r['auth_header']}")

    print()
    print("CONCLUSION: If still no 200, the SYNC TOKEN is wrong or this token")
    print("type is NOT authorized for reading/listing leads.")
    print()
    print("Action required:")
    print("  1. Log in to app.telecrm.in")
    print("  2. Go to Settings > API / Access Token")
    print("  3. Find the 'Sync' or 'Pull Leads' token specifically")
    print("  4. Verify the token is NOT expired")
    print()

    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_file = f"telecrm_auth_crack_{ts}.json"
    with open(out_file, "w") as f:
        json.dump([r for r in results_all if r], f, indent=2)
    print(f"Full results saved to: {out_file}")

asyncio.run(main())
