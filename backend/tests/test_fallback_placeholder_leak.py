import pytest
import re
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.response_renderer import ResponseRenderer
from app.services.whatsapp_formatter import WhatsAppFormatter

def test_no_placeholder_in_safe_fallbacks():
    intents = [
        'COURSE.catalog',
        'COURSE.curriculum',
        'COURSE.curriculum_phase1',
        'COURSE.curriculum_phase2',
        'COURSE.curriculum_phase3',
        'TECHNICAL.python',
        'TECHNICAL.sql',
        'TECHNICAL.machine_learning',
        'TECHNICAL.generative_ai',
        'SUPPORT.mentors',
        'PROJECT.list',
        'UNKNOWN'
    ]
    for intent in intents:
        fb = CustomerResponseValidator.get_safe_fallback(
            intent_path=intent,
            user_question='Tell me about this topic'
        )
        assert 'N/A' not in fb
        assert 'Practical Focus: N/A' not in fb
        assert '{{' not in fb
        assert '}}' not in fb
        assert not re.search(r'(?i)\b(n/a|null|undefined)\b', fb)

def test_response_renderer_omits_na_slots():
    data = {
        'title': 'Course Overview',
        'bullets': ['Point 1', 'N/A', 'Point 2', 'None'],
        'practical_focus': 'N/A',
        'closing_question': 'Would you like to know more?'
    }
    rendered = ResponseRenderer.render_whatsapp(data)
    assert 'Practical Focus' not in rendered
    assert 'N/A' not in rendered
    assert 'None' not in rendered
    assert '• Point 1\n• Point 2' in rendered

def test_validator_detects_and_strips_placeholder():
    dirty_response = (
        'Here is the program structure:\n'
        '• Core Python and SQL fundamentals\n'
        '• Practical Focus: N/A\n'
        '• 1-month industry internship\n\n'
        'Would you like to schedule a consultation?'
    )
    res = CustomerResponseValidator.validate(dirty_response, intent='COURSE.curriculum')
    assert res.is_safe is True
    assert res.stripped_response is not None
    assert 'Practical Focus: N/A' not in res.stripped_response
    assert '• Core Python and SQL fundamentals' in res.stripped_response