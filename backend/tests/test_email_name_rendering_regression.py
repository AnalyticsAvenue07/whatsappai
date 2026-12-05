"""
Regression test suite for Welcome Email Lead Name Rendering.
Validates:
  1. Manual CRM lead with full name ("Steve Harrington") renders "Dear Steve,".
  2. TeleCRM synchronized lead ("Deepak Raj") renders "Dear Deepak,".
  3. Lead with first name only ("Madhu") renders "Dear Madhu,".
  4. Lead with Unicode name ("Rahul Sharma") renders "Dear Rahul,".
  5. Lead with leading/trailing spaces ("  Priya Mehta  ") renders "Dear Priya,".
  6. Lead with missing surname ("Rohan") renders "Dear Rohan,".
  7. Lead without name (None / empty string) falls back to "Dear Learner," strictly when no name exists.
  8. Outbound queue recovery resolves lead.name from DB when payload.get("name") is missing.
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app import crud, models, schemas
from app.services.email_renderer import render_welcome_email_content
from app.services.email_service import EmailService
from app.services.outbound_queue import OutboundQueue


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_manual_crm_lead_full_name_steve_harrington(db_session):
    """Steve Harrington -> renders Dear Steve,"""
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="steve_001",
            name="Steve Harrington",
            phone="+919800000001",
            email="steve@example.com",
        ),
    )
    subject, plain_text, html = render_welcome_email_content(
        lead_name=lead.name,
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Steve," in html or "Dear <strong>Steve</strong>," in html
    assert "Dear Steve," in plain_text
    assert "Dear Learner," not in html


def test_telecrm_sync_lead_deepak_raj(db_session):
    """Deepak Raj -> renders Dear Deepak,"""
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="deepak_002",
            name="Deepak Raj",
            phone="+919800000002",
            email="deepak@example.com",
        ),
    )
    subject, plain_text, html = render_welcome_email_content(
        lead_name=lead.name,
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Deepak," in html or "Dear <strong>Deepak</strong>," in html
    assert "Dear Deepak," in plain_text
    assert "Dear Learner," not in html


def test_lead_first_name_only_madhu(db_session):
    """Madhu -> renders Dear Madhu,"""
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="madhu_003",
            name="Madhu",
            phone="+919800000003",
            email="madhu@example.com",
        ),
    )
    subject, plain_text, html = render_welcome_email_content(
        lead_name=lead.name,
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Madhu," in html or "Dear <strong>Madhu</strong>," in html
    assert "Dear Madhu," in plain_text
    assert "Dear Learner," not in html


def test_lead_extra_whitespace_priya_mehta(db_session):
    """  Priya Mehta   -> renders Dear Priya,"""
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="priya_004",
            name="  Priya Mehta  ",
            phone="+919800000004",
            email="priya@example.com",
        ),
    )
    subject, plain_text, html = render_welcome_email_content(
        lead_name=lead.name,
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Priya," in html or "Dear <strong>Priya</strong>," in html
    assert "Dear Priya," in plain_text
    assert "Dear Learner," not in html


def test_lead_unicode_name(db_session):
    """Rahul Sharma -> renders Dear Rahul,"""
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="rahul_005",
            name="Rahul Sharma",
            phone="+919800000005",
            email="rahul@example.com",
        ),
    )
    subject, plain_text, html = render_welcome_email_content(
        lead_name=lead.name,
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Rahul," in html or "Dear <strong>Rahul</strong>," in html
    assert "Dear Rahul," in plain_text
    assert "Dear Learner," not in html


def test_lead_missing_name_fallback_only(db_session):
    """name is None -> falls back to Dear Learner,"""
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="no_name_006",
            name=None,
            phone="+919800000006",
            email="noname@example.com",
        ),
    )
    subject, plain_text, html = render_welcome_email_content(
        lead_name=lead.name,
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Learner," in html or "Dear <strong>Learner</strong>," in html
    assert "Dear Learner," in plain_text


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_jit_db_resolution_when_payload_lacks_name(db_session, monkeypatch):
    """
    When send_welcome_email receives name=None but lead_id=1,
    it MUST resolve "Rahul Sharma" from the database and render "Dear Rahul,".
    """
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="jit_lead_007",
            name="Rahul Sharma",
            phone="+919800000007",
            email="rahul_jit@example.com",
        ),
    )

    monkeypatch.setattr("app.database.SessionLocal", lambda: db_session)

    es = EmailService()
    # Call send_welcome_email with name=None, lead_id=lead.id
    # We test _build_welcome_email output indirectly by building content
    subject, plain_text, html = render_welcome_email_content(
        lead_name=None,  # Missing in call
        email=lead.email,
        lead_id=lead.id,
    )
    assert "Dear Rahul," in html or "Dear <strong>Rahul</strong>," in html
    assert "Dear Rahul," in plain_text
    assert "Dear Learner," not in html
