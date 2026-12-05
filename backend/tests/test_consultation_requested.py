import sys
import os
import pytest
from unittest.mock import AsyncMock, MagicMock

# Ensure backend on path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.consultation_handler import ConsultationHandler
from app.services.memory_manager import MultiLevelMemoryManager
from app.models import Lead

def test_buying_intent_detection():
    # Test regex patterns for explicit consultant/enrollment requests
    assert ConsultationHandler.is_buying_intent("I want consultation")
    assert ConsultationHandler.is_buying_intent("Please arrange a call")
    assert ConsultationHandler.is_buying_intent("Can someone contact me?")
    assert ConsultationHandler.is_buying_intent("I would like to join")
    assert ConsultationHandler.is_buying_intent("I'm interested in enrolling")
    assert ConsultationHandler.is_buying_intent("arrange a call")
    assert ConsultationHandler.is_buying_intent("Yes schedule a free consultation")
    assert ConsultationHandler.is_buying_intent("I want to enroll in the course")
    
    # Test typo variations
    assert ConsultationHandler.is_buying_intent("yes i need consulation")
    assert ConsultationHandler.is_buying_intent("yes i need consualtion")
    assert ConsultationHandler.is_buying_intent("speak to a consulant")
    
    # Test negative cases
    assert not ConsultationHandler.is_buying_intent("i am interetsted")
    assert not ConsultationHandler.is_buying_intent("Is there a Python module?")
    assert not ConsultationHandler.is_buying_intent("what are the fees")
    assert not ConsultationHandler.is_buying_intent("what is the duration")
    
    # Test intent paths
    assert ConsultationHandler.is_buying_intent("random query", "SUPPORT.consultation")
    assert ConsultationHandler.is_buying_intent("random query", "SUPPORT.callback")
    assert ConsultationHandler.is_buying_intent("random query", "ENROLLMENT.registration")
    assert not ConsultationHandler.is_buying_intent("random query", "COURSE.catalog")

def test_format_notification():
    lead = Lead(
        name="John Doe",
        phone="919876543210",
        email="john@example.com",
        conversation_state="ACTIVE_CONVERSATION",
        memory_v2={
            "episodic": {}
        }
    )
    
    summary = "Line 1: Candidate is interested"
    notification = ConsultationHandler.format_notification(
        lead=lead,
        summary=summary,
        state="CONSULTATION",
        detected_intent="SUPPORT.consultation",
        latest_message="I want to talk to someone",
        interest_score=100,
        correlation_id="req_xyz_1"
    )
    
    assert "John Doe" in notification
    assert "john@example.com" in notification
    assert "919876543210" in notification
    assert "SUPPORT.consultation" in notification
    assert "I want to talk to someone" in notification
    assert "req_xyz_1" in notification
    assert "HOT LEAD / CONSULTATION REQUEST" in notification
    assert "Senior consultant / salesperson should contact the candidate." in notification
