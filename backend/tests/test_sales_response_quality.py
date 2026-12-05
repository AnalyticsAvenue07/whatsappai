import pytest
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.response_release_gate import ResponseReleaseGate


def test_sales_persona_concise_whatsapp_style():
    sales_replies = [
        (
            "COURSE.curriculum",
            "Tell me about the course",
            (
                "Phase 1 — Data Analytics Foundation:\n"
                "• Core Stack: Advanced Excel, SQL (CTEs, Window Functions), Power BI & Python\n"
                "• Business Projects: 6 end-to-end projects across Marketing ROI, Healthcare, and BFSI Churn\n"
                "• Outcome: Job-ready data manipulation & executive dashboard storytelling\n\n"
                "Would you like me to walk you through Phase 2 — Machine Learning?"
            )
        ),
        (
            "ORGANIZATION.location",
            "Where is your office located?",
            (
                "📍 Analytics Avenue Location Details:\n"
                "• Headquarters: 4th floor, Awfis Rajkamal Pinnacle, Nungambakkam High Road, Chennai 600006\n"
                "• Delivery Mode: Live interactive online sessions nationwide across India\n"
                "• Offline Meetups: Monthly technical workshops in Chennai with Senior Data Scientists\n\n"
                "Would you like to know more about our live online batch schedules?"
            )
        ),
        (
            "ENROLLMENT.fees",
            "What is the fee structure?",
            (
                "Our learning tracks are customized based on your background and target career goals:\n"
                "• 0% interest EMI installment options are available for all learning tracks\n"
                "• Merit and profile-based scholarship evaluations are conducted during 1:1 consultation\n\n"
                "Would you like to schedule a 1:1 consultation to assess your profile and track options?"
            )
        )
    ]

    for intent, question, reply in sales_replies:
        # Check validation
        val_res = CustomerResponseValidator.validate(reply, intent=intent)
        assert val_res.is_safe is True, f"Failed on {reply[:50]}"

        # Check release gate
        gate_res = ResponseReleaseGate.evaluate(
            draft_response=reply,
            user_question=question,
            intent_path=intent,
            retrieved_context=reply
        )
        assert gate_res.safe_to_send is True
        assert gate_res.format_valid is True
        assert gate_res.sales_style_valid is True
