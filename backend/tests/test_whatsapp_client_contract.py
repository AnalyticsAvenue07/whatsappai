import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.database import Base
from app.services.whatsapp_client import (
    WhatsAppClient,
    TypingSessionManager,
    SessionWindowClosedError,
    LeadOptedOutError,
    MetaTemplateParamCountMismatchError,
    MetaRecipientNotAllowlistedError,
    MetaTemplateNotFoundError,
)

TEST_DATABASE_URL = 'sqlite:///:memory:'
engine = create_engine(TEST_DATABASE_URL, connect_args={'check_same_thread': False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr('app.database.SessionLocal', TestingSessionLocal)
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


@pytest.fixture
def test_lead(db):
    lead = models.Lead(
        lead_id='test_contract_lead_1',
        name='Contract Lead',
        phone='919876543210',
        email='contract@example.com',
        status='Fresh Lead',
        source='telecrm',
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def test_whatsapp_client_has_all_required_methods():
    client = WhatsAppClient()
    assert hasattr(client, 'send_text'), 'WhatsAppClient must have send_text'
    assert hasattr(client, 'send_template'), 'WhatsAppClient must have send_template'
    assert hasattr(client, 'send_message'), 'WhatsAppClient must have send_message'
    assert hasattr(client, 'send_typing_indicator'), 'WhatsAppClient must have send_typing_indicator'
    assert hasattr(client, 'typing_start'), 'WhatsAppClient must have typing_start'
    assert hasattr(client, 'typing_stop'), 'WhatsAppClient must have typing_stop'
    assert hasattr(client, '_send_meta_text'), 'WhatsAppClient must have _send_meta_text'
    assert hasattr(client, '_send_meta_template'), 'WhatsAppClient must have _send_meta_template'
    assert hasattr(client, '_post_meta_graph_api'), 'WhatsAppClient must have _post_meta_graph_api'
    assert hasattr(client, 'is_session_window_open'), 'WhatsAppClient must have is_session_window_open'


def test_send_text_calls_send_meta_text(db, test_lead):
    async def _run():
        test_lead.last_customer_message_at = datetime.now(tz=timezone.utc)
        db.commit()

        client = WhatsAppClient()
        mock_res = {'success': True, 'wamid': 'wamid.text.123'}
        with patch.object(client, '_send_meta_text', AsyncMock(return_value=mock_res)) as mock_send:
            res = await client.send_text(
                to=test_lead.phone,
                text='Hello from Analytics Avenue!',
                lead_id=test_lead.id,
                request_id='req_text_01',
            )
            assert res['success'] is True
            assert res['wamid'] == 'wamid.text.123'
            mock_send.assert_called_once_with(test_lead.phone, 'Hello from Analytics Avenue!', 'req_text_01', lead_id=test_lead.id, followup_type=None)

    asyncio.run(_run())


def test_send_text_raises_session_window_closed(db, test_lead):
    async def _run():
        test_lead.last_customer_message_at = None
        db.commit()

        client = WhatsAppClient()
        with pytest.raises(SessionWindowClosedError):
            await client.send_text(
                to=test_lead.phone,
                text='Hello from Analytics Avenue!',
                lead_id=test_lead.id,
                request_id='req_text_window_closed',
            )

    asyncio.run(_run())


def test_send_template_calls_send_meta_template(db, test_lead):
    async def _run():
        client = WhatsAppClient()
        mock_res = {'success': True, 'wamid': 'wamid.tmpl.456'}
        with patch.object(client, '_send_meta_template', AsyncMock(return_value=mock_res)) as mock_send:
            res = await client.send_template(
                to=test_lead.phone,
                template_name='aa_freshlead_welcome_v1',
                template_params=['Candidate', 'Deepak'],
                lead_id=test_lead.id,
                request_id='req_tmpl_01',
            )
            assert res['success'] is True
            assert res['wamid'] == 'wamid.tmpl.456'
            mock_send.assert_called_once()

    asyncio.run(_run())


def test_meta_text_payload_structure():
    async def _run():
        client = WhatsAppClient()
        with patch.object(client, '_post_meta_graph_api', AsyncMock(return_value={'success': True})) as mock_post:
            await client._send_meta_text('919876543210', 'Test message', 'req_payload_01')
            mock_post.assert_called_once()
            payload = mock_post.call_args[0][0]
            assert payload['messaging_product'] == 'whatsapp'
            assert payload['recipient_type'] == 'individual'
            assert payload['to'] == '919876543210'
            assert payload['type'] == 'text'
            assert payload['text']['body'] == 'Test message'
            assert payload['text']['preview_url'] is False

    asyncio.run(_run())


def test_preflight_param_count_mismatch_raises_error():
    async def _run():
        client = WhatsAppClient()
        with pytest.raises(MetaTemplateParamCountMismatchError):
            await client._send_meta_template(
                to='919876543210',
                template_name='aa_freshlead_welcome_v1',
                template_params=['Only One Param'],
                language_code='en_US',
                request_id='req_mismatch_01',
            )

    asyncio.run(_run())


def test_typing_session_manager():
    TypingSessionManager._active_sessions.clear()
    assert TypingSessionManager.should_dispatch_typing('req_t1', '919876543210', min_interval_sec=3.0) is True
    assert TypingSessionManager.should_dispatch_typing('req_t1', '919876543210', min_interval_sec=3.0) is False
    TypingSessionManager.stop_session('req_t1')
    assert TypingSessionManager.should_dispatch_typing('req_t1', '919876543210', min_interval_sec=3.0) is True


def test_typing_start_and_stop():
    async def _run():
        client = WhatsAppClient()
        with patch.object(client, 'send_typing_indicator', AsyncMock(return_value=True)) as mock_typing:
            start_ok = await client.typing_start('919876543210', message_id='wamid.123', request_id='req_typing_flow')
            assert start_ok is True
            mock_typing.assert_called_once_with(to='919876543210', is_typing=True, message_id='wamid.123', request_id='req_typing_flow')

            stop_ok = await client.typing_stop('919876543210', message_id='wamid.123', request_id='req_typing_flow')
            assert stop_ok is True

    asyncio.run(_run())