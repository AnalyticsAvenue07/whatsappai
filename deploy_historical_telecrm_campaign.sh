#!/usr/bin/env bash
# ==============================================================================
# Safe Deployment & Dry-Run Verification Script for Historical TeleCRM Campaign
# Target Host: AWS EC2 (ubuntu@13.54.70.36) — Project Dir: ~/whatsappai
#
# Safety Guarantees:
#   - Never prints, logs, or overwrites .env secrets
#   - Never deletes Docker volumes or WhatsApp Baileys auth_info
#   - Never resets PostgreSQL database
#   - Keeps OUTBOUND_AUTOMATION_ENABLED=false, CATCHUP_CAMPAIGN_ENABLED=false,
#     and HISTORICAL_TELECRM_CAMPAIGN_ENABLED=false
#   - Does NOT start campaign execution automatically
# ==============================================================================
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$HOME/whatsappai}"
TS="$(date -u +%Y%m%d_%H%M%S)"
BACKUP_DIR="${PROJECT_DIR}/backups/historical_telecrm_deploy_${TS}"

cd "$PROJECT_DIR"

echo "=== [1/11] Inspecting Git status and current branch ==="
if [ -d ".git" ]; then
  git status --short
  git branch --show-current
else
  echo "INFO: .git directory not present in ${PROJECT_DIR}; continuing with file backup."
fi

echo "=== [2/11] Creating timestamped backup of changed files ==="
mkdir -p "$BACKUP_DIR/files"
FILES_TO_BACKUP=(
  "backend/app/config.py"
  "backend/app/models.py"
  "backend/app/database_migration.py"
  "backend/app/services/email_service.py"
  "backend/app/services/whatsapp_client.py"
  "backend/app/api/whatsapp_cloud.py"
  "backend/app/main.py"
)
for f in "${FILES_TO_BACKUP[@]}"; do
  if [ -f "$f" ]; then
    mkdir -p "$BACKUP_DIR/files/$(dirname "$f")"
    cp -a "$f" "$BACKUP_DIR/files/$f"
  fi
done
echo "Backup directory: $BACKUP_DIR"

echo "=== [3/11] Backing up PostgreSQL database (no secrets printed) ==="
DB_BACKUP_FILE="${BACKUP_DIR}/crm_postgres_${TS}.sql.gz"
# Load POSTGRES_USER and POSTGRES_DB safely from .env if present
POSTGRES_USER_VAL="crm_user"
POSTGRES_DB_VAL="crm_whatsapp_db"
if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  source <(grep -E '^(POSTGRES_USER|POSTGRES_DB)=' .env || true)
  set +a
  POSTGRES_USER_VAL="${POSTGRES_USER:-$POSTGRES_USER_VAL}"
  POSTGRES_DB_VAL="${POSTGRES_DB:-$POSTGRES_DB_VAL}"
fi
docker exec crm_postgres pg_dump -U "$POSTGRES_USER_VAL" -d "$POSTGRES_DB_VAL" | gzip > "$DB_BACKUP_FILE"
ls -lh "$DB_BACKUP_FILE"

echo "=== [4/11] Verifying .env safety switches (never overwritten) ==="
# Check flags inside backend/.env without printing secret values
python3 - <<'PY'
from pathlib import Path
env_path = Path("backend/.env")
if not env_path.exists():
    raise SystemExit("ERROR: backend/.env not found!")
kv = {}
for line in env_path.read_text(encoding="utf-8").splitlines():
    s = line.strip()
    if not s or s.startswith("#") or "=" not in s:
        continue
    k, v = s.split("=", 1)
    kv[k.strip()] = v.strip().strip('"').strip("'")

for flag in ("OUTBOUND_AUTOMATION_ENABLED", "CATCHUP_CAMPAIGN_ENABLED", "HISTORICAL_TELECRM_CAMPAIGN_ENABLED"):
    val = kv.get(flag, "false").lower()
    print(f"  {flag} = {val}")
    if val == "true":
        raise SystemExit(f"SAFETY ABORT: {flag} is true in backend/.env; expected false before deployment!")
PY

echo "=== [5/11] Building backend image only ==="
docker compose build backend

echo "=== [6/11] Restarting backend service only (preserving volumes & Baileys auth) ==="
docker compose up -d --no-deps backend

