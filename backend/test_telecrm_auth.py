"""
Quick diagnostic script to test TeleCRM API authentication.
Run: python test_telecrm_auth.py
"""
import asyncio
import httpx
import os
from dotenv import load_dotenv

load_dotenv()

ACCESS_TOKEN = os.getenv("TELECRM_ACCESS_TOKEN", "")
SEARCH_URL   = os.getenv("TELECRM_SEARCH_URL", "")

print("=" * 60)
print("TeleCRM Auth Diagnostic")
print("=" * 60)
print(f"SEARCH_URL   : {SEARCH_URL}")
print(f"ACCESS_TOKEN : {ACCESS_TOKEN}")
print()

# ---- Token sanity check -----------------------------------------------
# A valid TeleCRM token looks like two UUIDs joined by a colon:
# xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx:xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
parts = ACCESS_TOKEN.split(":")
print(f"Token parts  : {len(parts)}  (expected 2)")
for i, p in enumerate(parts):
    print(f"  Part {i+1}: '{p}'  (len={len(p)}, expected UUID=36 chars)")
print()

if len(parts) == 2 and len(parts[0]) == 36 and len(parts[1]) == 36:
    print("[OK]  Token FORMAT looks correct (two 36-char UUIDs separated by ':')")
else:
    print("[ERR] Token FORMAT is INVALID - re-copy it from TeleCRM dashboard")
    print("      Go to: TeleCRM > Settings > API > Access Token")
print()

# ---- Actual API test --------------------------------------------------
async def run_auth_test():
    headers_variants = [
        ("x-access-token only",    {"x-access-token": ACCESS_TOKEN, "Content-Type": "application/json"}),
        ("Authorization Bearer",   {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}),
        ("Both headers",           {"x-access-token": ACCESS_TOKEN, "Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}),
    ]

    async with httpx.AsyncClient(timeout=15.0) as client:
        for label, headers in headers_variants:
            print(f"Testing [{label}] ...")
            try:
                r = await client.get(
                    SEARCH_URL,
                    headers=headers,
                    params={"limit": 5, "sort": "-createdAt"}
                )
                print(f"  Status : {r.status_code}")
                print(f"  Body   : {r.text[:400]}")
                if r.status_code == 200:
                    print("  [OK] SUCCESS - this header combination works!")
                    break
                print()
            except Exception as e:
                print(f"  Error  : {e}")
            print()

asyncio.run(run_auth_test())
