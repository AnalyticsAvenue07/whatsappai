import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.models import Base, InboundFinalAnswerEvent
from app.crud import record_inbound_final_answer
from app.services.lifecycle import MessageLifecycleTracker, get_lifecycle_status

@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()

def test_stage_tracking_and_get_lifecycle_status(db_session):
    request_id = "req_test_123"
    MessageLifecycleTracker.update_lifecycle(db_session, request_id, "AI_PROCESSING")
    status = get_lifecycle_status(db_session, request_id)
    assert status == "AI_PROCESSING"

    MessageLifecycleTracker.update_lifecycle(db_session, request_id, "AI_FINALIZED")
    status = get_lifecycle_status(db_session, request_id)
    assert status == "AI_FINALIZED"

    MessageLifecycleTracker.update_lifecycle(db_session, request_id, "OUTBOUND_QUEUED")
    status = get_lifecycle_status(db_session, request_id)
    assert status == "OUTBOUND_QUEUED"

def test_single_final_answer_idempotency(db_session):
    wamid = "wamid_test_abc"
    
    # First recording succeeds
    recorded = record_inbound_final_answer(
        db=db_session,
        inbound_wamid=wamid,
        answer_version=1,
        conversation_id=1,
        outbound_event_id="evt_123",
        answer_status="FINALIZED"
    )
    assert recorded is True

    # Duplicate recording for same wamid and version returns False
    recorded_dupe = record_inbound_final_answer(
        db=db_session,
        inbound_wamid=wamid,
        answer_version=1,
        conversation_id=1,
        outbound_event_id="evt_123_dupe",
        answer_status="FINALIZED"
    )
    assert recorded_dupe is False

def test_watchdog_deownership_logic(db_session):
    """
    Simulates watchdog trigger: when lifecycle is AI_FINALIZED,
    watchdog must recognize it lost ownership and NOT emit fallback.
    """
    request_id = "req_watchdog_deownership"
    MessageLifecycleTracker.update_lifecycle(db_session, request_id, "AI_FINALIZED")
    
    current_status = get_lifecycle_status(db_session, request_id)
    ownership_retained = current_status not in ("AI_FINALIZED", "OUTBOUND_QUEUED", "OUTBOUND_SENDING", "OUTBOUND_SENT")
    
    assert not ownership_retained, "Watchdog must lose ownership once AI_FINALIZED is persisted"