echo "=== [7/11] Waiting for crm_backend healthcheck ==="
for i in $(seq 1 30); do
  STATUS="$(docker inspect --format='{{.State.Health.Status}}' crm_backend 2>/dev/null || echo 'unknown')"
  echo "  attempt $i/30: crm_backend health=$STATUS"
  if [ "$STATUS" = "healthy" ]; then
    break
  fi
  sleep 5
done

echo "=== [8/11] Applying idempotent database migration ==="
docker compose exec -T backend python migrations/add_historical_telecrm_campaign.py

echo "=== [9/11] Checking backend, WhatsApp bridge, PostgreSQL, and frontend health ==="
docker compose exec -T backend curl -fsS http://localhost:8000/health | python3 -m json.tool
docker compose exec -T whatsapp-bridge curl -fsS http://localhost:3001/health | python3 -m json.tool
docker compose exec -T whatsapp-bridge curl -fsS http://localhost:3001/status | python3 -m json.tool
docker compose exec -T postgres pg_isready -U "$POSTGRES_USER_VAL" -d "$POSTGRES_DB_VAL"
curl -fsS -I http://localhost/ | head -n 5

echo "=== [10/11] Verifying runtime safety switches inside crm_backend ==="
docker compose exec -T backend python -c "
from app.config import settings
assert settings.OUTBOUND_AUTOMATION_ENABLED is False, 'OUTBOUND_AUTOMATION_ENABLED must be False'
assert settings.CATCHUP_CAMPAIGN_ENABLED is False, 'CATCHUP_CAMPAIGN_ENABLED must be False'
assert settings.HISTORICAL_TELECRM_CAMPAIGN_ENABLED is False, 'HISTORICAL_TELECRM_CAMPAIGN_ENABLED must be False'
print('SWITCHES_OK: OUTBOUND=False, CATCHUP=False, HISTORICAL_TELECRM=False')
"

echo "=== [11/11] Running authenticated dry-run and audit (no messages sent) ==="
# Resolve admin token inside backend container without printing it to stdout
ADMIN_HDR_TOKEN="$(docker compose exec -T backend python -c "
import os
from app.config import settings
a = (os.getenv('ADMIN_SECRET') or getattr(settings, 'ADMIN_SECRET', '') or '').strip()
if a and a != 'change-me-admin-secret':
    print(a)
else:
    s = (os.getenv('SECRET_KEY') or getattr(settings, 'SECRET_KEY', '') or '').strip()
    print(s if s and s != 'change-me-in-production' else '')
" | tr -d '\r\n')"

if [ -z "$ADMIN_HDR_TOKEN" ]; then
  echo "ERROR: Neither ADMIN_SECRET nor non-default SECRET_KEY is configured in backend/.env."
  exit 1
fi

DRY_RUN_OUT="${BACKUP_DIR}/dry_run_report_${TS}.json"
AUDIT_OUT="${BACKUP_DIR}/audit_report_${TS}.json"

curl -fsS -X POST "http://localhost/api/historical-telecrm-campaign/dry-run" \
  -H "Content-Type: application/json" \
  -H "X-Admin-Secret: ${ADMIN_HDR_TOKEN}" \
  -d '{"include_lead_details": true}' > "$DRY_RUN_OUT"

curl -fsS -X GET "http://localhost/api/historical-telecrm-campaign/audit" \
  -H "X-Admin-Secret: ${ADMIN_HDR_TOKEN}" > "$AUDIT_OUT"

python3 - "$DRY_RUN_OUT" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
summary = {k: v for k, v in data.items() if k not in ("candidates", "previews")}
print("DRY_RUN_SUMMARY:")
print(json.dumps(summary, indent=2))
print("\nPREVIEW_SUBJECT:", data.get("previews", {}).get("welcome_email", {}).get("subject"))
print("PREVIEW_WA_TEMPLATE:", data.get("previews", {}).get("whatsapp_template"))
PY

echo ""
echo "Dry-run JSON saved to: $DRY_RUN_OUT"
echo "Audit JSON saved to  : $AUDIT_OUT"
echo "Campaign remains PAUSED and HISTORICAL_TELECRM_CAMPAIGN_ENABLED=false."
echo "Review the dry-run output before authorizing campaign start."
