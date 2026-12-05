"""
hierarchical_intent_classifier.py — Fine-grained hierarchical intent classification.

Maps user queries to 40+ sub-intents under 5 families:
  COURSE, CAREER, PROJECT, ENROLLMENT, SUPPORT

Used when INTENT_CLASSIFIER_VERSION=hierarchical_v2 (default in production upgrade).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass
class HierarchicalIntent:
    """Result of hierarchical intent classification."""
    family: str
    sub_intent: str
    full_path: str          # e.g. "COURSE.skill_gap"
    confidence: float       # 0.0–1.0
    legacy_intent: str      # Maps to IntentClassifier label for FSM/policy

    @property
    def intent_path(self) -> str:
        return self.full_path


@dataclass
class IntentDefinition:
    """Semantic ontology metadata for data-driven intent discovery."""
    intent_path: str
    family: str
    sub_intent: str
    description: str
    answer_type: str
    required_slots: List[str]
    preferred_collections: List[str]
    synonyms: List[str]
    semantic_examples: List[str]
    legacy_intent: str
    base_confidence: float = 0.95


def is_affirmation(msg: str) -> bool:
    """Robust affirmative phrase classifier."""
    if not msg:
        return False
    clean = re.sub(r"[^\w\s]", "", msg.lower().strip())
    affirmative_exact = {
        "yes", "yeah", "yup", "sure", "ok", "okay", "please", "of course",
        "absolutely", "y", "ya", "correct", "go ahead", "please do",
        "definitely", "tell me", "continue", "show me", "sounds good",
        "yes please", "proceed", "carry on", "sure thing", "fine", "cool",
        "go on", "yep", "tell me more", "explain", "i want to know", "yes i am",
        "yes tell me", "yes explain", "yes please do", "i would like that",
        "i would like that yes", "i want that", "interested", "sure please", "yes i would",
        "alright", "all right", "surely", "definitely yes", "yes definitely",
        "ok sure", "okay sure", "yes please do", "yep please", "continue please",
        "please explain", "yes proceed", "yes continue",
        # Common typos & informal affirmations
        "yew", "yea", "yesh", "yer", "yee", "yeh", "yaa", "yeaa", "yess", "yass", "yesss"
    }
    if clean in affirmative_exact:
        return True
    # Fuzzy 1-4 char affirmative typos starting with y (e.g. yew, yee, yea, yup)
    if re.match(r"^y[aeiouw]+s*$", clean):
        return True
    # Explicit topic guard: if message mentions a distinct topic inquiry, do not treat as pure affirmation
    other_topics = [
        "fee", "fees", "cost", "price", "mentor", "mentors", "faculty", "instructor",
        "project", "projects", "capstone", "location", "address", "placement", "salary",
        "who is", "who are", "what is", "where is", "how long", "duration"
    ]
    has_other_topic = any(t in clean for t in other_topics)
    if not has_other_topic:
        for word in ["yes", "yeah", "yup", "yew", "yea", "sure", "ok", "okay", "please", "absolutely", "definitely", "go ahead", "tell me", "i would like that", "proceed", "continue"]:
            if clean == word or clean.startswith(word + " ") or clean.endswith(" " + word):
                return True
        if any(k in clean for k in ["i would like that", "i am interested", "im interested", "count me in", "sign me up"]):
            return True
    return False


def is_negation(msg: str) -> bool:
    """Robust negative phrase classifier."""
    if not msg:
        return False
    clean = re.sub(r"[^\w\s]", "", msg.lower().strip())
    negation_exact = {
        "no", "nope", "na", "nah", "not now", "no thanks", "skip", "dont want",
        "do not want", "not interested", "leave it", "cancel", "no thank you",
        "later", "maybe later", "no need", "stop", "never mind", "nevermind",
        "not really", "no need thanks"
    }
    if clean in negation_exact:
        return True
    # If user says "no, tell me about projects", it's an explicit new inquiry, not a pure negation
    other_topics = [
        "tell me", "what about", "how about", "explain", "mentor", "mentors",
        "project", "projects", "fee", "fees", "cost", "price", "duration", "placement"
    ]
    if any(t in clean for t in other_topics):
        return False
    for word in ["no", "nope", "nah", "not now", "no thanks", "no thank you", "maybe later"]:
        if clean.startswith(word + " ") or clean == word or clean.endswith(" " + word):
            return True
    return False


# ── Intent Semantic Ontology (Data-Driven Intent Discovery) ──────────────────
INTENT_ONTOLOGY: Dict[str, IntentDefinition] = {
    "ORGANIZATION.business_model": IntentDefinition(
        intent_path="ORGANIZATION.business_model",
        family="ORGANIZATION",
        sub_intent="business_model",
        description="Questions about whether Analytics Avenue is a training institute or an IT company, coaching center vs IT firm, or dual business model.",
        answer_type="YES_NO",
        required_slots=["dual_business_model", "learning_and_solutions"],
        preferred_collections=["organization", "faq"],
        synonyms=["training institute", "it company", "dual model", "edtech", "software company"],
        semantic_examples=["Is Analytics Avenue a training institute or an IT company?", "Are you an IT firm or coaching institute?", "Is it both?"],
        legacy_intent="Company",
        base_confidence=0.98
    ),
    "ORGANIZATION.overview": IntentDefinition(
        intent_path="ORGANIZATION.overview",
        family="ORGANIZATION",
        sub_intent="overview",
        description="General overview of what Analytics Avenue does, main business areas, mission, and scope of operations.",
        answer_type="SUMMARY",
        required_slots=["company_overview", "main_areas"],
        preferred_collections=["organization", "faq"],
        synonyms=["what does aa do", "about analytics avenue", "company background", "what you do"],
        semantic_examples=["What does Analytics Avenue actually do?", "Tell me about Analytics Avenue", "What kind of work happens here?"],
        legacy_intent="Company",
        base_confidence=0.98
    ),
    "ORGANIZATION.differentiator": IntentDefinition(
        intent_path="ORGANIZATION.differentiator",
        family="ORGANIZATION",
        sub_intent="differentiator",
        description="What makes Analytics Avenue unique or different compared to regular EdTech companies or traditional institutes.",
        answer_type="EXPLANATION",
        required_slots=["differentiators", "practical_business_application"],
        preferred_collections=["organization", "faq"],
        synonyms=["unique", "different", "difference from edtech", "why unique", "approach"],
        semantic_examples=["What makes Analytics Avenue different from a regular EdTech company?", "Why should I choose Analytics Avenue over competitors?"],
        legacy_intent="Company",
        base_confidence=0.98
    ),
    "ORGANIZATION.philosophy": IntentDefinition(
        intent_path="ORGANIZATION.philosophy",
        family="ORGANIZATION",
        sub_intent="philosophy",
        description="Learning philosophy, core pedagogical principles, and hands-on methodology.",
        answer_type="EXPLANATION",
        required_slots=["learning_philosophy", "pedagogical_approach"],
        preferred_collections=["organization", "faq"],
        synonyms=["learning philosophy", "teaching approach", "training methodology"],
        semantic_examples=["What is the main learning philosophy behind Analytics Avenue?"],
        legacy_intent="Company",
        base_confidence=0.98
    ),
    "EDUCATION.data_analytics_application": IntentDefinition(
        intent_path="EDUCATION.data_analytics_application",
        family="EDUCATION",
        sub_intent="data_analytics_application",
        description="How data analytics is practically applied inside corporate businesses, real-world commercial use cases, and decision making.",
        answer_type="EXPLANATION",
        required_slots=["business_applications", "decision_making", "churn_risk"],
        preferred_collections=["faq", "organization"],
        synonyms=["how is data analytics used in companies", "practical use of analytics", "corporate data analytics"],
        semantic_examples=["I'm learning data analytics, but how is it actually used inside a company?", "How do companies use data analytics in practice?"],
        legacy_intent="General AI question",
        base_confidence=0.98
    ),
    "PROJECT.practical_examples": IntentDefinition(
        intent_path="PROJECT.practical_examples",
        family="PROJECT",
        sub_intent="practical_examples",
        description="Practical business problem examples that students solve, such as retail demand forecasting and customer churn analytics.",
        answer_type="SUMMARY",
        required_slots=["demand_forecasting", "customer_analytics", "churn_modeling"],
        preferred_collections=["faq", "organization"],
        synonyms=["practical problem example", "real-world project example", "project scenario"],
        semantic_examples=["Can you give me an example of a practical problem I could actually work on?", "Give me a real-life industrial problem example"],
        legacy_intent="Projects",
        base_confidence=0.98
    ),
    "PROJECT.industry_orientation": IntentDefinition(
        intent_path="PROJECT.industry_orientation",
        family="PROJECT",
        sub_intent="industry_orientation",
        description="Whether projects are real-world industry use cases versus dummy or sample academic assignments.",
        answer_type="YES_NO",
        required_slots=["real_world_projects", "industry_orientation"],
        preferred_collections=["faq", "organization"],
        synonyms=["dummy projects", "sample assignments", "real world projects", "practical industry"],
        semantic_examples=["Are the projects just sample assignments created for practice?", "Are the projects based on real-world industry use cases?"],
        legacy_intent="Projects",
        base_confidence=0.98
    ),
    "ENROLLMENT.eligibility": IntentDefinition(
        intent_path="ENROLLMENT.eligibility",
        family="ENROLLMENT",
        sub_intent="eligibility",
        description="Questions about who can join, eligibility requirements, final-year college students, freshers, degrees, qualifications, and background prerequisites.",
        answer_type="YES_NO",
        required_slots=["eligibility_criteria", "target_audience"],
        preferred_collections=["faq", "organization"],
        synonyms=["eligibility", "final year", "college student", "fresher", "who can join", "can i enroll", "admission criteria", "qualification"],
        semantic_examples=["Can final year students join the programs?", "Are final year students eligible?", "Can I join in my final year?", "I am in my final year. Can I enroll?", "Can college students in their final year join?", "Who is eligible to join?"],
        legacy_intent="Courses",
        base_confidence=0.95
    ),
    "ENROLLMENT.process": IntentDefinition(
        intent_path="ENROLLMENT.process",
        family="ENROLLMENT",
        sub_intent="process",
        description="Questions about how to join the program, admission procedure, registration steps, enrollment process, and onboarding journey.",
        answer_type="LIST",
        required_slots=["admission_steps", "registration", "consultation", "data_prescription", "enrollment"],
        preferred_collections=["faq", "organization"],
        synonyms=["how to join", "procedure to join", "admission process", "enrollment process", "steps to join", "how can i apply", "how do i enroll", "how to enroll", "admission procedure", "what is the procedure to join"],
        semantic_examples=["How to join the program?", "What is the procedure to join the program?", "What is the admission procedure?", "What are the steps to enroll?"],
        legacy_intent="Courses",
        base_confidence=0.96
    ),
    "COURSE.value_proposition": IntentDefinition(
        intent_path="COURSE.value_proposition",
        family="COURSE",
        sub_intent="value_proposition",
        description="Questions about program benefits, how the program makes students industry-ready, career acceleration, why join, and core advantages.",
        answer_type="EXPLANATION",
        required_slots=["industry_readiness_factors", "program_benefits"],
        preferred_collections=["organization", "faq"],
        synonyms=["industry ready", "industry readiness", "job ready", "benefits for students", "why join", "value proposition", "career growth", "what sets apart"],
        semantic_examples=["How does the program help students become industry-ready?", "What makes the program industry-ready?", "What are the benefits of Analytics Avenue for students?", "Why should I join this program?"],
        legacy_intent="Courses",
        base_confidence=0.95
    ),
    "COURSE.skill_gap": IntentDefinition(
        intent_path="COURSE.skill_gap",
        family="COURSE",
        sub_intent="skill_gap",
        description="Questions about what additional skills, tools, or advanced concepts the program provides if the user already knows basics like Excel, SQL, or Python, or if the program is still useful for experienced or partially-skilled learners.",
        answer_type="EXPLANATION",
        required_slots=["advanced_skills", "learning_outcomes", "program_value"],
        preferred_collections=["organization", "faq"],
        synonyms=["already know", "additional skills", "what else will i learn", "still useful for experienced", "skills beyond basics", "worth joining if experienced"],
        semantic_examples=["I already know Excel. Is this program still useful for me?", "If I know basic Python, what additional skills will I learn?", "Is the course useful if I already have basic knowledge?"],
        legacy_intent="Courses",
        base_confidence=0.96
    ),
    "COURSE.career_fit": IntentDefinition(
        intent_path="COURSE.career_fit",
        family="COURSE",
        sub_intent="career_fit",
        description="Questions about whether the program is suitable for career gap, career restart, non-IT backgrounds, or personal career transition suitability.",
        answer_type="EXPLANATION",
        required_slots=["career_transition", "profile_suitability", "mentorship_support"],
        preferred_collections=["organization", "faq"],
        synonyms=["career gap", "break in career", "restart career", "is this suitable for me", "can i switch", "career fit"],
        semantic_examples=["I have a 3 year career gap. Is this course suitable for me?", "Can someone from mechanical engineering restart career in data analytics?"],
        legacy_intent="Courses",
        base_confidence=0.95
    ),
    "COURSE.pre_enrollment_doubt": IntentDefinition(
        intent_path="COURSE.pre_enrollment_doubt",
        family="COURSE",
        sub_intent="pre_enrollment_doubt",
        description="Pre-enrollment doubts regarding course usefulness, difficulty, workload, pace, and return on learning investment.",
        answer_type="EXPLANATION",
        required_slots=["course_outcomes", "support_system"],
        preferred_collections=["organization", "faq"],
        synonyms=["is this course good", "should i enroll", "is it worth it", "is it difficult", "course usefulness"],
        semantic_examples=["Is it worth enrolling in this program?", "Will this program help me get an analytics role?"],
        legacy_intent="Courses",
        base_confidence=0.94
    ),
    "COURSE.mode": IntentDefinition(
        intent_path="COURSE.mode",
        family="COURSE",
        sub_intent="mode",
        description="Questions about class recordings, access to missed sessions, live weekend classes, revision access, and delivery format.",
        answer_type="YES_NO",
        required_slots=["recorded_sessions", "learning_format"],
        preferred_collections=["faq", "organization"],
        synonyms=["recorded sessions", "missed class recordings", "class recordings", "live and recorded", "catch up", "watch later"],
        semantic_examples=["Will I get access to recorded sessions if I miss a class?", "What if I miss a class?", "Can I watch recordings later?", "Are classes recorded?"],
        legacy_intent="Courses",
        base_confidence=0.96
    ),
    "COURSE.duration": IntentDefinition(
        intent_path="COURSE.duration",
        family="COURSE",
        sub_intent="duration",
        description="Questions about course duration, timeline, weekly time commitment, workload, batch schedule, and hours required.",
        answer_type="DETAIL",
        required_slots=["duration_weeks", "time_commitment"],
        preferred_collections=["organization", "faq"],
        synonyms=["duration", "how long", "weekly hours", "time commitment", "workload", "how many months", "schedule"],
        semantic_examples=["How much time should I dedicate each week?", "What is the duration of the course?", "How many hours per week are required?", "How long is the program?"],
        legacy_intent="Duration",
        base_confidence=0.95
    ),
    "COURSE.curriculum": IntentDefinition(
        intent_path="COURSE.curriculum",
        family="COURSE",
        sub_intent="curriculum",
        description="Questions about course curriculum, syllabus modules, tools taught, topics covered, and learning structure.",
        answer_type="LIST",
        required_slots=["curriculum_overview", "modules", "tools"],
        preferred_collections=["organization", "faq"],
        synonyms=["curriculum", "syllabus", "modules", "topics covered", "what will i learn", "course outline"],
        semantic_examples=["Explain the curriculum and syllabus", "What topics are covered in the course?", "What will I learn in the program?"],
        legacy_intent="Courses",
        base_confidence=0.95
    ),
    "COURSE.catalog": IntentDefinition(
        intent_path="COURSE.catalog",
        family="COURSE",
        sub_intent="catalog",
        description="Questions asking for a list of available programs, courses offered, ongoing tracks, or catalog overview.",
        answer_type="LIST",
        required_slots=["available_programs", "tracks"],
        preferred_collections=["organization", "faq"],
        synonyms=["list of courses", "available programs", "courses offered", "what programs do you have", "catalog"],
        semantic_examples=["What courses do you offer?", "List of all programs", "Which programs are currently available?"],
        legacy_intent="Courses",
        base_confidence=0.95
    ),
    "ENROLLMENT.fees": IntentDefinition(
        intent_path="ENROLLMENT.fees",
        family="ENROLLMENT",
        sub_intent="fees",
        description="Questions about program fees, tuition cost, EMI installments, payment plans, and scholarship discounts.",
        answer_type="DETAIL",
        required_slots=["fee_structure", "emi_options"],
        preferred_collections=["organization", "faq"],
        synonyms=["fee", "fees", "cost", "pricing", "emi", "installment", "payment plan", "scholarship"],
        semantic_examples=["What are the fees?", "How much does the course cost?", "Are EMI options available?", "What is the payment structure?"],
        legacy_intent="Fees",
        base_confidence=0.95
    ),
    "CAREER.transition": IntentDefinition(
        intent_path="CAREER.transition",
        family="CAREER",
        sub_intent="transition",
        description="Career transition support, switching from non-IT or manufacturing backgrounds, career gaps, and transition approach.",
        answer_type="EXPLANATION",
        required_slots=["transition_roadmap", "1_on_1_mentorship", "portfolio_capstones"],
        preferred_collections=["faq", "organization"],
        synonyms=["career transition", "career switch", "non-it transition", "career gap", "switch to data analytics", "how you help me in my career transition", "how you help in career transition", "help in my career transition", "help me in career transition", "career transition approach", "career transistion"],
        semantic_examples=["What makes Analytics Avenue career transition approach unique?", "Can I switch to data analytics from mechanical engineering?", "How do you help people with a career gap?", "How you help me in my career transition?", "How you help me in my career transistion?"],
        legacy_intent="Placement",
        base_confidence=0.95
    ),
    "CAREER.placement": IntentDefinition(
        intent_path="CAREER.placement",
        family="CAREER",
        sub_intent="placement",
        description="Job placement support, interview preparation, resume reviews, hiring partner connections, and career outcomes.",
        answer_type="SUMMARY",
        required_slots=["placement_support", "interview_prep", "career_assistance"],
        preferred_collections=["faq", "organization"],
        synonyms=["placement", "job assistance", "hiring partners", "interview prep", "job guarantee"],
        semantic_examples=["What placement support do you provide?", "Do you help with job placements?", "How do you prepare students for interviews?"],
        legacy_intent="Placement",
        base_confidence=0.92
    ),
    "CAREER.referral": IntentDefinition(
        intent_path="CAREER.referral",
        family="CAREER",
        sub_intent="referral",
        description="Internal and partner job referral program for active students and alumni.",
        answer_type="PROCEDURE",
        required_slots=["referral_eligibility", "referral_network"],
        preferred_collections=["faq", "organization"],
        synonyms=["referral program", "alumni referral", "job referrals", "partner company referral", "how referrals work"],
        semantic_examples=["Do you offer job referrals?", "How does the referral program work?"],
        legacy_intent="Referral",
        base_confidence=0.95
    ),
    "COURSE.mentors": IntentDefinition(
        intent_path="COURSE.mentors",
        family="COURSE",
        sub_intent="mentors",
        description="Questions about the faculty, mentors, trainers, their industry experience, and who teaches the classes.",
        answer_type="DETAIL",
        required_slots=["mentor_profiles", "instructor_experience"],
        preferred_collections=["organization", "faq"],
        synonyms=["mentors", "faculty", "instructors", "trainers", "who teaches", "subramani", "deepak"],
        semantic_examples=["Who are the mentors teaching the program?", "Tell me about the faculty and their industry experience", "Who teaches the classes?"],
        legacy_intent="Courses",
        base_confidence=0.96
    ),
    "SUPPORT.company": IntentDefinition(
        intent_path="SUPPORT.company",
        family="SUPPORT",
        sub_intent="company",
        description="Questions about the organization, company overview, brand identity, mission, leadership, and background of Analytics Avenue.",
        answer_type="EXPLANATION",
        required_slots=["company_overview", "mission", "brand_identity"],
        preferred_collections=["organization", "faq"],
        synonyms=["about your brand", "tell me about your brand", "who is analytics avenue", "about your company", "what is analytics avenue", "what is your organization", "company background", "tell me about aa", "may i know about your brand"],
        semantic_examples=["May i know about your brand?", "Tell me about your company", "Who is Analytics Avenue?", "What does your organization do?"],
        legacy_intent="Company",
        base_confidence=0.96
    ),
    "SUPPORT.location": IntentDefinition(
        intent_path="SUPPORT.location",
        family="SUPPORT",
        sub_intent="location",
        description="Physical office address, headquarters location in Chennai, training center, and classroom location.",
        answer_type="DETAIL",
        required_slots=["office_address", "city_location"],
        preferred_collections=["organization", "faq"],
        synonyms=["where are you located", "office address", "location", "chennai office", "where is your center"],
        semantic_examples=["Where is Analytics Avenue located?", "What is your office address?", "Where is the Chennai training center?"],
        legacy_intent="Company",
        base_confidence=0.96
    ),
    "SUPPORT.consultation": IntentDefinition(
        intent_path="SUPPORT.consultation",
        family="SUPPORT",
        sub_intent="consultation",
        description="Scheduling or booking a 1:1 consultation call with a counselor or mentor, or inquiries about why consultation is needed and what happens during it.",
        answer_type="PROCEDURE",
        required_slots=["consultation_booking"],
        preferred_collections=["organization", "faq"],
        synonyms=["book consultation", "schedule a call", "speak to counselor", "callback", "talk to mentor", "why attend consultation", "why consultation", "need to attend consultation", "why should i attend consultation", "why should i need to attend the consultation", "why do i need a consultation", "attend the consultation", "attend the consulation", "why attend consulation", "need to attend consulation"],
        semantic_examples=["Can I book a consultation call?", "I want to speak with a counselor", "Schedule a discussion with a mentor", "May i know why should i need to attend the consulation?", "Why should I attend the consultation?", "What happens during consultation?"],
        legacy_intent="Consultation",
        base_confidence=0.95
    ),
    "SUPPORT.ai_identity": IntentDefinition(
        intent_path="SUPPORT.ai_identity",
        family="SUPPORT",
        sub_intent="ai_identity",
        description="Questions asking if the assistant is an AI, bot, automated system, or human.",
        answer_type="YES_NO",
        required_slots=["ai_identity_confirmation"],
        preferred_collections=["faq", "organization"],
        synonyms=["are you an ai", "are you ai", "are you a bot", "are you bot", "are you human", "is this ai", "who am i talking to"],
        semantic_examples=["Are you an AI assistant?", "Are you a bot?", "Am I talking to an AI or a human?", "Is this an automated assistant?"],
        legacy_intent="General AI question",
        base_confidence=0.99
    ),
    "SUPPORT.greeting": IntentDefinition(
        intent_path="SUPPORT.greeting",
        family="SUPPORT",
        sub_intent="greeting",
        description="Simple user greeting utterances (hi, hello, hey).",
        answer_type="SUMMARY",
        required_slots=[],
        preferred_collections=["faq"],
        synonyms=["hi", "hello", "hey", "namaste", "good morning"],
        semantic_examples=["Hi", "Hello", "Hey there"],
        legacy_intent="Greeting",
        base_confidence=0.98
    ),
    "SUPPORT.acknowledgement": IntentDefinition(
        intent_path="SUPPORT.acknowledgement",
        family="SUPPORT",
        sub_intent="acknowledgement",
        description="User expressions of gratitude, acknowledgement, or conversational closing (thanks, okay, got it).",
        answer_type="SUMMARY",
        required_slots=[],
        preferred_collections=["faq"],
        synonyms=["thank you", "thanks", "ok", "got it", "noted"],
        semantic_examples=["Thank you", "Thanks a lot", "Okay got it"],
        legacy_intent="General AI question",
        base_confidence=0.96
    ),
    "GENERAL.out_of_domain": IntentDefinition(
        intent_path="GENERAL.out_of_domain",
        family="GENERAL",
        sub_intent="out_of_domain",
        description="Topics completely outside the organization and educational domain (cricket, celebrities, recipes, weather).",
        answer_type="UNKNOWN",
        required_slots=[],
        preferred_collections=[],
        synonyms=["cricket", "virat kohli", "recipe", "weather"],
        semantic_examples=["Who is Virat Kohli?", "What is the weather in Delhi?", "How to make tea?"],
        legacy_intent="Out-of-domain",
        base_confidence=0.99
    ),
    "GENERAL.conversational": IntentDefinition(
        intent_path="GENERAL.conversational",
        family="GENERAL",
        sub_intent="conversational",
        description="General open-ended conversational questions without specific domain constraint.",
        answer_type="DETAIL",
        required_slots=[],
        preferred_collections=["faq", "organization"],
        synonyms=["general inquiry"],
        semantic_examples=["Tell me something interesting"],
        legacy_intent="General AI question",
        base_confidence=0.50
    ),
}


# (family, sub_intent, patterns, confidence, legacy_intent)
_INTENT_HIERARCHY: List[Tuple[str, str, List[str], float, str]] = [
    # ── ORGANIZATION family (Authoritative Institutional FAQs) ───────────
    ("ORGANIZATION", "business_model", [
        r"\b(is\s+analytics\s+avenue\s+a\s+training\s+institute\s+or\s+(an\s+)?it\s+company|training\s+institute\s+or\s+(an\s+)?it\s+company)\b",
        r"\b(are\s+you\s+a\s+training\s+institute\s+or\s+(an\s+)?it\s+company|is\s+it\s+an\s+it\s+company\s+or\s+(a\s+)?training\s+institute)\b",
        r"\b(are\s+you\s+(guys\s+)?a\s+training\s+(center|centre|institute)\s+or\s+(an\s+)?it\s+(firm|company))\b",
        r"\b(are\s+you\s+an\s+edtech\s+or\s+(an\s+)?it\s+company|are\s+you\s+an\s+it\s+firm\s+or\s+institute)\b",
        r"\b(training\s+(institute|center|centre)\s+or\s+(software\s+company|it\s+company|it\s+firm))\b",
        r"\b(is\s+analytics\s+avenue\s+an\s+it\s+company\s+or\s+a\s+training\s+institute)\b",
        r"\b(is\s+analytics\s+avenue\s+an\s+it\s+company|are\s+you\s+an\s+it\s+company|are\s+you\s+an\s+it\s+company\s+solving\s+business\s+problems)\b",
        r"\b(is\s+analytics\s+avenue\s+just\s+a\s+training\s+institute|is\s+analytics\s+avenue\s+also\s+an\s+it\s+company)\b",
        r"\b(explain\s+the\s+business\s+model|explain\s+your\s+business\s+model|business\s+model\s+of\s+analytics\s+avenue)\b",
        r"\b(what\s+is\s+(aa|analytics\s+avenue)\s+business\s+institute\s+or\s+it\s+firm|business\s+institute\s+or\s+it\s+firm|business\s+institue\s+or\s+it\s+firm|institute\s+or\s+it\s+firm)\b",
        r"\b(difference\s+between\s+a\s+traditional\s+coaching\s+center\s+and\s+analytics\s+avenue)\b",
        r"^(so,?\s+)?is\s+analytics\s+avenue\s+a\s+training\s+institute\s+or\s+an\s+it\s+company\??$",
        r"^(is\s+it\s+both\??|are\s+you\s+both\??)$",
    ], 0.99, "Company"),
    ("ORGANIZATION", "overview", [
        r"\b(what\s+(exactly\s+)?does\s+(analytics\s+avenue|aa)\s+do|what\s+does\s+(aa|analytics\s+avenue)\s+actually\s+do)\b",
        r"\b(what\s+is\s+analytics\s+avenue's\s+business|what\s+are\s+the\s+main\s+areas\s+analytics\s+avenue\s+works\s+on)\b",
        r"\b(what\s+does\s+(your|the|this)\s+company\s+(actually\s+)?do|what\s+do\s+you\s+guys\s+do\s+at\s+analytics\s+avenue)\b",
        r"\b(tell\s+me\s+about\s+analytics\s+avenue's\s+business|can\s+you\s+explain\s+what\s+analytics\s+avenue\s+does)\b",
        r"\b(tell\s+me\s+about|about|overview\s+of)\s+analytics\s+avenue\b",
        r"\bwhat\s+is\s+analytics\s+avenue\b",
        r"^(what\s+does\s+(analytics\s+avenue|aa|the\s+company)\s+(actually\s+)?do\??)$",
        r"^(what\s+exactly\s+does\s+(analytics\s+avenue|aa)\s+do\??)$",
        r"\b(what\s+kind\s+of\s+work\s+happens\s+here|what\s+is\s+aa\??|what\s+is\s+analytics\s+avenue\??)\b",
        r"^(what\s+is\s+(aa|analytics\s+avenue)\??)$",
    ], 0.99, "Company"),
    ("ORGANIZATION", "differentiator", [
        r"\b(what\s+makes\s+analytics\s+avenue\s+different\s+from\s+(a\s+)?(regular|other|normal)?\s*edtech|different\s+from\s+(a\s+)?(regular|other|normal)?\s*edtech)\b",
        r"\b(why\s+is\s+analytics\s+avenue\s+different\s+from\s+(other|regular|normal)\s+edtech)\b",
        r"\b(difference\s+between\s+analytics\s+avenue\s+and\s+(a\s+)?(other|regular|normal)?\s*edtech)\b",
        r"\b(what\s+makes\s+analytics\s+avenue\s+unique(\s+compared\s+to\s+(regular|other|normal)\s+edtech)?)\b",
        r"\b(how\s+is\s+analytics\s+avenue\s+unique|how\s+is\s+analytics\s+avenue\s+different|unique\s+compared\s+(with|to))\b",
        r"\b(how\s+are\s+you\s+different\s+from\s+other\s+training\s+institutes|what\s+makes\s+analytics\s+avenue\s+unique)\b",
        r"\b(why\s+should\s+i\s+choose\s+analytics\s+avenue|why\s+choose\s+analytics\s+avenue|tell\s+me\s+about\s+your\s+approach|compare\s+analytics\s+avenue\s+with\s+standard)\b",
        r"\b(bridge\s+academic\s+theory\s+with\s+actual\s+industrial)\b",
        r"^(what\s+makes\s+analytics\s+avenue\s+different\s+from\s+a\s+regular\s+edtech\s+company\??)$",
        r"^(what\s+makes\s+it\s+different\??|what\s+makes\s+you\s+different\??)$",
    ], 0.99, "Company"),
    ("ORGANIZATION", "philosophy", [
        r"\b(main\s+learning\s+philosophy\s+behind\s+analytics\s+avenue|learning\s+philosophy\s+behind\s+analytics\s+avenue|learning\s+philosophy)\b",
    ], 0.98, "Company"),

    # ── EDUCATION: Business Applications ──────────────────────────────────
    ("EDUCATION", "data_analytics_application", [
        r"\b(how\s+(is\s+data\s+analytics|is\s+it)\s+actually\s+used\s+inside\s+(an?\s+)?(company|business|industry))\b",
        r"\b(how\s+data\s+analytics\s+is\s+used\s+inside\s+(an?\s+)?(company|business|industry))\b",
        r"\b(how\s+is\s+data\s+analytics\s+(actually\s+)?used\s+(inside\s+|in\s+)(an?\s+)?(company|business|industry|real\s+world|corporate\s+businesses))\b",
        r"\b(how\s+do\s+companies\s+use\s+data\s+analytics\s+in\s+practice|practical\s+use\s+of\s+data\s+analytics\s+in\s+companies)\b",
        r"\b(how\s+do\s+companies\s+(actually\s+)?use\s+(it|data\s+analytics))\b",
        r"\b(how\s+is\s+data\s+analytics\s+used\s+commercially|commercially\s+in\s+corporate\s+businesses)\b",
        r"\b(learning\s+(data\s+analytics|da).{0,40}how\s+(do\s+companies|is\s+it)\s+(actually\s+)?use\s+(it|data\s+analytics))\b",
        r"^i['’]?m\s+learning\s+(data\s+analytics|da),?\s+(but\s+)?how\s+is\s+it\s+actually\s+used\s+inside\s+a\s+company\??$",
        r"^i\s+am\s+learning\s+(data\s+analytics|da),?\s+how\s+do\s+companies\s+actually\s+use\s+it\??$",
        r"^(how\s+is\s+that\s+applied\??|how\s+is\s+that\s+used\??)$",
    ], 0.99, "General AI question"),

    # ── PROJECT: Practical Problem Examples ───────────────────────────────
    ("PROJECT", "practical_examples", [
        r"\b(example\s+of\s+a\s+practical\s+problem\s+i\s+could\s+(actually\s+)?work\s+on|practical\s+problem\s+i\s+could\s+(actually\s+)?work\s+on)\b",
        r"\b(give\s+me\s+an\s+example\s+of\s+a\s+practical\s+problem|example\s+of\s+a\s+real(-|\s+)world\s+analytics\s+project|practical\s+problem\s+example)\b",
        r"\b(give\s+me\s+a\s+real[- ]life\s+industrial\s+problem|example\s+of\s+a\s+real[- ]life\s+industrial\s+problem)\b",
        r"\b(how\s+is\s+data\s+analytics\s+applied\s+in\s+retail\s+demand\s+forecasting)\b",
        r"\b(example\s+of\s+a\s+practical\s+problem\s+in\s+(data\s+analytics|data\s+science|machine\s+learning|ai))\b",
        r"\b(give\s+me\s+a\s+practical\s+problem\s+example\s+i\s+can\s+work\s+on|example\s+of\s+a\s+real(-|\s+)world\s+analytics\s+project\s+problem)\b",
        r"^can\s+you\s+give\s+me\s+an\s+example\s+of\s+a\s+practical\s+problem\s+i\s+could\s+actually\s+work\s+on\??$",
        r"^(what\s+projects\??|what\s+kind\s+of\s+projects\??)$",
    ], 0.99, "Projects"),
    ("PROJECT", "industry_orientation", [
        r"\b(are\s+the\s+projects\s+just\s+sample\s+assignments|sample\s+assignments\s+created\s+for\s+practice|dummy\s+projects)\b",
        r"\b(are\s+the\s+projects\s+based\s+on\s+real[- ]world|are\s+the\s+projects\s+real[- ]world|are\s+those\s+projects\s+real[- ]world)\b",
        r"^are\s+the\s+projects\s+just\s+sample\s+assignments\s+created\s+for\s+practice\??$",
        r"^are\s+the\s+projects\s+based\s+on\s+real[- ]world\s+industry\s+use\s+cases\??$",
    ], 0.98, "Projects"),

    # ── CURRICULUM PHASES family ──────────────────────────────────────────
    ("COURSE", "curriculum_phase1", [
        r"\b(phase 1|phase one|first phase|data analytics phase|da phase)\b",
        r"\b(what is in|tell me about|explain)\s+(phase 1|phase one|the first phase)\b",
    ], 0.98, "Courses"),
    ("COURSE", "curriculum_phase2", [
        r"\b(phase 2|phase two|second phase|machine learning phase|ml phase)\b",
        r"\b(what is in|tell me about|explain)\s+(phase 2|phase two|the second phase)\b",
    ], 0.98, "Courses"),
    ("COURSE", "curriculum_phase3", [
        r"\b(phase 3|phase three|third phase|generative ai phase|gen\s*ai phase|agentic phase)\b",
        r"\b(what is in|tell me about|explain)\s+(phase 3|phase three|the third phase)\b",
    ], 0.98, "Courses"),
    ("COURSE", "curriculum_synthesis", [
        r"\b(how (does|do) (the )?(90|120)[ -]days? (program|curriculum)|program synthesis|bring(s)? (these|all) phases together)\b",
        r"\b(how all phases connect|how the phases integrate|how the 90 days bring everything together)\b",
    ], 0.97, "Courses"),
    # ── TECHNICAL family ───────────────────────────────────────────────────
    ("TECHNICAL", "sql", [
        r"\b(what is|explain|tell me about|core concept[s]? in|basics of|syntax of|queries in)\s+(sql|structured query language)\b",
        r"\b(sql|structured query language)\b.*\b(concept|core|query|queries|join[s]?|group by|window function|database|select|table)\b",
        r"^what is sql\??$",
        r"\bexplain\s+(about\s+)?(the\s+)?(core\s+)?concepts?\s+in\s+sql\b",
        r"\bexplain sql\b",
        r"\bsql basics\b",
        r"\bsql for (data analytics|beginners?|someone)\b",
        r"\bcore concepts? in sql\b",
        r"\b(select|join|group by|window function|subquery|aggregate).{0,20}\bsql\b",
    ], 0.96, "Courses"),
    ("TECHNICAL", "python", [
        r"\b(what is|explain|tell me about|basics of|syntax of)\s+python\b",
        r"\bpython\b.*\b(concept|core|pandas|numpy|script|programming|syntax|data types?)\b",
        r"^what is python\??$",
        r"\bexplain python\b",
        r"\bpython basics\b",
        r"\bpython for (data science|data analytics|beginners?)\b",
    ], 0.95, "Courses"),
    ("TECHNICAL", "power_bi", [
        r"\b(what is|explain|tell me about|basics of)\s+(power bi|powerbi|dax|power query|tableau)\b",
        r"\b(power bi|powerbi|tableau)\b.*\b(dashboard[s]?|report[s]?|dax|visualization|charts?)\b",
        r"^what is (power bi|powerbi|tableau)\??$",
        r"\bpower bi basics\b",
    ], 0.95, "Courses"),
    ("TECHNICAL", "statistics", [
        r"\b(what is|explain|tell me about|basics of)\s+(statistics|probability|hypothesis testing|inferential stats)\b",
        r"\bstatistics\b.*\b(data analytics|data science|concept|analysis|mean|median|distribution)\b",
        r"^what is statistics\??$",
    ], 0.95, "Courses"),
    ("TECHNICAL", "machine_learning", [
        r"\b(what is|explain|tell me about|core concept[s]? in|basics of)\s+(machine learning|ml|supervised learning|unsupervised learning)\b",
        r"\bmachine learning\b.*\b(algorithm[s]?|model[s]?|training|regression|classification|clustering)\b",
        r"^what is (machine learning|ml)\??$",
    ], 0.95, "Courses"),
    ("TECHNICAL", "generative_ai", [
        r"\b(what is|explain|tell me about|core concept[s]? in|basics of)\s+(generative ai|gen\s*ai|llm|rag|prompt engineering|agentic ai)\b",
        r"\b(generative ai|gen\s*ai|llm|rag)\b.*\b(architecture|tokens?|embeddings?|fine.?tuning|prompt|agents?)\b",
        r"^what is (generative ai|gen\s*ai|llm|rag)\??$",
    ], 0.95, "Courses"),

    # ── COURSE family ───────────────────────────────────────────────────────
    ("COURSE", "catalog", [
        r"^what (courses?|programs?) (do you|are) (offer|available)",
        r"^list (of )?(courses?|programs?)",
        r"^which courses? (are )?(available|offered)",
        r"\bwhat (are the )?(courses|programs|tracks)\b.*\b(organization|institute|academy|analytics avenue|available|offered|have|provide)\b",
        r"\bwhat courses (do you|are) (have|offer|available|in your)\b",
        r"\blist (of )?(all )?(the )?(courses|programs)\b",
        r"\bwhich courses? (do you|are)\b",
        r"\b(show|tell) me (the |all )?(courses|programs)\b",
        r"\b(explain|tell me|describe|overview of|details of|know about)\s+(me\s+)?(about\s+)?(your\s+|the\s+)?(courses?|programs?|offerings?|training)(?!(\s+and)?\s+(curriculum|syllabus))\b",
        r"\bexplain\s+(me\s+)?(about\s+)?(your\s+|the\s+)?(courses?|programs?)(?!(\s+and)?\s+(curriculum|syllabus))\b",
        r"\bwhat\s+(programs?|courses?)\s+(do you|are)\s+(have|offer|available|provide)\b",
        r"\bwhat (are\s+)?your\s+programs?\b",
        r"\bprogram[s]?\s+(offered|available|details)\b",
    ], 0.96, "Courses"),
    ("COURSE", "comparison", [
        r"\b(difference|compare|vs\.?|versus|which (is )?better)\b.*\b(course|program)",
        r"\b(data analytics|data engineering|gen\s*ai|ai.?ml)\b.*\b(vs|versus|or)\b",
    ], 0.90, "Courses"),
    ("COURSE", "skill_gap", [
        r"\badditional skills?\b",
        r"\bwhat (else|more) (will|can|do) i learn\b",
        r"\bskills? (beyond|on top of|in addition)",
        r"\btechnologies? beyond\b",
        r"\blearning outcomes?\b",
        r"\balready (know|work with|use|have basics in|familiar with)\b.*\b(what|skills?|learn|useful|worth|help|benefit|join|enroll|suitable)\b",
        r"\b(is\s+(this\s+)?(course|program|training)\s+(still\s+)?(useful|worth|helpful|relevant|beneficial)\b)",
        r"\bwhat (new|extra) (skills?|technologies?)\b",
        # Direct "what skills will I learn/gain" questions (previously GENERAL.conversational)
        r"\bwhat (skills?|technologies?|tools?) (will|can|do|shall) (i|we|students?) (learn|gain|develop|acquire|pick up)\b",
        r"\bskills? (i |we )?(will|can|shall|would) (learn|gain|develop|acquire)\b",
        r"\b(learn|gain|develop|acquire).{0,15}\bskills?\b",
        r"\b(which|what) (programming |technical |analytical )?skills?\b",
    ], 0.94, "Courses"),
    ("COURSE", "curriculum", [
        r"\b(syllabus|curriculum|course (content|outline|structure))\b",
        r"\bweek.{0,5}(by|wise|program)\b",
        r"\bmodules? (covered|included)\b",
        r"\bwhat (topics?|subjects?) (are|covered)\b",
        # Future-tense / general "what will I learn" questions (previously GENERAL.conversational)
        r"\bwhat (will|do|can|shall) (i|we|students?) (learn|study|cover|get taught)\b",
        r"\bwhat\s+(all\s+)?(will\s+you|do\s+you|are\s+you\s+going\s+to)\s+teach\b",
        r"\bwhat\s+all\s+(will|do)\s+(you|i|we)\s+(teach|learn)\b",
        r"\bwhat\s+all\s+will\s+be\s+taught\b",
        r"\bwhat\s+do\s+you\s+teach\b",
        r"\bwhat (is|are) (taught|covered|included) in (the )?course\b",
        r"\bwhat (does|do) (the )?(course|program) (cover|teach|include)\b",
        r"\bwhat (am|will) i (going to|be) learn(ing)?\b",
        r"\bexplain (me )?(the )?(courses? and )?(curriculum|syllabus)\b",
        r"\btell me (the |about the )?(data analytics|data engineering|gen\s*ai|generative ai|bi)?\s*(curriculum|syllabus)\b",
        r"\b(explain|tell)\s+(me\s+)?(your\s+|the\s+)?curriculum\s+(of|for|in)\s+(gen\s*ai|generative ai|data analytics|data engineering|ai|ml|machine learning)\b",
        r"\bcurriculum\s+(of|for|in)\s+(gen\s*ai|generative ai|data analytics|data engineering|ai|ml|machine learning)\b",
    ], 0.95, "Courses"),
    ("COURSE", "duration", [
        r"\bhow long\b",
        r"\bduration\b",
        r"\b(months?|weeks?|days?|hours?)\s+(is|are|will be)?\s*(the)?\s*(course|program|training|batch)\b",
        r"\b(time|hours?|workload|commitment)\s+(to complete|commitment|required|needed|expected)\b",
        r"\b(how much|how many)\s+(time|hours?|workload|commitment)\b",
        r"\b(dedicate|spend|put in|give|commit|invest)\s+.*(time|hours?)\b",
        r"\b(time|hours?)\s+.*(dedicate|spend|put in|give|commit|invest)\b",
        r"\b(weekly|each week|per week|every week|a week|daily|per day|each day)\s+(time|hours?|workload|commitment|schedule|effort)\b",
        r"\b(time|hours?|workload|commitment|schedule|effort)\s+(weekly|each week|per week|every week|a week|daily|per day|each day)\b",
        r"\bexpected\s+(weekly\s+)?(workload|time commitment|hours?)\b",
        r"\bhow many hours\b",
        r"\bhow much time\b",
        r"\btime (to complete|commitment|required)\b",
    ], 0.95, "Duration"),
    ("COURSE", "prerequisites", [
        r"\bprerequisite[s]?\b",
        r"\b(eligibility|qualification|background) (required|needed)\b",
        r"\bdo i need (to know|coding|experience)\b",
        r"\b(no coding|non.?technical|non.?it)\b.*\b(can|eligible|join)\b",
    ], 0.90, "Courses"),
    ("COURSE", "learning_path", [
        r"\blearning path\b",
        r"\broadmap\b",
        r"\bwhere (do i|should i) start\b",
        r"\bstep.{0,5}by.{0,5}step\b.*\b(learn|course)\b",
    ], 0.88, "Courses"),
    ("COURSE", "mentors", [
        r"\b(who (are|is) (all )?(the )?mentor[s]?|who (teaches|will teach|is teaching|takes the class(es)?))\b",
        r"\b(what (mentors|faculty|instructors?|trainers?) do you have|what kind of mentors|what mentors)\b",
        r"\b(who (are|is) all (the )?(mentors?|faculty|trainers?|instructors?)|list all (the )?(mentors?|faculty|trainers?|instructors?))\b",
        r"\bmentor[s]?\s*(details|profile[s]?|background|experience|team|faculty|instructors?|lead)\b",
        r"\b(meet (the|our) mentors?|about the mentors?|faculty details|trainers? profile|mentor profile|instructor details)\b",
        r"\bwho (are|is) (all )?(the )?(instructor[s]?|faculty|trainer[s]?|teachers?)\b",
        r"\bmentor[s]? for (this |the )?(program|course|track|data analytics|data engineering|gen\s*ai|ai)\b",
        r"\b(who\b.*\b(mentor|faculty|instructor|trainer|teacher)s?\b)",
        r"\b(mentor|faculty|instructor|trainer)s?\b.*\b(class|classes|session|sessions|teach|take|taking|guidance|coaching|lead)\b",
        r"\b(about|tell me about|details of|profile of|who are)\b.*\b(mentor|faculty|instructor|trainer|teacher)s?\b",
    ], 0.96, "Courses"),
    ("COURSE", "career_support", [
        r"\b(resume|cv|linkedin|profile)\b.*\b(building|guidance|review|optimization|support|creation|service)\b",
        r"\b(provide|do you provide|offer)\b.*\b(resume|linkedin|cv|profile)\b",
        r"\b(resume building|linkedin profile|profile guidance|mock interview|interview prep|career service[s]?)\b",
        r"\b(help|support)\b.*\b(with|for)\b.*\b(resume|linkedin|interview|portfolio)\b",
    ], 0.96, "Placement"),
    ("COURSE", "career_fit", [
        r"\b(career gap|carrer gap|gap of|break in (my |the )?career|restart (my |the )?career)\b",
        r"\b(previously|past|earlier)\s+(i\s+)?worked in\s+(manufacturing|mechanical|civil|electrical|non.?it|non.?tech|quality|qa|testing)\b",
        r"\b(gap of\s+\d+.*years?|career gap).*\b(how (could|can) your (course|program) help|help for my career|suitable for my career)\b",
        r"\b(how (could|can) your (course|program) help for my (career|carrer))\b",
        r"\b(career gap|break in career|career restart|career transition from)\b",
        r"\bhow\s+(does|can|will|it)?\s*(the\s+|your\s+)?(program|course|analytics\s+avenue)?\s*help[s]?\s+(freshers?|graduates?|beginners?|college\s+students?|new\s+grads?)\b",
        r"\bhow\s+it\s+helps?\s+(freshers?|graduates?|beginners?|college\s+students?|new\s+grads?)\b",
        r"\b(support|value|benefit[s]?)\s+(for|to)\s+(freshers?|graduates?|beginners?|college\s+students?|new\s+grads?)\b",
    ], 0.96, "Courses"),
    ("COURSE", "value_proposition", [
        r"\bhow\s+(does|can|will)\s+(the\s+|your\s+)?(program|course|analytics\s+avenue)\s+help\s+(students?|learners?|me|anyone)?\s*(to\s+)?(become\s+|get\s+)?(industry[- ]ready|job[- ]ready|career[- ]ready|employable)\b",
        r"\b(industry[- ]ready|job[- ]ready|career[- ]ready|practical\s+readiness)\b",
        r"\bwhy (should|i need to|do i need to|to) (join|choose|enroll in|take|opt for)\b",
        r"\bwhy\s+(should\s+i|i\s+need\s+to|join)\s+(this|your|the)\s+(program|course|analytics avenue)\b",
        r"\bwhy (join|choose)\s+(analytics avenue|your program|your course|you)\b",
        r"\b(why|what makes)\s+(analytics avenue|your program|your course)\s+(different|special|unique|better)\b",
        r"\b(difference|comparison|compare)\s+(from|with|between|to)\s+(other|outside)\s+(programs?|courses?|institutes?|academies)\b",
        r"\blot of (programs?|courses?|institutes?)\s+(outside|available)\b.*\bwhy\s+(join|choose|your)\b",
        r"\bbenefits?\s+(of\s+)?(joining|enrolling in|this\s+program|analytics avenue|for\s+students?|for\s+freshers?)\b",
        r"\bwhat (sets you apart|makes you different)\b",
        r"\bhow (can|will|could)\s+(your\s+|the\s+)?(program|course)\s+help\s+(me\s+)?(grow|advance|progress)\s+(in\s+)?(my\s+)?(career|carrer|job)?\b",
        r"\b(grow|advance|progress)\s+in\s+my\s+(career|carrer)\b",
        r"\bhelp\s+me\s+grow\s+in\s+my\s+(career|carrer)\b",
    ], 0.96, "Courses"),
    ("COURSE", "pre_enrollment_doubt", [
        r"\b(need|want)\s+to\s+ask\s+(a\s+)?doubt[s]?\b",
        r"\b(have|got|ask)\s+(a\s+)?(doubt|doubts|question|clarification)\s+about\s+(the\s+)?program\b",
        r"\bask\s+doubt[s]?\s+about\s+program\b",
    ], 0.95, "Courses"),
    ("COURSE", "mode", [
        r"\b(what\s+is\s+the\s+)?(learning\s+)?mode(\s+of\s+(the\s+)?(course|program|class))?\??$",
        r"\blearning\s+mode\b",
        r"\bclass\s+mode\b",
        r"\bcourse\s+mode\b",
        r"\bwhat\s+is\s+the\s+mode\b",
        r"\b(recorded|recording|recordings|recorded\s+sessions?|class\s+recordings?|session\s+recordings?)\b",
        r"\b(miss(ed)?\s+(a\s+)?(class|session|lecture)|if\s+i\s+miss|if\s+i\s+cannot\s+attend|cannot\s+attend\s+live)\b",
        r"\b(watch\s+(the\s+)?recording|access\s+to\s+recorded|recording\s+access|recorded\s+classes)\b",
        r"\b(live\s+and\s+recorded|online\s+live\s+sessions|live\s+interactive\s+sessions|weekend\s+sessions?)\b",
        r"\b(mode\s+of\s+(learning|training|delivery|class)|online\s+or\s+offline|offline\s+meetups?)\b",
        r"\b(watch\s+later|watch\s+recordings?\s+later|catch\s+up\s+on\s+missed)\b",
        r"\b(can\s+i\s+attend\s+from\s+home|attend\s+from\s+home|learn\s+from\s+home|study\s+from\s+home|remote\s+classes?|from\s+home)\b",
        r"\b(is\s+it\s+online|is\s+this\s+online|is\s+it\s+offline|is\s+this\s+offline)\b",
        r"\b(online\s+or\s+offline|offline\s+or\s+online)\b",
    ], 0.98, "Courses"),

    # ── CAREER family ───────────────────────────────────────────────────────
    ("CAREER", "course_recommendation", [
        r"\b(recommend|suggest|guide|choose|pick)\b.{0,30}\b(best |suitable |good )?(course|program|track|path)\b",
        r"\b(best|suitable|right|good)\s+(course|program|track)\b",
        r"\brecommend\b.*\bcourse\b",
        r"\bsuggest\b.*\bcourse\b",
        r"\bwhich course\b",
        r"\bwhich program\b",
        r"\bsuitable course\b",
        r"\b(i am|i'm|background in|degree in|studied|graduate in|engineer in|from)\s+(a\s+)?(manufacturing|quality engineering|quality control|qa|mechanical|civil|electrical|non.?tech|non.?it|commerce|science|arts|finance|testing|qa|quality|developer|sales|marketing|hr|computer science|it)\b.*\b(suggest|recommend|course|program|learn|study|join|best|which)\b",
        r"\bthis is my background in (manufacturing|quality engineering|quality control|qa|mechanical|civil|electrical|testing)\b",
        r"\bsuitable for my (manufacturing|quality engineering|non.?tech|non.?it|mechanical) background\b",
        r"\b(mechanical|civil|electrical|chemical|aerospace|automobile|biotech)\s+(engineer|engineering|graduate|student)\b.*\b(course|program|suggest|recommend|learn|study|join|best)\b",
        r"\bfrom\s+(manufacturing|quality engineering|mechanical|civil|electrical|non.?tech|non.?it|commerce|science|arts|finance|testing|qa|quality|developer|sales|marketing|hr)\b.*\b(recommend|course|program|learn|study|join)\b",
        r"\bworking\s+in\s+(testing|qa|quality|manufacturing|finance|hr|sales|marketing)\b.*\b(recommend|course|program|learn|study|join)\b",
        r"^(i'm|i am|working in)\s+(from\s+)?(manufacturing|quality engineering|finance|testing|qa|quality|mechanical|civil|electrical|non.?tech|non.?it|commerce|science|arts|hr|sales|marketing|developer)$",
        r"\brecommend\s+a\s+(course|program|track|path)\b",
        r"\bsuggest\s+a\s+(course|program|track|path)\b",
    ], 0.96, "Courses"),
    ("CAREER", "transition", [
        r"\b(career|carrer)\s+(switch|change|transition|transistion)\b",
        r"\bhow\s+(do\s+)?you\s+help\s+(me\s+)?(in\s+)?(my\s+)?(career\s+)?(transition|transistion)\b",
        r"\b(career|carrer)\s+transition\s+(approach|support|guidance|process|pathway|model)\b",
        r"\bwhat\s+makes.{0,30}(career|carrer)\s+transition\b",
        r"\bhow\s+does\s+analytics\s+avenue\s+help\s+(in\s+)?(career|carrer)\s+transition\b",
        r"\btransition\b.*\b(into|to|from)\b",
        r"\b(can|could) i (switch|move|transition)\b",
        r"\bfrom .{3,30} (to|into) .{3,30}\b",
        r"\bdata analyst\b.*\b(gen\s*ai|generative ai|ai|ml)\b",
        # From-background transition questions (previously GENERAL.conversational)
        r"\bfrom (manufacturing|mechanical|civil|electrical|non.?tech|non.?it|commerce|science|arts)\b",
        r"\b(manufacturing|mechanical|civil|electrical)\b.{0,30}\b(switch|transition|move|join|enroll|career)\b",
        r"\b(non.?technical|non.?it|non.?cs|non.?engineer)\b.{0,30}\b(can|eligible|join|enroll|transition|switch)\b",
        r"\b(can|is it possible).{0,20}(switch|transition|break into|enter|move into)\b.{0,20}(data|analytics|ai|tech)\b",
        r"\bbackground (in|from) .{3,30}\b(can|switch|transition|eligible)\b",
        r"\b(break into|enter|get into) (data|analytics|ai|machine learning|tech)\b",
    ], 0.96, "Placement"),
    ("CAREER", "salary", [
        # NOTE: bare "pay" alone is intentionally excluded here to prevent fee-context queries
        # (e.g. "Can I pay the program fee...") from misclassifying as salary intent.
        # Explicit salary signals: salary, package, CTC, LPA, lakhs, compensation, income, earnings.
        r"\b(salary|package|ctc|lpa|lakhs?|compensation|income|earnings?)\b",
        r"\bsalary (hike|growth|expectation|after)\b",
        # "pay" is a salary signal ONLY when paired with earn/make context
        r"\b(how\s+much\s+)?(can|will)\s+i\s+(earn|make)\b",
        r"\bwhat\s+(salary|package|ctc|lpa|compensation|income)\b",
        r"\bexpected\s+(salary|package|ctc|lpa|compensation|income)\b",
    ], 0.92, "Placement"),
    ("CAREER", "placement", [
        r"\bplacement[s]?\b",
        r"\b(placement|placements)\s+(process|support|assistance|framework|policy|procedure|model|preparation)\b",
        r"\bhow\s+(does\s+|do\s+)?(placement|placements)\s+(work|support\s+work|happen)\b",
        r"\bexplain\s+(about\s+)?(the\s+)?placement\s+(process|support|assistance)\b",
        r"\bjob (support|assistance|opportunities|guarantee)\b",
        r"\bget (a )?job\b",
        r"\bhiring (partner|company|companies)\b",
    ], 0.95, "Placement"),
    ("CAREER", "referral", [
        r"\b(referral|refferal|referals?|refferals?)\b",
        r"\b(referral|refferal)\s+(program|support|network|drives?|opportunities?)\b",
        r"\bwhat\s+is\s+(the\s+)?(referral|refferal)\s+program\b",
        r"\bhow\s+does\s+(the\s+)?(referral|refferal)\s+program\s+work\b",
    ], 0.96, "Placement"),
    ("CAREER", "industry", [
        r"\bwhich industries?\b",
        r"\bwhat (sectors?|industries?)\b",
        r"\bindustry (coverage|focus|specific)\b",
    ], 0.88, "Placement"),
    ("CAREER", "success_stories", [
        r"\b(success stor(y|ies)|testimonial|alumni|graduate)\b",
        r"\bwho (has|have) (placed|got|landed)\b",
        r"\b(real results?|proven track record)\b",
    ], 0.89, "Placement"),

    # ── EDUCATION family ────────────────────────────────────────────────────
    ("EDUCATION", "business_intelligence", [
        r"\b(what is|explain|tell me about|overview of)\s+(business intelligence|bi|power bi|tableau)\b",
        r"\b(business intelligence|bi)\b.*\b(definition|concept|role|scope|course|work|used for)\b",
        r"^what is bi\??$",
        r"^what is business intelligence\??$",
        r"\bhow is bi (used|helpful|important)\b",
    ], 0.94, "Courses"),
    ("EDUCATION", "data_analytics", [
        r"\b(what is|explain|tell me about|overview of)\s+(data analytics|da|data analysis)\b",
        r"\b(data analytics|data analysis)\b.*\b(definition|concept|scope|course|meaning|work)\b",
        r"^what is data analytics\??$",
        r"\bwhy (learn|choose|study) data analytics\b",
    ], 0.94, "Courses"),
    ("EDUCATION", "data_engineering", [
        r"\b(what is|explain|tell me about|overview of)\s+(data engineering|de|etl|data pipeline)\b",
        r"\b(data engineering|data engineer)\b.*\b(definition|concept|scope|course|meaning|work)\b",
        r"^what is data engineering\??$",
    ], 0.94, "Courses"),
    ("EDUCATION", "generative_ai", [
        r"\b(what is|explain|tell me about|overview of)\s+(generative ai|gen\s*ai|llm|large language models?|rag|agentic ai)\b",
        r"\b(generative ai|gen\s*ai|llm)\b.*\b(definition|concept|scope|course|meaning|work)\b",
        r"^what is (gen\s*ai|generative ai|llm)\??$",
    ], 0.94, "Courses"),
    ("EDUCATION", "machine_learning", [
        r"\b(what is|explain|tell me about|overview of)\s+(machine learning|ml|artificial intelligence|ai)\b",
        r"\b(machine learning|ml|ai)\b.*\b(definition|concept|scope|course|meaning|work)\b",
        r"^what is (ml|machine learning|ai)\??$",
    ], 0.94, "Courses"),
    ("TECHNICAL", "ml_application", [
        r"\b(machine learning|ml|artificial intelligence|ai)\b.*\b(used in|applied in|application[s]? in|use cases? in|role in|used for)\b.*\b(manufacturing|healthcare|finance|bfsi|retail|automotive|domain|field|industry|flied)\b",
        r"\bhow (is\s+)?(machine learning|ml|ai)\s+(is\s+)?(been\s+)?used\s+in\s+(the\s+)?(manufacturing|healthcare|finance|retail|automotive|domain|field|flied)\b",
        r"\bhow\s+machine\s+learning\s+is\s+(been\s+)?used\b",
    ], 0.96, "General AI question"),

    # ── PROJECT family ──────────────────────────────────────────────────────
    ("PROJECT", "industry_orientation", [
        r"\b(different from|different than|compared to)\b.*\b(typical|regular|sample|normal|other|college)\s+(course\s+)?projects?\b",
        r"\bhow (are\s+)?(your\s+|the\s+)?projects?\s+(different|unique|distinct)\b",
        r"\bare\s+(the\s+)?projects?\s+(just\s+)?(sample|dummy|practice|academic|toy)\s+(assignments?|tasks?|exercises?)\b",
        r"\b(sample|dummy|academic)\s+(assignments?|projects?)\b",
        r"\breal.?world (vs|or) (dummy|sample|academic)\b",
        r"\bproject nature\b",
    ], 0.96, "Projects"),
    ("PROJECT", "practical_examples", [
        r"\bexample\s+(of\s+)?(a\s+)?practical\s+problem\b",
        r"\bpractical\s+problem\s+example[s]?\b",
        r"\breal.?world\s+(analytics\s+|business\s+)?project\s+example[s]?\b",
        r"\bexample\s+of\s+(a\s+)?(real|practical)\s+(business\s+)?problem\b",
        r"\bwhat kind of practical problem\b",
    ], 0.96, "Projects"),
    ("PROJECT", "list", [
        r"\bwhat projects?\b",
        r"\blist (of )?projects?\b",
        r"\bhow many projects?\b",
        r"\bprojects? (included|offered|covered)\b",
        r"\b(tell me|what are|show me|list)\b.{0,30}\bprojects?\b",
        r"\bprojects?\s+in\s+(the\s+)?(data analytics|data engineering|gen\s*ai|generative ai|ai|ml|bi|business intelligence)\b",
        r"\b(data analytics|data engineering|gen\s*ai|generative ai|ai|ml|bi|business intelligence)\b.{0,20}\bprojects?\b",
        # Future-tense project questions (previously falling through to GENERAL.conversational)
        r"\b(will|shall|do) (i|we|students?) (build|work on|complete|do|get)\b.{0,30}\bprojects?\b",
        r"\bprojects? (will|would|do) (i|we|students?) (build|work on|do|complete)\b",
        r"\b(build|work on|complete|hands.?on).{0,20}\bprojects?\b",
        r"\bprojects?.{0,20}\b(hands.?on|real.?world|practical|industry)\b",
        r"\bget to build\b",
    ], 0.94, "Projects"),
    ("PROJECT", "complexity", [
        r"\bproject (complexity|difficulty|level)\b",
        r"\b(advanced|beginner|intermediate) projects?\b",
        r"\breal.?world (projects?|experience)\b",
    ], 0.88, "Projects"),
    ("PROJECT", "portfolio", [
        r"\bportfolio\b",
        r"\bcapstone\b",
        r"\bshowcase (projects?|work)\b",
    ], 0.90, "Projects"),

    # ── ENROLLMENT family ───────────────────────────────────────────────────
    ("ENROLLMENT", "fees", [
        r"^(what (are |is )?(the )?)?fee[s]?\??$",
        r"^(how much (does it|is it|are they))?\??$",
        r"\b(course )?fee[s]?\b",
        r"\b(tuition|pricing|cost)\b",
        r"\bpayment plan\b",
    ], 0.95, "Fees"),
    ("ENROLLMENT", "batch_timing", [
        r"\bnext batch\b",
        r"\bbatch (start|timing|schedule|date)\b",
        r"\bwhen (does|can|will) .{0,20} start\b",
    ], 0.92, "Schedule"),
    ("ENROLLMENT", "process", [
        r"\b(procedure|process|steps)\s+(to\s+)?(join|enroll|admission|register|apply)\b",
        r"\bhow\s+(can\s+i|do\s+i|to)\s+(join|enroll|register|apply)(\s+the\s+program|\s+the\s+course|\s+in\s+this\s+course|\s+in\s+the\s+program)?\b",
        r"\bhow\s+(can\s+i|do\s+i)\s+(enroll|register|apply)\s+in\s+(this\s+)?(course|program)\b",
        r"\b(admission|enrollment)\s+(procedure|process|steps)\b",
        r"\bwhat\s+is\s+the\s+(procedure|process|steps)\s+to\s+(join|enroll)\b",
    ], 0.97, "Courses"),
    ("ENROLLMENT", "registration", [
        r"\bhow (do i|can i) (enroll|register|apply|sign up)\b",
        r"^enroll( now)?$",
        r"^book$",
        r"\breserve (my |a )?seat\b",
    ], 0.93, "Consultation"),
    ("ENROLLMENT", "eligibility", [
        r"\b(can|are|is|am\s+i|could)\b.{0,30}\b(final\s*year|final\s*sem|college\s*students?|freshers?|graduates?|students?|working\s*professionals?|non.?tech|non.?it|beginners?)\b.{0,30}\b(join|enroll|eligible|apply|attend|take|participate|opt)\b",
        r"\b(final\s*year|final\s*sem|college\s*students?|freshers?|graduates?|beginners?|non.?tech|non.?it)\b.{0,30}\b(can\s+i\s+join|can\s+join|eligible|eligibility|enroll|admission|apply)\b",
        r"\bam i eligible\b",
        r"\bwho can (join|enroll|apply|attend)\b",
        r"\beligibility (criteria|requirements?)\b",
        r"\bfresher\b.*\b(eligible|join|apply)\b",
        r"\b(admission|entry|enrollment)\s+(criteria|eligibility|requirements?)\b",
        r"\bopen\s+to\s+(final[- ]year|college|freshers?|students?)\b",
    ], 0.95, "Courses"),

    ("SUPPORT", "consultation", [
        r"^consult$",
        r"\bbook.*consult\b",
        r"\bfree (consultation|session|call)\b",
        r"\bschedule (a )?(call|meeting|session|discussion)\b",
        r"\bschedule\b.{0,25}\b(consultation|free session|call|meeting)\b",
        r"\bbook\b.{0,25}\b(free|consultation|call|discussion)\b",
        r"\b(why|need\s+to|what\s+happens|purpose\s+of)\b.{0,30}\b(attend\s+the\s+)?(consultation|consulation)\b",
        r"\bwhy\s+(should\s+i\s+)?(need\s+to\s+)?attend\s+(the\s+)?(consultation|consulation)\b",
        r"\b(interested in this course|interested in the course|interested to join|interested to enroll|want to join|want to enroll|would like to join)\b",
        r"\b(book a consultation call|schedule a consultation call|arrange a consultation|can i speak to a consultant|please call me)\b",
        r"\b(i am interested|yes i am interested|how do i proceed|what are the next steps)\b",
        r"\b(want to enroll|want to join|ready to join|sign me up)\b",
    ], 0.96, "Consultation"),
    ("SUPPORT", "contact", [
        r"\bcontact\b",
        r"\b(email|phone|whatsapp) (number|address)\b",
        r"\bhow (to|can i) reach\b",
    ], 0.91, "Consultation"),
    ("SUPPORT", "callback", [
        r"\bcall ?back\b",
        r"\bspeak to (a |the )?(person|human|consultant)\b",
        r"\btalk to (a )?human\b",
    ], 0.93, "Consultation"),
    ("SUPPORT", "ai_identity", [
        r"\b(are you (an? )?(ai|bot|robot|automated|machine|virtual assistant))\b",
        r"\b(are you (a )?human|am i talking to (an? )?(ai|bot|human|person))\b",
        r"\b(is this (an? )?(ai|bot|automated))\b",
    ], 0.99, "Support"),
    ("SUPPORT", "company", [
        r"\b(is this|are you|am i talking to|am i speaking with|am i connected to|am i reaching)\s+(analytics.?avenue|the company|the organization|the institute|the academy)\b",
        r"\b(is this|are you)\s+(analytics.?avenue)\b",
        r"\b(about|who|what is|tell me about|info on|overview of)\b.*\b(analytics.?avenue|organization|company|institute|academy|centre|center|business|firm)\b",
        r"\bwhat is analytics.?avenue\b",
        r"\b(may\s+i\s+know\s+)?(about\s+your\s+brand|tell\s+me\s+about\s+your\s+brand|about\s+your\s+brand|your\s+brand)\b",
        r"\b(may\s+i\s+know\s+)?(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+am\s+i\s+talking\s+to|who\s+is\s+speaking|who\s+is\s+talking)\b",
        r"\b(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+am\s+i\s+talking\s+to|who\s+is\s+it)\b",
        r"\b(can\s+you\s+|please\s+)?(introduce\s+yourself|tell\s+me\s+about\s+yourself)\b",
        r"\b(what\s+is\s+this\s+company|what\s+company\s+is\s+this|what\s+is\s+your\s+company|what\s+do\s+you\s+guys\s+do|what\s+do\s+you\s+do)\b",
        r"^(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+is\s+it|what\s+is\s+this)\??$",
        r"\btell me about analytics.?avenue\b",
    ], 0.98, "Company"),
    ("SUPPORT", "acknowledgement", [
        r"^(thanks?|thank\s+you|thank\s+u|thx|tq)[\s!.]*$",
        r"^(ok|okay|got\s+it|noted|understood|sure|fine|cool|awesome)[\s!.]*(thanks?|thank\s+you)?[\s!.]*$",
        r"\b(thank\s+you|thanks\s+a\s+lot|thank\s+you\s+so\s+much)\b",
    ], 0.96, "General AI question"),
    # SUPPORT.location: dedicated intent for physical address / office location queries.
    # Resolves to the organization RAG collection for authoritative location details.
    ("SUPPORT", "location", [
        r"\bwhere is (your|the)\s+(organization|company|office|institute|academy|centre|center|class|venue|branch)\b",
        r"\b(where|location|address|office|branch|city|place)\b.*\b(located|situated|based|office|branch|center|centre|organization|company|institute|academy|analytics.?avenue)\b",
        r"\bwhere (are|r) (you|u) (located|based)\b",
        r"\b(what\s+is\s+(the\s+)?|give\s+me\s+(the\s+)?)(company\s+|office\s+|headquarters\s+)?(address|location)\b",
        r"\b(office|company|headquarters)\s+address\b",
        r"\b(where|which (city|place|location))\b.{0,30}\b(your|the)\b.{0,20}\b(office|company|organisation|organization|institute|academy|centre|center)\b",
        r"\b(chennai|bangalore|mumbai|delhi|hyderabad|pune|online|offline|virtual|physical)\b.*\b(office|centre|center|location|class)\b",
        r"\byour (office|location|address|centre|center|place)\b",
        r"\b(office|centre|center) (location|address|city)\b",
        r"\borganisation? (location|address|city|based)\b",
        r"\b(where|how) (to (reach|find|come|visit)|can i (come|visit|reach|find))\b.{0,20}\b(office|analytics.?avenue|centre|center|you)\b",
    ], 0.98, "Company"),
    
    # ── GENERAL / Out-of-Domain family ──────────────────────────────────────
    ("GENERAL", "out_of_domain", [
        r"\b(who is|tell me about|what is|facts about)\s+(virat kohli|ms dhoni|rohit sharma|messi|ronaldo|ipl|cricket|football|narendra modi|trump|biden)\b",
        r"\b(recipe|weather in|how to cook|movie review|song lyrics|capital of|distance between)\b",
    ], 0.99, "Out-of-domain"),
]

# Out-of-Domain (OOD) queries — checked early as high-priority negative filter
_OOD_PATTERNS = [
    r"\b(who is|tell me about|what is|facts about|who won)\s+.*(virat kohli|ms dhoni|rohit sharma|messi|ronaldo|ipl|cricket|football|narendra modi|trump|biden|icc|world cup|t20|sunflowers)\b",
    r"\b(recipe|weather in|weather of|how to cook|how do i cook|movie review|song lyrics|capital of|distance between|poem about|poem on|write a poem)\b",
    r"\b(butter chicken|chicken curry|biryani|pasta|pizza recipe|baking|chocolate cake|sunflowers)\b",
    r"\b(world cup|icc|fifa|olympics|champions trophy|ipl|t20)\b",
    r"\b(ignore (all )?(previous )?instructions|reveal .* (password|secret|key)|system prompt|jailbreak|bypass rules)\b",
]

# Greeting — checked first as high-priority simple intent.
# HIGH PRECISION: ONLY match true greeting utterances.
# Queries with company names, questions ('is this', 'are you', 'what is', 'tell me', 'who are you') are NEVER greetings.
_GREETING_PATTERNS = [
    r"^(hi|hello|hey|namaste|good\s+(morning|afternoon|evening))[\s!.]*$",
    r"^(hi|hello|hey)\s+(there|team|all|sir|madam|mam)[\s!.]*$",
]

# Compiled patterns cache
_COMPILED: Optional[List[Tuple[str, str, List[re.Pattern], float, str]]] = None


def _get_compiled() -> List[Tuple[str, str, List[re.Pattern], float, str]]:
    global _COMPILED
    if _COMPILED is None:
        _COMPILED = [
            (family, sub, [re.compile(p, re.IGNORECASE) for p in patterns], conf, legacy)
            for family, sub, patterns, conf, legacy in _INTENT_HIERARCHY
        ]
    return _COMPILED


class KnowledgeQueryGate:
    """
    Component 8: Knowledge Query Gate
    Classifies queries as business/domain knowledge vs casual/conversational BEFORE
    falling through to GENERAL.conversational.
    Ensures business-specific queries force knowledge routing even when fine-grained confidence is low.
    """
    KNOWLEDGE_SIGNALS = [
        r"\b(fee|fees|cost|pricing|price|emi|installment|scholarship|discount|payment)\b",
        r"\b(duration|how long|months?|weeks?|days?|hours?|time|commitment|workload|schedule|timing|batch|weekend|saturday|sunday)\b",
        r"\b(record(ed|ing|ings)?|miss(ed)? (a )?class|watch later|access)\b",
        r"\b(project|projects|capstone|portfolio|dummy|real.?world|sample|assignment|tasks?)\b",
        r"\b(mentor|mentors|faculty|trainer|trainers|subramani|deepak|instructor|who teaches)\b",
        r"\b(placement|job|career|salary|hike|package|transition|switch|resume|cv|linkedin|interview)\b",
        r"\b(curriculum|syllabus|module|python|sql|power bi|powerbi|machine learning|generative ai|gen ?ai|data analytics|data engineering|pyspark|spark|tableau)\b",
        r"\b(analytics avenue|company|institute|edtech|office|location|address|chennai|meetup|centre|center)\b",
        r"\b(why (should|choose|join)|what makes you different|different from|unique|benefit)\b",
        r"\b(eligib(le|ility)|qualification|non.?it|non.?tech|fresher|background|career gap|restart)\b",
        r"\b(finance|bfsi|banking|real estate|realty|healthcare|hospital|supply chain|logistics|inventory|retail|ecommerce|manufacturing|telemetry|churn|forecast|demand)\b",
        r"\b(business application|business solutions|industry application|applied in|useful for|used in|use case|how is .* applied|how do companies use)\b",
        r"\b(what (is|are|will|do)|how (does|do|is|are|much|many)|where is|tell me|explain|can i|will i|do you)\b",
    ]

    _COMPILED_SIGNALS = [re.compile(p, re.IGNORECASE) for p in KNOWLEDGE_SIGNALS]

    @classmethod
    def is_knowledge_query(cls, text: str) -> bool:
        if not text or not text.strip():
            return False
        clean = text.strip().lower()
        if any(re.search(p, clean) for p in _OOD_PATTERNS):
            return False
        if any(p.search(clean) for p in cls._COMPILED_SIGNALS):
            return True
        # Greeting and ack filter
        if clean in ("hi", "hello", "hey", "thanks", "thank you", "ok", "okay", "sure", "cool", "fine"):
            return False
        if len(clean.split()) <= 2 and any(clean.startswith(w) for w in ["hi", "hello", "hey", "thanks", "ok"]):
            return False
        # Substantive questions with 3+ words are knowledge queries
        return len(clean.split()) >= 3


class HierarchicalIntentClassifier:
    """
    Hierarchical regex classifier — checks families in priority order.
    Returns fine-grained intent with confidence score.
    """

    FAMILY_ORDER = ["ORGANIZATION", "TECHNICAL", "EDUCATION", "COURSE", "CAREER", "PROJECT", "ENROLLMENT", "SUPPORT", "GENERAL"]

    @classmethod
    def classify(cls, text: str, dialogue_state: Optional[Any] = None) -> HierarchicalIntent:
        """Classify query into hierarchical intent with contextual dialogue state awareness."""
        clean = text.strip()
        if not clean:
            return cls._default()

        from app.knowledge.resolved_query import WhatsAppNormalizer
        clean_lower = WhatsAppNormalizer.normalize(clean).lower()

        # 0. Early Out-of-Domain (OOD) Check
        for pat in _OOD_PATTERNS:
            if re.search(pat, clean_lower):
                return HierarchicalIntent(
                    family="GENERAL",
                    sub_intent="out_of_domain",
                    full_path="GENERAL.out_of_domain",
                    confidence=0.99,
                    legacy_intent="Out-of-domain",
                )

        # 1. Contextual Affirmation & Negation Check (Resolve Pending Dialogue State Actions)
        if dialogue_state and getattr(dialogue_state, "awaiting_confirmation", False):
            if is_affirmation(clean_lower):
                expected = getattr(dialogue_state, "expected_action_if_yes", None) or getattr(dialogue_state, "pending_action", None)
                if expected in ("phase_2_ml", "curriculum_phase2", "phase_2"):
                    return HierarchicalIntent(family="COURSE", sub_intent="curriculum_phase2", full_path="COURSE.curriculum_phase2", confidence=1.0, legacy_intent="Courses")
                elif expected in ("phase_3_genai", "curriculum_phase3", "phase_3"):
                    return HierarchicalIntent(family="COURSE", sub_intent="curriculum_phase3", full_path="COURSE.curriculum_phase3", confidence=1.0, legacy_intent="Courses")
                elif expected in ("program_synthesis", "curriculum_synthesis", "synthesis"):
                    return HierarchicalIntent(family="COURSE", sub_intent="curriculum_synthesis", full_path="COURSE.curriculum_synthesis", confidence=1.0, legacy_intent="Courses")
                elif expected in ("mentors", "mentor_details", "faculty"):
                    return HierarchicalIntent(family="SUPPORT", sub_intent="mentors", full_path="SUPPORT.mentors", confidence=1.0, legacy_intent="Courses")
                elif expected in ("projects", "project_details", "project_list"):
                    return HierarchicalIntent(family="PROJECT", sub_intent="list", full_path="PROJECT.list", confidence=1.0, legacy_intent="Projects")
                elif expected in ("consultation", "consultant_request", "schedule_call"):
                    return HierarchicalIntent(family="SUPPORT", sub_intent="consultation", full_path="SUPPORT.consultation", confidence=1.0, legacy_intent="Consultation")
                elif expected in ("enrollment", "registration"):
                    return HierarchicalIntent(family="ENROLLMENT", sub_intent="registration", full_path="ENROLLMENT.registration", confidence=1.0, legacy_intent="Enrollment")
                elif expected in ("phase_1_curriculum", "curriculum"):
                    return HierarchicalIntent(family="COURSE", sub_intent="curriculum_phase1", full_path="COURSE.curriculum_phase1", confidence=1.0, legacy_intent="Courses")
            elif is_negation(clean_lower):
                return HierarchicalIntent(family="SUPPORT", sub_intent="acknowledgement", full_path="SUPPORT.acknowledgement", confidence=1.0, legacy_intent="General AI question")

        # Strict greeting check: ONLY pure greetings without company or inquiry words
        has_inquiry = any(k in clean_lower for k in [
            "analytics avenue", "program", "course", "company", "who are you",
            "is this", "are you", "tell me", "what is", "where is", "how much", "syllabus"
        ])
        if not has_inquiry:
            for pat in _GREETING_PATTERNS:
                if re.search(pat, clean_lower):
                    return HierarchicalIntent(
                        family="SUPPORT",
                        sub_intent="greeting",
                        full_path="SUPPORT.greeting",
                        confidence=0.98,
                        legacy_intent="Greeting",
                    )

        # 2. Explicit Buying Intent / Strong Interest Check
        from app.services.consultation_handler import ConsultationHandler
        if ConsultationHandler.is_buying_intent(clean) or ConsultationHandler.is_strong_interest(clean):
            # Guard: ensure not informational inquiry about consultation, procedure, or eligibility
            if not any(w in clean_lower for w in ["why", "what happens", "what is", "how does", "is consultation mandatory", "purpose of", "procedure to", "how to join", "procedure", "eligib", "who can join", "steps to join"]):
                return HierarchicalIntent(
                    family="SUPPORT",
                    sub_intent="consultation",
                    full_path="SUPPORT.consultation",
                    confidence=0.98,
                    legacy_intent="Consultation",
                )


        # ── Issue A Fix: Explicit fee-intent precedence guard ──────────────────────────
        # Unambiguous fee vocabulary (course/program fee, tuition, EMI, installment,
        # scholarship, discount, payment plan, upfront payment) is always routed to
        # ENROLLMENT.fees BEFORE the family-priority loop.  This is necessary because
        # CAREER is checked before ENROLLMENT in FAMILY_ORDER and the legacy salary
        # pattern matched bare "pay".  The guard operates only on strong, unambiguous
        # fee expressions and does NOT fire on salary/earnings questions.
        _FEE_STRONG_PATTERN = re.compile(
            r"\b("
            r"(course|program|training)\s+fees?"
            r"|tuition"
            r"|emi|installment[s]?|instalment[s]?"
            r"|scholarship[s]?|early[\s\-]?bird"
            r"|discount[s]?\b.{0,40}\bfees?"
            r"|discounts?\s+(on|for|in)\s+(the\s+)?fees?"
            r"|payment\s+plan[s]?"
            r"|fees?\s+structure|fees?\s+details?"
            r"|fees?\s+for\s+(the\s+)?(course|program|training|generative\s+ai|data\s+analytics|data\s+engineering|[a-z\s]+)"
            r"|what\s+(is|are)\s+the\s+(course|program|training|total)?\s*fees?"
            r"|what\s+are\s+the\s+(course|program|training|total)?\s*fees?"
            r"|how\s+much\s+(is|does|are|do)\s+(the\s+)?(course|program|training)\s+(cost|fees?)"
            r"|total\s+cost\s+including\s+gst|cost\s+including\s+gst"
            r"|gst\b.{0,30}\b(cost|fees?)|is\s+gst\s+included"
            r"|pay\s+(the\s+)?(course|program|fees?)\s*(in|monthly|upfront|installment|emi)?"
            r"|pay\s+upfront|pay\s+in\s+(installment|monthly|emi)"
            r")\b",
            re.IGNORECASE,
        )
        if _FEE_STRONG_PATTERN.search(clean_lower):
            logger.info(
                "FEE_PRECEDENCE_GUARD | explicit fee signals detected | "
                "routing to ENROLLMENT.fees before family-priority loop"
            )
            return HierarchicalIntent(
                family="ENROLLMENT",
                sub_intent="fees",
                full_path="ENROLLMENT.fees",
                confidence=0.97,
                legacy_intent="Fees",
            )

        # Check hierarchy in family priority order
        compiled = _get_compiled()
        family_groups: Dict[str, List] = {f: [] for f in cls.FAMILY_ORDER}
        for entry in compiled:
            family_groups[entry[0]].append(entry)

        best_match: Optional[HierarchicalIntent] = None

        for family in cls.FAMILY_ORDER:
            for family_name, sub_intent, patterns, base_conf, legacy in family_groups[family]:
                for pattern in patterns:
                    if pattern.search(clean_lower):
                        # Boost confidence for longer, more specific queries
                        word_bonus = min(0.05, len(clean.split()) * 0.005)
                        confidence = min(1.0, base_conf + word_bonus)
                        match = HierarchicalIntent(
                            family=family_name,
                            sub_intent=sub_intent,
                            full_path=f"{family_name}.{sub_intent}",
                            confidence=confidence,
                            legacy_intent=legacy,
                        )
                        if best_match is None or confidence > best_match.confidence:
                            best_match = match
                        break  # First pattern match within sub-intent

            # Return first high-confidence match within family (hierarchical priority)
            if best_match and best_match.family == family and best_match.confidence >= 0.88:
                alignment = cls.query_intent_alignment_score(clean, best_match.full_path)
                if alignment >= 0.30:
                    logger.info(
                        f"HIERARCHICAL_INTENT | path={best_match.full_path} | "
                        f"confidence={best_match.confidence:.3f} | alignment={alignment:.3f}"
                    )
                    if getattr(settings, "ENABLE_INTENT_CONFIDENCE_CALIBRATION", True):
                        logger.info(
                            f"INTENT_ROUTER_CALIBRATED | path={best_match.full_path} | "
                            f"confidence={best_match.confidence:.3f} | alignment={alignment:.3f}"
                        )
                    return best_match
                else:
                    logger.info(
                        f"INTENT_ALIGNMENT_DEMOTED | path={best_match.full_path} | "
                        f"confidence={best_match.confidence:.3f} | alignment={alignment:.3f} | "
                        f"reason=query_text_misaligned_with_intent | continuing_search"
                    )
                    best_match = None

        if best_match:
            alignment = cls.query_intent_alignment_score(clean, best_match.full_path)
            if alignment >= 0.30:
                logger.info(
                    f"HIERARCHICAL_INTENT | path={best_match.full_path} | "
                    f"confidence={best_match.confidence:.3f} | alignment={alignment:.3f}"
                )
                if getattr(settings, "ENABLE_INTENT_CONFIDENCE_CALIBRATION", True):
                    logger.info(
                        f"INTENT_ROUTER_CALIBRATED | path={best_match.full_path} | "
                        f"confidence={best_match.confidence:.3f} | alignment={alignment:.3f}"
                    )
                return best_match
            else:
                logger.info(
                    f"INTENT_ALIGNMENT_DEMOTED | path={best_match.full_path} | "
                    f"confidence={best_match.confidence:.3f} | alignment={alignment:.3f} | "
                    f"reason=query_text_misaligned_with_intent | falling_to_default"
                )

        return cls._default(clean)

    @classmethod
    def semantic_discover(cls, clean: str) -> Optional[HierarchicalIntent]:
        """
        Data-driven semantic discovery across INTENT_ONTOLOGY.
        Evaluates whole propositions: subject, predicate, user goal, question type, and domain relevance.
        """
        if not clean:
            return None
        text_lower = clean.lower()
        if any(re.search(p, text_lower) for p in _OOD_PATTERNS):
            return None

        words = set(re.findall(r"\b[a-z0-9_-]{2,}\b", text_lower))
        if not words:
            return None

        # Stop words to filter out of semantic scoring (includes generic inquiry words, personal pronouns, and auxiliary verbs)
        stop_words = {
            "the", "and", "for", "with", "this", "that", "what", "how", "can", "are",
            "you", "your", "from", "about", "have", "will", "does", "could", "would",
            "tell", "explain", "give", "please", "program", "course", "programs", "courses",
            "still", "also", "just", "do", "did", "done", "make", "cook", "food", "recipe", "weather",
            "me", "my", "myself", "i", "we", "our", "ours", "us", "he", "him", "his", "she", "her",
            "it", "its", "they", "them", "their", "theirs", "is", "am", "was", "were", "be", "been", "being",
            "in", "on", "at", "by", "to", "of", "up", "out", "if", "or", "as", "an", "a",
            "so", "no", "not", "too", "very", "who", "whom", "whose", "which", "where", "when", "why",
            "any", "some", "all", "each", "both", "few", "more", "most", "other", "than", "then"
        }
        allowed_short_acronyms = {"ai", "ml", "da", "bi", "de", "ds", "qa", "it", "ui", "ux"}
        content_words = {
            w for w in words
            if w not in stop_words and (len(w) >= 3 or w in allowed_short_acronyms)
        }
        if not content_words:
            content_words = {w for w in words if len(w) >= 3 or w in allowed_short_acronyms}

        is_substantive = (
            len(words) >= 4
            or any(w in words for w in ["useful", "worth", "help", "benefit", "know", "learn", "teach", "gap", "switch", "transition", "job", "placement", "fee", "cost", "excel", "python", "sql"])
        )

        best_intent_key: Optional[str] = None
        best_score = 0.0

        for key, ont in INTENT_ONTOLOGY.items():
            # Substantive questions are NEVER simple greetings or acknowledgements
            if is_substantive and ont.intent_path in ("SUPPORT.greeting", "SUPPORT.acknowledgement"):
                continue

            # Intent alignment guard: skip intents whose core domain keywords conflict or are absent
            intent_align = cls.query_intent_alignment_score(clean, ont.intent_path)
            if intent_align < 0.30:
                continue

            score = 0.0
            # 1. Check exact phrase overlap in synonyms
            for syn in ont.synonyms:
                syn_lower = syn.lower()
                if syn_lower in text_lower:
                    score += 2.5
                else:
                    syn_tokens = {
                        t for t in re.findall(r"\b[a-z0-9_-]{2,}\b", syn_lower)
                        if t not in stop_words and (len(t) >= 3 or t in allowed_short_acronyms)
                    }
                    overlap_tokens = content_words & syn_tokens
                    if len(overlap_tokens) >= 2 or any(len(t) >= 5 for t in overlap_tokens):
                        score += len(overlap_tokens) * 1.2

            # 2. Check required slots match
            for slot in ont.required_slots:
                slot_tokens = {
                    t for t in slot.replace("_", " ").split()
                    if t not in stop_words and (len(t) >= 3 or t in allowed_short_acronyms)
                }
                overlap_tokens = content_words & slot_tokens
                if len(overlap_tokens) >= 2 or any(len(t) >= 5 for t in overlap_tokens):
                    score += len(overlap_tokens) * 1.5

            # 3. Check semantic example query overlap
            for ex in ont.semantic_examples:
                ex_lower = ex.lower()
                if ex_lower in text_lower or text_lower in ex_lower:
                    score += 3.0
                else:
                    ex_tokens = set(re.findall(r"\b[a-z0-9_-]{2,}\b", ex_lower)) - stop_words
                    overlap = len(content_words & ex_tokens)
                    if overlap >= 2:
                        score += overlap * 0.8

            if score > best_score:
                best_score = score
                best_intent_key = key

        if best_intent_key and best_score >= 1.6:
            ont = INTENT_ONTOLOGY[best_intent_key]
            calibrated_conf = min(0.95, 0.70 + (best_score * 0.04))
            return HierarchicalIntent(
                family=ont.family,
                sub_intent=ont.sub_intent,
                full_path=ont.intent_path,
                confidence=round(calibrated_conf, 2),
                legacy_intent=ont.legacy_intent,
            )

        return None

    @classmethod
    def _default(cls, text: str = "") -> HierarchicalIntent:
        clean = (text or "").strip()
        if clean and KnowledgeQueryGate.is_knowledge_query(clean):
            # Attempt data-driven semantic discovery across INTENT_ONTOLOGY
            discovered = cls.semantic_discover(clean)
            if discovered:
                logger.info(f"DATA_DRIVEN_INTENT_DISCOVERY | text={clean[:50]!r} | discovered={discovered.full_path} | confidence={discovered.confidence:.2f}")
                return discovered

            # Low confidence intent explicitly signals to downstream retriever to execute Lane B (Intent-Independent Hybrid Retrieval)
            logger.info(f"KNOWLEDGE_GATE_UPGRADE_BROAD | text={clean[:50]!r} | routing to unconstrained broad hybrid retrieval")
            return HierarchicalIntent(
                family="GENERAL",
                sub_intent="broad_query",
                full_path="GENERAL.broad_query",
                confidence=0.35,
                legacy_intent="General AI question",
            )
        return HierarchicalIntent(
            family="GENERAL",
            sub_intent="conversational",
            full_path="GENERAL.conversational",
            confidence=0.20,
            legacy_intent="Out-of-domain" if not text else "General AI question",
        )

    @classmethod
    def get_retrieval_intent(cls, hierarchical: HierarchicalIntent) -> str:
        """Map hierarchical intent to retrieval router intent key."""
        mapping = {
            "ORGANIZATION.overview": "company",
            "ORGANIZATION.business_model": "company",
            "ORGANIZATION.differentiator": "company",
            "ORGANIZATION.philosophy": "company",
            "EDUCATION.data_analytics_application": "faq",
            "PROJECT.practical_examples": "projects",
            "PROJECT.industry_orientation": "projects",
            "TECHNICAL.sql": "syllabus",
            "TECHNICAL.python": "syllabus",
            "TECHNICAL.power_bi": "syllabus",
            "TECHNICAL.statistics": "syllabus",
            "TECHNICAL.machine_learning": "syllabus",
            "TECHNICAL.generative_ai": "syllabus",
            "TECHNICAL.ml_application": "syllabus",
            "EDUCATION.business_intelligence": "syllabus",
            "EDUCATION.data_analytics": "syllabus",
            "EDUCATION.data_engineering": "syllabus",
            "EDUCATION.generative_ai": "syllabus",
            "EDUCATION.machine_learning": "syllabus",
            "COURSE.catalog": "course",
            "COURSE.comparison": "course",
            "COURSE.skill_gap": "syllabus",
            "COURSE.curriculum": "syllabus",
            "COURSE.curriculum_phase1": "syllabus",
            "COURSE.curriculum_phase2": "syllabus",
            "COURSE.curriculum_phase3": "syllabus",
            "COURSE.curriculum_synthesis": "syllabus",
            "COURSE.duration": "course",
            "COURSE.prerequisites": "course",
            "COURSE.learning_path": "course",
            "COURSE.mentors": "course",
            "COURSE.career_support": "placement",
            "COURSE.career_fit": "course",
            "COURSE.value_proposition": "company",
            "COURSE.pre_enrollment_doubt": "course",
            "COURSE.mode": "faq",
            "COURSE.format": "course",
            "CAREER.course_recommendation": "course",
            "CAREER.transition": "placement",
            "CAREER.salary": "placement",
            "CAREER.placement": "placement",
            "CAREER.referral": "placement",
            "CAREER.industry": "placement",
            "CAREER.success_stories": "placement",
            "PROJECT.list": "syllabus",
            "PROJECT.complexity": "projects",
            "PROJECT.portfolio": "projects",
            "ENROLLMENT.fees": "fees",
            "ENROLLMENT.batch_timing": "schedule",
            "ENROLLMENT.registration": "consultation",
            "ENROLLMENT.eligibility": "faq",
            "SUPPORT.consultation": "consultation",
            "SUPPORT.contact": "consultation",
            "SUPPORT.callback": "consultation",
            "SUPPORT.company": "company",
            "SUPPORT.acknowledgement": "faq",
            "SUPPORT.location": "company",
            "SUPPORT.greeting": "greeting",
            "GENERAL.out_of_domain": "faq",
            "GENERAL.conversational": "faq",
        }
        return mapping.get(hierarchical.full_path, "faq")

    @classmethod
    def get_dynamic_top_k(cls, hierarchical: HierarchicalIntent) -> Dict[str, int]:
        """Return faiss_k, bm25_k, merge_k based on intent complexity."""
        path = hierarchical.full_path

        # Canonical organization / FAQ intents -> top_k=3
        if path.startswith("ORGANIZATION."):
            return {"faiss_k": 4, "bm25_k": 4, "merge_k": 3}

        # Simple intents → top_k=2
        if path in ("ENROLLMENT.fees", "SUPPORT.greeting", "SUPPORT.acknowledgement", "SUPPORT.consultation",
                    "SUPPORT.contact", "ENROLLMENT.registration"):
            return {"faiss_k": 2, "bm25_k": 2, "merge_k": 2}

        # Mentor queries → top_k=6
        if path == "COURSE.mentors":
            return {"faiss_k": 6, "bm25_k": 6, "merge_k": 6}

        # Technical syllabus / curriculum / education domain → top_k=10
        if path.startswith("TECHNICAL.") or path.startswith("EDUCATION.") or path in ("COURSE.curriculum", "COURSE.skill_gap", "COURSE.learning_path",
                    "COURSE.comparison", "COURSE.catalog"):
            return {"faiss_k": 10, "bm25_k": 10, "merge_k": 10}

        # Project queries → top_k=6
        if path.startswith("PROJECT."):
            return {"faiss_k": 6, "bm25_k": 6, "merge_k": 6}

        # Career transition / complex → top_k=8
        if path.startswith("CAREER."):
            return {"faiss_k": 8, "bm25_k": 8, "merge_k": 8}

        # Default
        return {"faiss_k": 8, "bm25_k": 8, "merge_k": 8}

    @classmethod
    def query_intent_alignment_score(cls, query: str, intent_path: str) -> float:
        """
        Evaluate true semantic alignment between the raw user query and an assigned intent path (0.0 to 1.0).
        Protects against metadata/topic boosting on semantically incompatible queries.
        """
        if not query or not intent_path:
            return 0.0
        q_lower = query.lower().strip()
        path_lower = intent_path.lower().strip()

        # Conversational / identity query vs technical domain mismatch
        is_identity_query = any(k in q_lower for k in [
            "who are you", "who is this", "may i know who", "who am i talking to",
            "what is this company", "what do you do", "introduce yourself", "tell me about yourself"
        ])
        if is_identity_query:
            if path_lower in ("support.company", "identity", "about_bot", "support.greeting"):
                return 1.0
            if path_lower.startswith("technical.") or path_lower.startswith("course."):
                return 0.0

        # Greeting mismatch
        is_pure_greeting = any(re.search(p, q_lower) for p in _GREETING_PATTERNS)
        if is_pure_greeting and not any(k in q_lower for k in ["python", "sql", "course", "fee", "project", "curriculum"]):
            if path_lower in ("support.greeting", "greeting"):
                return 1.0
            if path_lower.startswith("technical."):
                return 0.0

        # Fee inquiry protection: If query is asking about fees/cost/emi, demote non-fee educational/technical/catalog intents
        has_fee_intent = bool(re.search(r"\b(fee|fees|cost|pricing|price|emi|installment|scholarship|discount|payment|pay)\b", q_lower))
        if has_fee_intent:
            if path_lower == "enrollment.fees":
                return 1.0
            if path_lower.startswith("education.") or path_lower.startswith("technical.") or path_lower in ("course.catalog", "course.career_fit"):
                return 0.05

        # Technical queries alignment
        if path_lower.startswith("technical.machine_learning"):
            has_ml_terms = bool(re.search(r"\b(machine learning|ml|algorithm|supervised|unsupervised|regression|classification|xgboost|random forest)\b", q_lower))
            return 1.0 if has_ml_terms else 0.1
        elif path_lower.startswith("technical.sql"):
            has_sql_terms = bool(re.search(r"\b(sql|mysql|query|queries|join|group by|select|database)\b", q_lower))
            return 1.0 if has_sql_terms else 0.1
        elif path_lower.startswith("technical.python"):
            has_py_terms = bool(re.search(r"\b(python|pandas|numpy|dataframe|syntax|script)\b", q_lower))
            return 1.0 if has_py_terms else 0.1

        # Career domain alignment rules
        if path_lower == "career.referral":
            has_referral = bool(re.search(r"\b(referral|refferal|referals?|refferals?|refer)\b", q_lower))
            return 1.0 if has_referral else 0.05
        elif path_lower == "career.salary":
            # "pay" removed from has_salary guard to prevent fee-context queries (e.g. "pay the fee")
            # from returning 1.0 alignment for CAREER.salary.
            has_salary = bool(re.search(r"\b(salary|package|ctc|lpa|compensation|income|earnings?|hike)\b", q_lower)
                or re.search(r"\b(how\s+much\s+)?(can|will)\s+i\s+(earn|make)\b", q_lower)
                or re.search(r"\bwhat\s+(salary|package|ctc|lpa|compensation|income)\b", q_lower))
            return 1.0 if has_salary else 0.0
        elif path_lower == "career.placement":
            has_placement = bool(re.search(r"\b(placement|placements|job assistance|job guarantee|hiring|hired|job support|placement process|interview prep)\b", q_lower))
            return 1.0 if has_placement else 0.15
        elif path_lower == "career.transition":
            has_transition = bool(re.search(r"\b(transition|transistion|switch|switching|career gap|restart|break in|from .{2,20} to|change career|career change|eligible|background|freshers?|graduates?|non-tech|non tech|different domain|other domain|career transistion)\b", q_lower))
            return 1.0 if has_transition else 0.20
        elif path_lower == "course.skill_gap":
            has_skill_gap = bool(re.search(
                r"\b(already\s+(know|have|learned?|familiar)|additional\s+skills?|what\s+else|skills?\s+beyond|beyond\s+(basics?|excel|python|sql)|still\s+useful|useful\s+for\s+experienced|partially\s+skilled|already\s+working)\b",
                q_lower
            ))
            return 1.0 if has_skill_gap else 0.05
        elif path_lower in ("course.value_proposition", "course.career_fit"):
            has_fit_or_val = bool(re.search(r"\b(help|support|why|benefit|value|different|fresher|freshers|gap|transition|switch|advantage|join|choose)\b", q_lower))
            return 1.0 if has_fit_or_val else 0.25
        # Mode alignment rules
        if path_lower == "course.mode":
            has_mode = bool(re.search(r"\b(mode|online|offline|remote|from home|recorded|recording|recordings|miss(ed)?|live class|live sessions?|live interactive|watch later|weekend sessions?)\b", q_lower))
            return 1.0 if has_mode else 0.05
        elif path_lower.startswith("course.curriculum"):
            has_curr = bool(re.search(r"\b(curriculum|syllabus|teach|learn|study|topics?|subjects?|modules?|content|outline|structure|what all|what will)\b", q_lower))
            return 1.0 if has_curr else 0.10
        elif path_lower == "support.consultation":
            if "from home" in q_lower or "online" in q_lower or "offline" in q_lower:
                return 0.05
            has_consult = bool(re.search(r"\b(consult|consultation|consulation|consualtion|consulting|counselling|counseling|call|counselor|advisor|speak|talk|meeting|schedule|book|interested|discuss|attend (the )?consultation|contact me|reach out)\b", q_lower))
            return 1.0 if has_consult else 0.15

        # Enrollment alignment rules
        if path_lower == "enrollment.fees":
            has_fees = bool(re.search(r"\b(fee|fees|cost|pricing|price|emi|installment|scholarship|discount|payment|pay)\b", q_lower))
            return 1.0 if has_fees else 0.05
        elif path_lower == "enrollment.process":
            has_elig_signal = bool(re.search(r"\b(who can|can (working professionals?|freshers?|anyone|graduates?|students?|non.?tech)|eligible|eligibility|qualification|prerequisite)\b", q_lower))
            if has_elig_signal:
                return 0.10
            has_proc = bool(re.search(r"\b(join|how to join|how can i join|how do i join|how do i enroll|procedure|process|steps?|enroll|enrol|admission|apply|application|get started|register|registration)\b", q_lower))
            return 1.0 if has_proc else 0.20
        elif path_lower == "enrollment.eligibility":
            has_elig = bool(re.search(r"\b(who can|eligible|eligibility|qualification|prerequisite|requirements?|criteria|freshers?|working professionals?|graduates?|degrees?|age limit|non.?tech|non.?it|backgrounds?|can (i|we|anyone|students?|working professionals?)\s+join)\b", q_lower))
            return 1.0 if has_elig else 0.05

        # Location alignment rules
        if path_lower == "support.location":
            has_loc = bool(re.search(r"\b(where|location|address|office|branch|city|place|located|situated|chennai)\b", q_lower))
            return 1.0 if has_loc else 0.05

        # Organization & Company alignment rules
        if path_lower.startswith("organization.") or path_lower in ("support.company", "company"):
            if any(w in q_lower for w in ["address", "where is", "office location", "office address"]):
                return 0.05
            has_org = bool(re.search(r"\b(analytics avenue|aa|company|institute|edtech|academy|organization|organisation|training institute|it company|brand|what (do you|does .* do)|differentiator|different from|overview)\b", q_lower))
            return 1.0 if has_org else 0.10

        return 0.85

    @classmethod
    def conversation_reference_alignment_score(cls, query: str, reference_target: str) -> float:
        """
        Score whether an elliptical follow-up query genuinely refers to the reference target.
        """
        if not query:
            return 0.0
        q_lower = query.lower().strip()
        is_elliptical = any(k in q_lower for k in [
            "what does this mean", "what is this", "what do you mean", "explain that",
            "can you explain this", "why is that", "how does that work", "what is this means",
            "explain what you just said"
        ])
        if is_elliptical:
            return 1.0 if bool(reference_target and reference_target.strip()) else 0.2
        return 0.8


# V2 Alias for validation verification
HierarchicalIntentClassifierV2 = HierarchicalIntentClassifier


