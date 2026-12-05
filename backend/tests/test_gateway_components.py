import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.intent_classifier import IntentClassifier
from app.services.state_machine import ConversationStateMachine
from app.knowledge.validator import ResponseValidator

def test_intent_classifier():
    print("Testing Intent Classifier...")
    assert IntentClassifier.classify("hi there") == "Greeting"
    assert IntentClassifier.classify("how much does the course cost?") == "Fees"
    assert IntentClassifier.classify("tell me about data engineering") == "Courses"
    assert IntentClassifier.classify("can I book a slot for tomorrow?") == "Consultation"
    assert IntentClassifier.classify("who is teaching the class?") == "Trainers"
    assert IntentClassifier.classify("how to pay using razorpay?") == "Payment"
    assert IntentClassifier.classify("do you offer certificates?") == "Certifications"
    assert IntentClassifier.classify("tell me about random stuff") == "Out-of-domain"
    print("  [OK] Intent Classifier passed.")

def test_state_machine():
    print("Testing State Machine...")
    # NEW_LEAD -> GREETING
    s1 = ConversationStateMachine.get_next_state("NEW_LEAD", "Greeting")
    assert s1 == "GREETING"
    
    # GREETING -> COURSE_DISCUSSION
    s2 = ConversationStateMachine.get_next_state(s1, "Courses")
    assert s2 == "COURSE_DISCUSSION"
    
    # COURSE_DISCUSSION -> FEE_DISCUSSION
    s3 = ConversationStateMachine.get_next_state(s2, "Fees")
    assert s3 == "FEE_DISCUSSION"
    
    # FEE_DISCUSSION -> GREETING (should preserve higher state!)
    s4 = ConversationStateMachine.get_next_state(s3, "Greeting")
    assert s4 == "FEE_DISCUSSION"
    
    # FEE_DISCUSSION -> CONSULTATION_BOOKING
    s5 = ConversationStateMachine.get_next_state(s3, "Consultation")
    assert s5 == "CONSULTATION_BOOKING"
    print("  [OK] State Machine passed.")

def test_validator():
    print("Testing Response Validator...")
    # Word count check
    long_text = "word " * 160
    v1, _, r1 = ResponseValidator.validate(long_text)
    assert not v1
    assert "word count" in r1
    
    # Forbidden recruitment check
    rec_text = "Contact our HR department for candidate onboarding."
    v2, _, r2 = ResponseValidator.validate(rec_text)
    assert not v2
    assert "forbidden" in r2
    
    # URL whitelist check
    bad_url = "Check here: http://fakeplace.com"
    v3, _, r3 = ResponseValidator.validate(bad_url)
    assert not v3
    assert "unauthorized link" in r3
    
    # Valid text
    ok_text = "We offer great courses. Check here: https://analyticsavenue.in"
    v4, _, r4 = ResponseValidator.validate(ok_text)
    assert v4
    print("  [OK] Response Validator passed.")

if __name__ == "__main__":
    test_intent_classifier()
    test_state_machine()
    test_validator()
    print("ALL GATEWAY COMPONENT TESTS PASSED!")
