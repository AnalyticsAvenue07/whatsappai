"""Test the two critical fixes."""
import sys, os

sys.path.insert(0, ".")

from app.services.telecrm_service import TeleCRMService

svc = TeleCRMService()

# ── Test 1: eventName field resolution ───────────────────────────────────────
print("=" * 60)
print("TEST 1: normalise_payload with TeleCRM 'eventName' field")
payload = {
    "eventName": "lead_created",
    "data": {
        "_id": "test_lead_001",
        "name": "Deepak Raj",
        "phone": "9840809548",
        "email": "deepak@test.com",
        "status": "Fresh Lead",
    }
}
lead = svc.normalise_payload(payload)
if lead:
    r1 = lead.event_type == "lead_created"
    print(f"  event_type={lead.event_type!r}  {'PASS' if r1 else 'FAIL'}")
    print(f"  name={lead.name!r}  phone={lead.phone!r}  email={lead.email!r}")
else:
    print("  FAIL: returned None")

# ── Test 2: Token auth ───────────────────────────────────────────────────────
print()
print("=" * 60)
print("TEST 2: Flexible token matching")
from app.config import settings
stored = settings.TELECRM_ACCESS_TOKEN
prefix = stored.split(":")[0]

r_full   = svc.validate_webhook_token({"x-telecrm-token": stored})
r_prefix = svc.validate_webhook_token({"x-telecrm-token": prefix})
r_wrong  = svc.validate_webhook_token({"x-telecrm-token": "bad-token"})

print(f"  Full token match : {'PASS' if r_full else 'FAIL'}")
print(f"  Prefix match     : {'PASS' if r_prefix else 'FAIL'}")
print(f"  Wrong token      : {'CORRECTLY REJECTED' if not r_wrong else 'FAIL - accepted bad token'}")

print()
print("Done.")
