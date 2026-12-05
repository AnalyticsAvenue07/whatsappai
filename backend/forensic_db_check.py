"""
Forensic DB check — run from backend/ with: venv\Scripts\python forensic_db_check.py
"""
import os
import sys
from dotenv import load_dotenv

load_dotenv(".env")

import psycopg2

db_url = os.getenv("DATABASE_URL", "postgresql://postgres:9025279547@localhost:5433/crm_whatsapp_db")
print(f"Connecting to: {db_url[:60]}...")

try:
    conn = psycopg2.connect(db_url)
    cur = conn.cursor()

    # Tables
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
    tables = [t[0] for t in cur.fetchall()]
    print("\n=== TABLES ===")
    for t in tables:
        print(f"  {t}")

    # Leads columns
    cur.execute(
        "SELECT column_name, data_type, column_default FROM information_schema.columns "
        "WHERE table_name='leads' ORDER BY ordinal_position"
    )
    cols = cur.fetchall()
    print("\n=== LEADS COLUMNS ===")
    for c in cols:
        print(f"  {c[0]:30s}  {c[1]:20s}  default={c[2]}")

    # Recent leads
    try:
        cur.execute(
            "SELECT id, lead_id, name, phone, email, status, "
            "welcome_email_sent, welcome_whatsapp_sent, notification_sent, created_at "
            "FROM leads ORDER BY created_at DESC LIMIT 5"
        )
        rows = cur.fetchall()
        print("\n=== RECENT LEADS ===")
        for r in rows:
            print(f"  id={r[0]}  lead_id={str(r[1])[:24] if r[1] else None}  name={r[2]}  phone={r[3]}  email={r[4]}  status={r[5]}  welcome_email={r[6]}  welcome_wa={r[7]}  notif={r[8]}")
    except Exception as e:
        print(f"  [LEADS QUERY ERROR]: {e}")

    # Counts
    for tbl in ["leads", "conversations", "notifications"]:
        if tbl in tables:
            cur.execute(f"SELECT COUNT(*) FROM {tbl}")
            print(f"\nTOTAL {tbl.upper()}: {cur.fetchone()[0]}")

    # Check for communication_events table
    has_comm = "communication_events" in tables
    print(f"\ncommunication_events TABLE EXISTS: {has_comm}")

    # Recent notifications
    if "notifications" in tables:
        cur.execute("SELECT id, type, title, sent_to_whatsapp, created_at FROM notifications ORDER BY created_at DESC LIMIT 5")
        rows = cur.fetchall()
        print("\n=== RECENT NOTIFICATIONS ===")
        for r in rows:
            print(f"  id={r[0]}  type={r[1]}  title={r[2]}  sent_wa={r[3]}  created={r[4]}")

    cur.close()
    conn.close()
    print("\nDB CHECK DONE.")

except Exception as e:
    print(f"ERROR: {e}")
    sys.exit(1)
