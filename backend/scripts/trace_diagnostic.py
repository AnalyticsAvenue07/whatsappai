import asyncio
import logging
import sys
import os
import time

# Reconfigure stdout/stderr to utf-8 to prevent cp1252 encoding errors on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Ensure backend on path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import SessionLocal, Base, engine
from app import crud, models, schemas
from app.services.ai_gateway import AIGateway
from app.services.message_handler import MessageHandler

# Configure logging to stdout
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
# Make app-related loggers log details to stdout as well
logging.getLogger("app").setLevel(logging.INFO)

logger = logging.getLogger("trace_diagnostic")

async def run_diagnostics():
    db = SessionLocal()
    try:
        # 1. Create or get test lead
        phone = "919025279547"
        lead = crud.get_lead_by_phone(db, phone)
        if not lead:
            logger.info("Creating a fresh test lead...")
            lead_create = schemas.LeadCreate(
                lead_id="test_diag_lead_123",
                name="Test Diagnostic Lead",
                phone=phone,
                email="test_diag@example.com",
                status="Fresh Lead",
                source="whatsapp",
                data={}
            )
            lead = crud.create_lead(db, lead_create)
            db.commit()
            db.refresh(lead)
        
        # Reset state for clean run
        lead.conversation_state = "ACTIVE_CONVERSATION"
        lead.welcome_whatsapp_sent = True
        lead.awaiting_response = False
        db.commit()
        db.refresh(lead)

        print("\n" + "="*80)
        print("DIAGNOSTIC TEST 1: Greeting message ('Hi')")
        print("="*80)
        
        request_id_1 = "diag_req_greeting"
        t0 = time.time()
        res1 = await AIGateway.process_message(
            db=db,
            lead=lead,
            message="Hi",
            message_id="msg_greet_123",
            request_id=request_id_1,
            channel="whatsapp"
        )
        print(f"Result 1 Response: {res1.response!r}")
        print(f"Result 1 Sentiment: {res1.sentiment}")
        print(f"Result 1 Time Taken: {time.time() - t0:.3f}s")
        
        print("\n" + "="*80)
        print("DIAGNOSTIC TEST 2: Complex project message")
        print("="*80)
        
        request_id_2 = "diag_req_projects"
        t0 = time.time()
        res2 = await AIGateway.process_message(
            db=db,
            lead=lead,
            message="Explain me what are all the projects you have done and need to know which project I will be doing after completion of course",
            message_id="msg_projects_123",
            request_id=request_id_2,
            channel="whatsapp"
        )
        print(f"Result 2 Response: {res2.response!r}")
        print(f"Result 2 Sentiment: {res2.sentiment}")
        print(f"Result 2 Time Taken: {time.time() - t0:.3f}s")
        
    except Exception as e:
        logger.error(f"Error in diagnostics: {e}", exc_info=True)
    finally:
        db.close()

if __name__ == "__main__":
    asyncio.run(run_diagnostics())
