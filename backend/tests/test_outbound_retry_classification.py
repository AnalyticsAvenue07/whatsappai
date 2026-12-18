import pytest
import asyncio
import httpx
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.database import Base
from app.services.outbound_queue import OutboundQueue
from app.services.whatsapp_client import (
    WhatsAppClient,
    SessionWindowClosedError,
    LeadOptedOutError,
    MetaRecipientNotAllowlistedError,
    MetaTemplateNotFoundError,
    MetaTemplateParamCountMismatchError,
)

TEST_DATABASE_URL = 'sqlite:///:memory:'
engine = create_engine(TEST_DATABASE_URL, connect_args={'check_same_thread': False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr('app.database.SessionLocal', TestingSessionLocal)
    monkeypatch.setattr('app.services.outbound_queue.SessionLocal', TestingSessionLocal)
    monkeypatch.setattr('app.services.whatsapp_client.SessionLocal', TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_programming_attribute_error_fails_immediately_no_retry(db):
    async def _run():
        queue = OutboundQueue()
        event = models.CommunicationEvent(
            lead_id=101,
            channel='whatsapp',
            message_type='AI_REPLY',
            delivery_status='QUEUED',
            recipient='919876543210',
        )
        db.add(event)
        db.commit()
        db.refresh(event)

        payload = {'phone': '919876543210', 'message': 'Test AI reply', 'lead_id': 101, 'event_id': event.id, 'message_type': 'AI_REPLY'}
        req_id = 'req_attr_err_01'
        task_key = f'key_{req_id}'

        with patch.object(queue, '_send_whatsapp', AsyncMock(side_effect=AttributeError("'WhatsAppClient' object has no attribute '_send_meta_text'"))) as mock_send, \
             patch('asyncio.sleep', AsyncMock()) as mock_sleep, \
             patch('app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound', return_value=(True, 'Passed')):
            
            await queue.run_task_with_retry('whatsapp', payload, req_id, task_key)
            assert mock_send.call_count == 1
            mock_sleep.assert_not_called()

            db.refresh(event)
            assert event.delivery_status == 'DEAD_LETTER'

    asyncio.run(_run())


def test_type_error_and_value_error_fail_immediately(db):
    async def _run():
        queue = OutboundQueue()
        event = models.CommunicationEvent(
            lead_id=102,
            channel='whatsapp',
            message_type='AI_REPLY',
            delivery_status='QUEUED',
            recipient='919876543210',
        )
        db.add(event)
        db.commit()
        db.refresh(event)

        payload = {'phone': '919876543210', 'message': 'Test schema error', 'lead_id': 102, 'event_id': event.id, 'message_type': 'AI_REPLY'}
        req_id = 'req_type_err_02'
        task_key = f'key_{req_id}'

        with patch.object(queue, '_send_whatsapp', AsyncMock(side_effect=TypeError('send_text() missing required argument'))) as mock_send, \
             patch('asyncio.sleep', AsyncMock()) as mock_sleep, \
             patch('app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound', return_value=(True, 'Passed')):
            
            await queue.run_task_with_retry('whatsapp', payload, req_id, task_key)
            assert mock_send.call_count == 1
            mock_sleep.assert_not_called()
            db.refresh(event)
            assert event.delivery_status == 'DEAD_LETTER'

    asyncio.run(_run())


def test_meta_permanent_template_mismatch_fails_immediately(db):
    async def _run():
        queue = OutboundQueue()
        event = models.CommunicationEvent(
            lead_id=103,
            channel='whatsapp',
            message_type='TEMPLATE',
            delivery_status='QUEUED',
            recipient='919876543210',
        )
        db.add(event)
        db.commit()
        db.refresh(event)

        payload = {'phone': '919876543210', 'template_name': 'aa_freshlead_welcome_v1', 'template_params': ['Only1'], 'lead_id': 103, 'event_id': event.id}
        req_id = 'req_param_err_03'
        task_key = f'key_{req_id}'

        err = MetaTemplateParamCountMismatchError(400, {'error': {'code': 132000, 'message': 'Param mismatch'}})
        with patch.object(queue, '_send_whatsapp', AsyncMock(side_effect=err)) as mock_send, \
             patch('asyncio.sleep', AsyncMock()) as mock_sleep, \
             patch('app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound', return_value=(True, 'Passed')):
            
            await queue.run_task_with_retry('whatsapp', payload, req_id, task_key)
            assert mock_send.call_count == 1
            mock_sleep.assert_not_called()
            db.refresh(event)
            assert event.delivery_status == 'DEAD_LETTER'

    asyncio.run(_run())


def test_retryable_network_connect_error_executes_retries(db):
    async def _run():
        queue = OutboundQueue()
        event = models.CommunicationEvent(
            lead_id=104,
            channel='whatsapp',
            message_type='AI_REPLY',
            delivery_status='QUEUED',
            recipient='919876543210',
        )
        db.add(event)
        db.commit()
        db.refresh(event)

        payload = {'phone': '919876543210', 'message': 'Network test', 'lead_id': 104, 'event_id': event.id, 'message_type': 'AI_REPLY'}
        req_id = 'req_net_retry_04'
        task_key = f'key_{req_id}'

        transient_err = RuntimeError("Meta API 503 temporary service unavailable (#131056 rate limit)")
        with patch.object(queue, '_send_whatsapp', AsyncMock(side_effect=transient_err)) as mock_send, \
             patch('asyncio.sleep', AsyncMock()) as mock_sleep, \
             patch('app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound', return_value=(True, 'Passed')):
            
            await queue.run_task_with_retry('whatsapp', payload, req_id, task_key)
            assert mock_send.call_count == 3
            assert mock_sleep.call_count == 2
            db.refresh(event)
            assert event.delivery_status == 'DEAD_LETTER'

    asyncio.run(_run())


def test_read_timeout_marked_uncertain_timeout_no_retry(db):
    async def _run():
        queue = OutboundQueue()
        event = models.CommunicationEvent(
            lead_id=106,
            channel='whatsapp',
            message_type='AI_REPLY',
            delivery_status='QUEUED',
            recipient='919876543210',
        )
        db.add(event)
        db.commit()
        db.refresh(event)

        payload = {'phone': '919876543210', 'message': 'Timeout test', 'lead_id': 106, 'event_id': event.id, 'message_type': 'AI_REPLY'}
        req_id = 'req_read_timeout_06'
        task_key = f'key_{req_id}'

        timeout_err = httpx.ReadTimeout('Read timed out')
        with patch.object(queue, '_send_whatsapp', AsyncMock(side_effect=timeout_err)) as mock_send, \
             patch('asyncio.sleep', AsyncMock()) as mock_sleep, \
             patch('app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound', return_value=(True, 'Passed')):

            await queue.run_task_with_retry('whatsapp', payload, req_id, task_key)
            assert mock_send.call_count == 1
            mock_sleep.assert_not_called()
            db.refresh(event)
            assert event.delivery_status == 'UNCERTAIN_TIMEOUT'

    asyncio.run(_run())


def test_delivery_status_remains_sent_on_success(db):
    async def _run():
        queue = OutboundQueue()
        event = models.CommunicationEvent(
            lead_id=105,
            channel='whatsapp',
            message_type='AI_REPLY',
            delivery_status='QUEUED',
            recipient='919876543210',
        )
        db.add(event)
        db.commit()
        db.refresh(event)

        payload = {'phone': '919876543210', 'message': 'Success delivery test', 'lead_id': 105, 'event_id': event.id, 'message_type': 'AI_REPLY'}
        req_id = 'req_success_05'
        task_key = f'key_{req_id}'

        with patch.object(queue, '_send_whatsapp', AsyncMock(return_value=None)), \
             patch('app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound', return_value=(True, 'Passed')):
            await queue.run_task_with_retry('whatsapp', payload, req_id, task_key)
            db.refresh(event)
            assert event.delivery_status == 'SENT'

    asyncio.run(_run())