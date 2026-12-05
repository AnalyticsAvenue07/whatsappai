"""
run_catchup_campaign.py — EC2 Operator CLI Runner for Catch-Up Campaign.

Usage:
  # 1. Non-mutating Dry Run (Evaluation & Preview)
  python backend/scripts/run_catchup_campaign.py --dry-run

  # 2. Dry Run with limit
  python backend/scripts/run_catchup_campaign.py --dry-run --limit 20

  # 3. Dry Run with JSON output
  python backend/scripts/run_catchup_campaign.py --dry-run --json

  # 4. Controlled Execution (Requires confirm flag and CATCHUP_CAMPAIGN_ENABLED=true)
  python backend/scripts/run_catchup_campaign.py --execute --batch-size 10 --confirm
"""

import argparse
import json
import logging
import os
import sys
from pathlib import Path

# Add backend directory to sys.path
backend_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(backend_dir))

from app.config import settings
from app.database import SessionLocal
from app.services.catchup_campaign_service import (
    CAMPAIGN_START_DATE_IST,
    DEFAULT_CAMPAIGN_ID,
    CatchupCampaignService,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("catchup_runner")


def print_dry_run_summary(summary):
    print("\n" + "=" * 90)
    print(" CATCH-UP CAMPAIGN DRY RUN EVALUATION REPORT")
    print("=" * 90)
    print(f" Campaign Identifier : {summary.campaign_id}")
    print(f" Canonical Start (IST): {summary.start_date_ist}")
    print(f" Execution Cutoff(IST): {summary.end_date_ist}")
    print(f" Total Leads Evaluated: {summary.total_leads_in_range}")
    print(f" WhatsApp Eligible    : {summary.eligible_whatsapp_count}")
    print(f" Email Eligible       : {summary.eligible_email_count}")
    print(f" Both Eligible        : {summary.both_channels_eligible_count}")
    print(f" Excluded Leads       : {summary.excluded_leads_count}")
    print(f" Duplicates Prevented : {summary.duplicates_prevented_count}")
    print(f" Flagged Manual Review: {summary.manual_review_count}")
    print("-" * 90)

    print("\n Pipeline Status Distribution:")
    for status_name, cnt in sorted(summary.status_breakdown.items(), key=lambda x: x[1], reverse=True):
        print(f"   • {status_name:<25}: {cnt:>4} leads")

    if summary.exclusion_reasons_breakdown:
        print("\n Exclusion Reasons Breakdown:")
        for reason, cnt in sorted(summary.exclusion_reasons_breakdown.items(), key=lambda x: x[1], reverse=True):
            print(f"   • {reason:<55}: {cnt:>4}")

    print("\n" + "-" * 90)
    print(" LEAD-BY-LEAD EVALUATION DETAILS (Sample / Top Leads)")
    print("-" * 90)
    header = f"{'ID':<6} {'Name':<20} {'Status':<18} {'WA Elig':<10} {'Email Elig':<10} {'Action':<16} {'Notes / Exclusions'}"
    print(header)
    print("-" * 90)

    for l in summary.leads[:50]:  # Show top 50 in console table
        wa_txt = "YES" if l.whatsapp_eligibility.eligible else "NO"
        em_txt = "YES" if l.email_eligibility.eligible else "NO"
        excl_note = "; ".join(l.exclusion_reasons) if l.exclusion_reasons else "Ready for dispatch"
        print(f"{l.lead_id:<6} {l.name[:18]:<20} {l.normalized_status[:16]:<18} {wa_txt:<10} {em_txt:<10} {l.overall_action:<16} {excl_note[:60]}")

    if len(summary.leads) > 50:
        print(f"\n... and {len(summary.leads) - 50} more leads.")

    print("\n" + "=" * 90)
    print(" PREVIEW OF APPROVED TEMPLATE DISPATCH")
    print("=" * 90)
    sample_wa = [l for l in summary.leads if l.whatsapp_eligibility.eligible][:3]
    if sample_wa:
        print("\n WhatsApp Template Preview Sample:")
        for idx, s in enumerate(sample_wa, 1):
            print(f"   [{idx}] Lead #{s.lead_id} ({s.name}) -> {s.whatsapp_eligibility.preview}")
    else:
        print("\n No eligible WhatsApp recipients in sample.")

    sample_em = [l for l in summary.leads if l.email_eligibility.eligible][:3]
    if sample_em:
        print("\n Email Template Preview Sample:")
        for idx, s in enumerate(sample_em, 1):
            print(f"   [{idx}] Lead #{s.lead_id} ({s.name}) -> {s.email_eligibility.preview}")
    else:
        print("\n No eligible Email recipients in sample.")

    print("\n" + "=" * 90)
    print(" DRY RUN COMPLETE — Zero database records or customer queues mutated.")
    print("=" * 90 + "\n")


def print_recovery_audit_summary(audit: dict):
    print("\n" + "=" * 90)
    print(" CATCH-UP CAMPAIGN QUEUE RECOVERY AUDIT (READ-ONLY)")
    print("=" * 90)
    print(f" Total Queued Events in DB : {audit.get('total_queued_events', 0)}")
    print(f" Eligible for Recovery     : {audit.get('eligible_total_count', 0)}")
    print(f"   • WhatsApp Events       : {audit.get('eligible_whatsapp_count', 0)}")
    print(f"   • Email Events          : {audit.get('eligible_email_count', 0)}")
    print(f" Excluded / Non-Eligible   : {audit.get('excluded_count', 0)}")
    print("-" * 90)

    wa_ids = audit.get('eligible_whatsapp_event_ids', [])
    em_ids = audit.get('eligible_email_event_ids', [])
    if wa_ids:
        print(f"\n Eligible WhatsApp Event IDs ({len(wa_ids)}): {wa_ids[:50]}")
    if em_ids:
        print(f" Eligible Email Event IDs ({len(em_ids)}): {em_ids[:50]}")

    excl_breakdown = audit.get('exclusion_breakdown', {})
    if excl_breakdown:
        print("\n Exclusion Reasons Breakdown:")
        for r, cnt in sorted(excl_breakdown.items(), key=lambda x: x[1], reverse=True):
            print(f"   • {r:<50}: {cnt:>4}")

    excl_details = audit.get('excluded_details', [])
    if excl_details:
        print("\n Excluded Event Samples (Top 10):")
        for d in excl_details[:10]:
            print(f"   • Event #{d.get('event_id')} | Lead #{d.get('lead_id')} ({d.get('lead_name')}) | {d.get('channel')} | {d.get('reasons')}")

    print("\n" + "=" * 90)
    print(" RECOVERY AUDIT COMPLETE — Read-only. Zero messages sent, zero DB mutations.")
    print("=" * 90 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Catch-Up Campaign Runner for Analytics Avenue CRM")
    parser.add_argument("--dry-run", action="store_true", help="Run non-mutating evaluation and report")
    parser.add_argument("--recovery-audit", action="store_true", help="Run read-only audit of queued catch-up events in DB")
    parser.add_argument("--execute", action="store_true", help="Execute controlled catch-up batch dispatch")
    parser.add_argument("--recover", action="store_true", help="Recover queued catch-up tasks from DB into backend queue")
    parser.add_argument("--confirm", action="store_true", help="Required confirmation flag for --execute or --recover")
    parser.add_argument("--batch-size", type=int, default=10, help="Number of leads to dispatch per run (default: 10)")
    parser.add_argument("--campaign-id", type=str, default=DEFAULT_CAMPAIGN_ID, help="Campaign identifier")
    parser.add_argument("--limit", type=int, default=None, help="Cap evaluation population")
    parser.add_argument("--json", action="store_true", help="Print raw JSON report")

    args = parser.parse_args()

    if not args.dry_run and not args.execute and not args.recovery_audit and not args.recover:
        parser.print_help()
        sys.exit(1)

    db = SessionLocal()
    try:
        if args.recovery_audit:
            logger.info(f"Running read-only recovery audit (campaign_id={args.campaign_id})...")
            audit_result = CatchupCampaignService.audit_recovery(db, campaign_id=args.campaign_id)
            if args.json:
                print(json.dumps(audit_result, indent=2))
            else:
                print_recovery_audit_summary(audit_result)

        elif args.dry_run:
            logger.info(f"Running non-mutating catch-up dry run (campaign_id={args.campaign_id})...")
            summary = CatchupCampaignService.run_dry_run(db, campaign_id=args.campaign_id, limit=args.limit)
            if args.json:
                print(json.dumps(summary.to_dict(), indent=2))
            else:
                print_dry_run_summary(summary)

        elif args.recover:
            if not args.confirm:
                print("\n[ERROR] Recovery aborted: --confirm flag is strictly required.")
                print("Command must be: python backend/scripts/run_catchup_campaign.py --recover --batch-size <N> --confirm\n")
                sys.exit(1)

            if not settings.CATCHUP_CAMPAIGN_ENABLED:
                print("\n[ERROR] Recovery blocked: CATCHUP_CAMPAIGN_ENABLED is false in configuration.\n")
                sys.exit(1)

            from app.services.outbound_queue import get_outbound_queue
            outbound_q = get_outbound_queue()
            print(f"\nInitiating recovery of up to {args.batch_size} queued catch-up tasks from DB...")
            rec_result = CatchupCampaignService.recover_queued_events(
                db=db,
                outbound_q=outbound_q,
                campaign_id=args.campaign_id,
                limit=args.batch_size,
            )
            print("\n Recovery Result:")
            print(f"   Status          : {rec_result.get('status')}")
            print(f"   Total Recovered : {rec_result.get('recovered_count')}")
            print(f"   WhatsApp Tasks  : {rec_result.get('recovered_wa')}")
            print(f"   Email Tasks     : {rec_result.get('recovered_em')}")
            print(f"   Skipped Tasks   : {rec_result.get('skipped_count')}")
            print(f"   Recovered IDs   : {rec_result.get('recovered_event_ids')}\n")

        elif args.execute:
            if not args.confirm:
                print("\n[ERROR] Execution aborted: --confirm flag is strictly required to execute catchup dispatch.")
                print("Command must be: python backend/scripts/run_catchup_campaign.py --execute --batch-size <N> --confirm\n")
                sys.exit(1)

            if not settings.CATCHUP_CAMPAIGN_ENABLED:
                print("\n[ERROR] Execution blocked: CATCHUP_CAMPAIGN_ENABLED is false in configuration.")
                print("To authorize catch-up campaign dispatch:")
                print("  1. Ensure OUTBOUND_AUTOMATION_ENABLED remains 'false'.")
                print("  2. Set CATCHUP_CAMPAIGN_ENABLED=true in the environment.")
                print("  3. Re-run this command.\n")
                sys.exit(1)

            print("\n" + "=" * 90)
            print(f" INITIATING CONTROLLED CATCH-UP DISPATCH (batch_size={args.batch_size})")
            print("=" * 90)
            logger.info(f"Starting batch dispatch: campaign_id={args.campaign_id}, batch_size={args.batch_size}")

            result = CatchupCampaignService.execute_campaign(
                db=db,
                campaign_id=args.campaign_id,
                batch_size=args.batch_size,
                confirm=args.confirm,
            )

            print("\n Execution Result:")
            print(f"   Status            : {result.get('status')}")
            print(f"   Campaign ID       : {result.get('campaign_id')}")
            print(f"   Leads Processed   : {result.get('leads_processed')}")
            print(f"   WhatsApp Enqueued : {result.get('whatsapp_enqueued')}")
            print(f"   Email Enqueued    : {result.get('email_enqueued')}")
            print(f"   Skipped Leads     : {result.get('skipped_leads')}")

            if result.get("execution_records"):
                print("\n Enqueued Records:")
                for rec in result["execution_records"]:
                    print(f"   • Lead #{rec['lead_id']} ({rec['name']}) [{rec['status']}] -> Channels: {rec['enqueued_channels']}")

            print("\n" + "=" * 90)
            print(" BATCH EXECUTION FINISHED CLEANLY")
            print(" Outbound workers will pace delivery per configured intervals.")
            print("=" * 90 + "\n")

    finally:
        db.close()


if __name__ == "__main__":
    main()
