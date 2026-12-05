"""
FORENSIC WHATSAPP AUDIT — Step-by-step pipeline trace.
Tests the exact WhatsApp sequence:
  1. Hello
  2. Explain me what projects have you done?
  3. What is your organization?

Proves where the pipeline halts or drops execution.
"""
import os
import sys

# Ensure UTF-8 output on Windows
if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

# Adjust path to import app modules
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Configure structured logging to capture all details
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout
)
logger = logging.getLogger("forensic_audit")

# Override settings/env vars before imports
os.environ["TELECRM_ENABLED"] = "false" # Disable TeleCRM polling during audit

from app.database import SessionLocal
from app import crud, models, schemas
from app.config import settings
from app.services.message_handler import MessageHandler
from app.services.outbound_queue import get_outbound_queue, QueuePriority
from app.services.bridge_readiness import get_bridge_readiness_watcher
from app.services.whatsapp_service import WhatsAppService
from app.services.ai_gateway import AIGateway

# Mock WhatsAppService send methods to simulate bridge connectivity and capture output
class MockWhatsAppService(WhatsAppService):
    async def send_to_phone(self, phone: str, message: str, request_id: str = None) -> dict:
        logger.info(f"🟢 [MOCK_WHATSAPP_SEND] to={phone} | msg_preview={message[:60]!r} | request_id={request_id}")
        return {"status": "sent", "messageId": "mock_msg_123"}
        
    async def send_to_group_safe(self, group_name: str, message: str, message_type: Any, request_id: str = None) -> bool:
        logger.info(f"🟢 [MOCK_WHATSAPP_GROUP_SEND] group={group_name} | message_type={message_type} | request_id={request_id}")
        return True

