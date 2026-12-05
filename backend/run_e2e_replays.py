import asyncio
import os
import sys
import codecs
sys.stdout.reconfigure(encoding='utf-8')

from dotenv import load_dotenv
load_dotenv('backend/.env', override=True)

from app.services.ai_gateway import AIGateway
from app.database import SessionLocal
from app import crud, schemas, models

async def run_e2e_replays():
    db = SessionLocal()
    phone = '+919988776655'
    lead = db.query(models.Lead).filter(models.Lead.phone.in_([phone, '919988776655'])).first()
    if not lead:
        lead = crud.create_lead(db, schemas.LeadCreate(lead_id='lead_val_9999', phone=phone, name='Test Validation Lead'))
    
    lead.conversation_state = 'NEW'
    lead.funnel_stage = 'DISCOVERY'
    lead.dialogue_phase = None
    lead.memory_v2 = {}
    db.commit()
    
    print('========================================================================')
    print('RUNNING END-TO-END VALIDATION REPLAYS')
    print('========================================================================')

    # Query 1: Explain me about your curriculum
    print('\n[TEST 1] Query: Explain me about your curriculum')
    res1 = await AIGateway.process_message(db, lead, 'Explain me about your curriculum', message_id=None, request_id='req_test_1')
    print('Response 1:\n' + (res1.response if res1 else 'None'))
    db.refresh(lead)
    print(f'Lead State after Query 1: funnel_stage={lead.funnel_stage} | dialogue_phase={lead.dialogue_phase}')

    # Query 1b: Reply 'yes' (progresses Phase 1 -> Phase 2)
    print('\n[TEST 1b] Reply: yes (Phase 1 -> Phase 2 progression)')
    res1b = await AIGateway.process_message(db, lead, 'yes', message_id=None, request_id='req_test_1b')
    print('Response 1b:\n' + (res1b.response if res1b else 'None'))
    db.refresh(lead)
    print(f'Lead State after 1st yes: funnel_stage={lead.funnel_stage} | dialogue_phase={lead.dialogue_phase}')

    # Query 1c: Reply 'yes' (progresses Phase 2 -> Phase 3)
    print('\n[TEST 1c] Reply: yes (Phase 2 -> Phase 3 progression)')
    res1c = await AIGateway.process_message(db, lead, 'yes', message_id=None, request_id='req_test_1c')
    print('Response 1c:\n' + (res1c.response if res1c else 'None'))
    db.refresh(lead)
    print(f'Lead State after 2nd yes: funnel_stage={lead.funnel_stage} | dialogue_phase={lead.dialogue_phase}')

    # Query 2: Explain me about generative ai program
    print('\n[TEST 2] Query: Explain me about generative ai program')
    res2 = await AIGateway.process_message(db, lead, 'Explain me about generative ai program', message_id=None, request_id='req_test_2')
    print('Response 2:\n' + (res2.response if res2 else 'None'))

    # Query 3: Can Ai help with medical data analysis
    print('\n[TEST 3] Query: Can Ai help with medical data analysis')
    res3 = await AIGateway.process_message(db, lead, 'Can Ai help with medical data analysis', message_id=None, request_id='req_test_3')
    print('Response 3:\n' + (res3.response if res3 else 'None'))

    db.close()
    print('\n========================================================================')
    print('ALL E2E REPLAYS COMPLETED SUCCESSFULLY')
    print('========================================================================')

if __name__ == '__main__':
    asyncio.run(run_e2e_replays())