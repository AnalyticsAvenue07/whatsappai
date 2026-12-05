import re
import logging
from typing import Dict, List

logger = logging.getLogger(__name__)

class IntentClassifier:
    """
    Regex-based and rules-based classifier for classifying user message intents.
    Determines query classification without calling the LLM (saving tokens and latency).
    """
    
    # Keyword/Regex definitions for each intent
    INTENT_PATTERNS = {
        "Greeting": [
            r"\b(hi|hello|hey|greetings|good\s+morning|good\s+afternoon|good\s+evening|yo|hiya|morning|afternoon)\b",
            r"^hi\b", r"^hello\b", r"^hey\b"
        ],
        "About Analytics Avenue": [
            r"\b(who\s+is\s+analytics\s+avenue|what\s+is\s+analytics\s+avenue|about\s+analytics\s+avenue|tell\s+me\s+about\s+analytics\s+avenue|what\s+do\s+you\s+do|analytics\s+avenue\s+details|who\s+are\s+you)\b",
            r"\b(analytics\s+avenue|company|organisation|organization)\b"
        ],
        "Courses": [
            r"\b(course[s]?|program[s]?|syllabus|curriculum|subject[s]?|topic[s]?|what\s+do\s+you\s+teach|syllabus\s+details)\b",
            r"\b(python|sql|power\s*bi|tableau|data\s+analytics|data\s+engineering|gen\s*ai|generative\s+ai|machine\s+learning|ai\s*ml|deep\s+learning|nlp|pandas|numpy|admissions)\b"
        ],
        "Certifications": [
            r"\b(certificat(e|ion)[s]?|certified|credential[s]?|exam|accredited|iso\s*certified)\b"
        ],
        "Fees": [
            r"\b(fee[s]?|cost|price|pricing|charge[s]?|tuition|rate[s]?|amount|how\s+much|payment\s+plan|emi|instalment[s]?|installment[s]?|scholarship[s]?|discount[s]?)\b"
        ],
        "Duration": [
            r"\b(duration|how\s+long|months|weeks|hours|time\s+period|schedule|weekend|weekday|batch[es]?)\b"
        ],
        "Trainers": [
            r"\b(trainer[s]?|mentor[s]?|faculty|instructor[s]?|teacher[s]?|teaching|teach|who\s+teaches|who\s+leads|data\s+scientist[s]?|expert[s]?)\b"
        ],
        "Placement": [
            r"\b(placement[s]?|job[s]?|salary|package|hiring|career|interview[s]?|resume[s]?|cv|apply|recruiter[s]?|hiring\s+partner[s]?|placement\s+assistance)\b"
        ],
        "Projects": [
            r"\b(project[s]?|case\s+stud(y|ies)|portfolio|real\s+world|capstone|practical|hands\s+on)\b"
        ],
        "Consultation": [
            r"\b(book|consult|slot|schedule|register|enroll|reserve|discussion|free\s+consultation|appointment|call\s+back|talk\s+to|speak\s+with|adviser|advisor|counsellor|counselor)\b"
        ],
        "Schedule": [
            r"\b(when\s+does\s+it\s+start|start\s+date[s]?|next\s+batch|opening|timing[s]?|calendar|hours)\b"
        ],
        "Payment": [
            r"\b(how\s+to\s+pay|pay\s+online|payment\s+link|razorpay|bank\s+transfer|gpay|phonepe|up[i]?|card|credit\s+card|net\s+banking)\b"
        ],
        "General AI question": [
            r"\b(what\s+is\s+ai|explain\s+machine\s+learning|generative\s+ai\s+future|data\s+science\s+career|future\s+scope|chatgpt|gpt)\b"
        ]
    }

    # Priority order for intent matching to resolve substring/overlap conflicts
    PRIORITY_ORDER = [
        "Payment", "Fees", "Certifications", "Duration", "Trainers",
        "Placement", "Projects", "Consultation", "Schedule",
        "General AI question", "Greeting", "About Analytics Avenue", "Courses"
    ]

    @classmethod
    def classify(cls, text: str) -> str:
        """
        Classifies user query into an intent. Returns 'Out-of-domain' if no pattern matches.
        """
        clean_text = text.lower().strip()
        if not clean_text:
            return "Out-of-domain"

        # Check in priority order to resolve overlaps
        for intent in cls.PRIORITY_ORDER:
            patterns = cls.INTENT_PATTERNS.get(intent, [])
            for pattern in patterns:
                if re.search(pattern, clean_text):
                    logger.info(f"Intent classified: '{intent}' (pattern: '{pattern}')")
                    return intent

        logger.info(f"Intent classified: 'Out-of-domain' (query: '{text[:50]}...')")
        return "Out-of-domain"