async def run_audit():
    print("\n" + "="*80)
    print("  PRODUCTION-GRADE FORENSIC PIPELINE AUDIT")
    print("  CRM WhatsApp Integration — WhatsApp AI Pipeline")
    print("="*80 + "\n")

    # 1. Inspect Environment Directories
    from app.knowledge.knowledge_service import KNOWLEDGE_BASE_DIR, KNOWLEDGE_STORE_DIR
    print("--- 1. DIRECTORY AUDIT ---")
    print(f"KNOWLEDGE_BASE_DIR  : {KNOWLEDGE_BASE_DIR} (exists: {KNOWLEDGE_BASE_DIR.exists()})")
    print(f"KNOWLEDGE_STORE_DIR : {KNOWLEDGE_STORE_DIR} (exists: {KNOWLEDGE_STORE_DIR.exists()})")
    
    # Check if files exist in Knowledge Base
    if KNOWLEDGE_BASE_DIR.exists():
        for root, dirs, files in os.walk(KNOWLEDGE_BASE_DIR):
            for file in files:
                if file.lower().endswith(".pdf"):
                    print(f"  - Found PDF: {os.path.join(root, file)}")
    else:
        print("  [WARNING] Knowledge base directory does not exist at resolved path!")

    # Check if indices exist on disk
    if KNOWLEDGE_STORE_DIR.exists():
        print(f"Index directories found:")
        for entry in os.listdir(KNOWLEDGE_STORE_DIR):
            print(f"  - {entry}")
    else:
        print("  [WARNING] Knowledge store directory does not exist at resolved path!")

    # 2. Check KMS Initialization
    print("\n--- 2. KMS INITIALIZATION ---")
    from app.services.knowledge_base import get_knowledge_provider
    kp = get_knowledge_provider()
    
    if not getattr(kp, "initialized", False):
        print("KMS is initializing... Waiting up to 10 seconds...")
        for _ in range(20):
            await asyncio.sleep(0.5)
            if getattr(kp, "initialized", False):
                break
    
    print(f"KMS initialized status: {getattr(kp, 'initialized', False)}")
    if getattr(kp, "init_error", None):
        print(f"KMS Initialization error: {kp.init_error}")

    # Patch MessageHandler's whatsapp_service to use our Mock service
    mock_ws = MockWhatsAppService()
    MessageHandler.whatsapp_service = mock_ws
    
    # Resume outbound queue and mock bridge readiness to allow queue execution
    queue = get_outbound_queue()
    queue.resume()
    
    # Override bridge readiness check in worker
    watcher = get_bridge_readiness_watcher()
    watcher._ready = True
    
    # Start outbound queue worker
    await queue.start()

    # 3. Simulate Sequence of Messages
    # Phone number to test (clean and normalized)
    phone_number = "919999999999"
    
    # Clear existing database records for this phone number to have a clean trace
    db = SessionLocal()
    try:
        lead = crud.get_lead_by_phone(db, phone_number)
        if lead:
            print(f"\nCleaning database state for lead_id={lead.id} ({phone_number}) for clean audit trace...")
            db.query(models.Conversation).filter(models.Conversation.lead_id == lead.id).delete()
            db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).delete()
            db.query(models.Lead).filter(models.Lead.id == lead.id).delete()
            db.commit()
            print("Cleanup complete.")
    finally:
        db.close()

    sequence = [
        "Hello",
        "Explain me what projects have you done?",
        "What is your organization?"
    ]

    print("\n--- 3. EXECUTING SEQUENTIAL MESSAGE PIPELINE ---")
    
    for idx, msg in enumerate(sequence):
        req_id = f"audit_req_{idx+1}_{int(time.time())}"
        msg_id = f"audit_msg_{idx+1}_{int(time.time())}"
        
        print(f"\n{'*'*50}")
        print(f"STEP {idx+1}: Sending Message: {msg!r}")
        print(f"{'*'*50}")
        
        t_start = time.time()
        
        # Simulate webhook inbound POST logic
        await MessageHandler.process_incoming_message(
            from_number=f"whatsapp:{phone_number}",
            message=msg,
            is_group=False,
            phone=phone_number,
            message_id=msg_id,
            request_id=req_id
        )
        
        # Let's wait for queue and task processing
        print("Waiting for worker execution task...")
        # Since process_incoming_message creates a background task, let's wait up to 10 seconds for it to run
        for _ in range(50):
            await asyncio.sleep(0.2)
            # Check if there are items in outbound queue
            depth = queue.get_queue_depth()
            if depth > 0:
                print(f"Outbound queue depth: {depth}. Executing queued outbound tasks...")
                # Let's wait a bit more for worker loop to process outbound
                await asyncio.sleep(2.0)
                break
        
        # Verify db state for this step
        db = SessionLocal()
        try:
            lead = crud.get_lead_by_phone(db, phone_number)
            if lead:
                print("\n[DB STATE AFTER STEP]")
                print(f"  Lead ID            : {lead.id}")
                print(f"  Name               : {lead.name}")
                print(f"  State              : {lead.conversation_state}")
                print(f"  Welcome WA Sent    : {lead.welcome_whatsapp_sent}")
                print(f"  Awaiting Response  : {lead.awaiting_response}")
                
                # Check recent conversation logs
                convs = db.query(models.Conversation).filter(models.Conversation.lead_id == lead.id).order_by(models.Conversation.timestamp.desc()).all()
                print("  Recent Conversations:")
                for c in convs[:3]:
                    print(f"    - [{c.direction}] message={c.message!r}")
                    print(f"      response={c.response[:100]!r}...")
                
                # Check recent communication events
                events = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).order_by(models.CommunicationEvent.created_at.desc()).all()
                print("  Recent Outbound Queue Events:")
                for e in events[:3]:
                    print(f"    - channel={e.channel} type={e.message_type} status={e.delivery_status} msg_preview={e.message[:60]!r}")
        finally:
            db.close()
            
        print(f"Step {idx+1} execution completed. Elapsed: {time.time() - t_start:.2f}s")
        await asyncio.sleep(1.0) # sleep between steps

    # Stop queue worker
    await queue.stop()
    print("\n" + "="*80)
    print("  FORENSIC PIPELINE AUDIT COMPLETED")
    print("="*80 + "\n")

if __name__ == "__main__":
    asyncio.run(run_audit())
