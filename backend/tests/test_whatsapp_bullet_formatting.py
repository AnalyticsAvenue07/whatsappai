import pytest
from app.services.humanizer import humanize
from app.services.response_renderer import ResponseRenderer
from app.services.whatsapp_formatter import WhatsAppFormatter

def test_humanize_preserves_bullet_newlines_with_periods():
    sample = (
        'Here is the course outline:\n'
        '• Phase 1: Data Analytics and SQL.\n'
        '• Phase 2: Machine Learning and Applied AI.\n'
        '• Phase 3: Generative AI and Agents.\n\n'
        'Would you like to know more?'
    )
    result = humanize(sample)
    assert '• Phase 1: Data Analytics and SQL.\n• Phase 2: Machine Learning and Applied AI.\n• Phase 3: Generative AI and Agents.' in result
    assert '• Phase 1' in result
    assert '\n• Phase 2' in result
    assert '\n• Phase 3' in result
    assert '• Phase 1: Data Analytics and SQL. • Phase 2' not in result

def test_response_renderer_bullets_have_newlines():
    data = {
        'title': 'Analytics Avenue Program Overview',
        'bullets': [
            '100% live interactive hands-on sessions',
            '4 industrial capstone projects',
            '1-month guaranteed internship'
        ],
        'practical_focus': 'Production-grade MLOps pipelines',
        'closing_question': 'Would you like to explore Phase 2?'
    }
    rendered = ResponseRenderer.render_whatsapp(data)
    assert '• 100% live interactive hands-on sessions\n• 4 industrial capstone projects\n• 1-month guaranteed internship' in rendered
    assert '• Practical Focus: Production-grade MLOps pipelines' in rendered

def test_whatsapp_formatter_structured_newlines():
    formatted = WhatsAppFormatter.format_structured(
        title='Curriculum Details',
        bullets=['Module 1: Python', 'Module 2: SQL', 'Module 3: Power BI'],
        practical_focus='Real business datasets',
        closing_question='Shall we schedule a consultation?'
    )
    assert '• Module 1: Python\n• Module 2: SQL\n• Module 3: Power BI' in formatted