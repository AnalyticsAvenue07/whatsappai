"""
canonical_fact_engine.py — Canonical Fact Resolution Engine & Structured Knowledge Layer

Implements authoritative fact modeling, source authority hierarchies, conflict resolution,
complete entity-retrievable project catalogues, active course catalogues, and technical concept definitions.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── Source Authority Constants ───────────────────────────────────────────────
AUTHORITY_STRUCTURED_FACT = 100
AUTHORITY_OFFICIAL_WEBSITE = 80
AUTHORITY_OFFICIAL_CURRICULUM = 75
AUTHORITY_OFFICIAL_BROCHURE = 70
AUTHORITY_VALIDATED_FAQ = 50
AUTHORITY_MARKETING = 30


@dataclass
class CanonicalFact:
    """Represents a discrete verifiable canonical fact with provenance and authority."""
    fact_type: str                  # e.g., "headquarters", "registered_office", "duration", "fee_policy"
    entity: str                     # e.g., "analytics_avenue", "data_analytics", "data_engineering_genai"
    value: Any                      # Fact value (str, dict, or structured object)
    source: str                     # e.g., "official_website_contact_page", "official_curriculum_2026"
    source_authority: int           # 100 (Structured Fact), 80 (Website), 75 (Curriculum), 70 (Brochure), 50 (FAQ), 30 (Marketing)
    effective_date: str             # "YYYY-MM-DD"
    effective_until: Optional[str] = None
    verification_status: str = "verified"  # "verified", "pending", "deprecated"
    conflict_group: str = "general" # Group ID for conflict detection and resolution
    description: str = ""


@dataclass
class CanonicalProjectEntity:
    """Structured authoritative project entity for completeness-aware retrieval."""
    project_id: str
    program: str
    program_slug: str
    content_type: str = "project"
    project_name: str = ""
    domain: str = ""
    description: str = ""
    skills: List[str] = field(default_factory=list)
    source: str = "official_brochure_2026"
    source_authority: int = 75
    effective_date: str = "2026-01-01"
    version: str = "7.0.0"
    is_current: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "program": self.program,
            "program_slug": self.program_slug,
            "content_type": self.content_type,
            "project_name": self.project_name,
            "domain": self.domain,
            "description": self.description,
            "skills": self.skills,
            "source": self.source,
            "source_authority": self.source_authority,
            "effective_date": self.effective_date,
            "version": self.version,
            "is_current": self.is_current,
        }


@dataclass
class CanonicalMentorEntity:
    """Structured authoritative mentor entity for mentor-specific queries (Bug 17)."""
    mentor_id: str
    name: str
    role: str
    experience: str
    domain: str
    focus: str
    skills: List[str]
    programs: List[str] = field(default_factory=list)
    certifications: List[str] = field(default_factory=list)
    source: str = "official_brochure_mentors_page"
    source_authority: int = 80
    is_current: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mentor_id": self.mentor_id,
            "name": self.name,
            "role": self.role,
            "experience": self.experience,
            "domain": self.domain,
            "focus": self.focus,
            "skills": self.skills,
            "programs": self.programs,
            "certifications": self.certifications,
            "source": self.source,
            "source_authority": self.source_authority,
            "is_current": self.is_current,
        }


@dataclass
class CanonicalFAQEntity:
    """Structured authoritative FAQ entity for deterministic matching and verified provenance retrieval."""
    faq_id: str
    question: str
    aliases: List[str]
    answer: str
    intent_path: str
    topic: str
    required_facts: List[str]
    forbidden_facts: List[str]
    entities: List[str]
    collection: str
    source: str = "VS_Major FAQS for Automation.pdf"
    source_authority: int = 95
    version: str = "7.1.0"
    is_current: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "faq_id": self.faq_id,
            "question": self.question,
            "aliases": self.aliases,
            "answer": self.answer,
            "intent_path": self.intent_path,
            "topic": self.topic,
            "required_facts": self.required_facts,
            "forbidden_facts": self.forbidden_facts,
            "entities": self.entities,
            "collection": self.collection,
            "source": self.source,
            "source_authority": self.source_authority,
            "version": self.version,
            "is_current": self.is_current,
        }


@dataclass
class CanonicalCurriculumPhase:
    """Structured authoritative curriculum phase entity for 3-phase progression."""
    phase_number: int
    phase_name: str
    duration: str
    focus: str
    core_modules: List[str]
    tools: List[str]
    project_count: int
    business_outcome: str
    next_bridge: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "phase_number": self.phase_number,
            "phase_name": self.phase_name,
            "duration": self.duration,
            "focus": self.focus,
            "core_modules": self.core_modules,
            "tools": self.tools,
            "project_count": self.project_count,
            "business_outcome": self.business_outcome,
            "next_bridge": self.next_bridge,
        }


CANONICAL_CURRICULUM_PHASES: List[CanonicalCurriculumPhase] = [
    CanonicalCurriculumPhase(
        phase_number=1,
        phase_name="Data Analytics Foundation",
        duration="Weeks 1–4",
        focus="Data ingestion, SQL querying, Power BI dashboards, and exploratory data analysis",
        core_modules=["Advanced Excel", "SQL & MySQL", "Power BI & DAX", "Python for Analytics", "Exploratory Data Analysis (EDA)"],
        tools=["Excel", "SQL", "MySQL", "Power BI", "DAX", "Python", "Pandas", "Seaborn"],
        project_count=6,
        business_outcome="Job-ready data manipulation, reporting, and executive dashboard storytelling across Marketing, BFSI, and Healthcare",
        next_bridge="Would you like me to walk you through Phase 2 — Machine Learning?"
    ),
    CanonicalCurriculumPhase(
        phase_number=2,
        phase_name="Machine Learning & Applied AI",
        duration="Weeks 5–8",
        focus="Supervised & unsupervised ML, feature engineering, model tuning, and predictive algorithms",
        core_modules=["Supervised Learning (Regression & Classification)", "Unsupervised Learning (Clustering & PCA)", "Feature Engineering & Preprocessing", "Model Evaluation & Hyperparameter Tuning", "FastAPI Model Serving"],
        tools=["Python", "Scikit-Learn", "XGBoost", "NumPy", "Pandas", "FastAPI"],
        project_count=3,
        business_outcome="End-to-end predictive maintenance, customer churn prevention, and credit risk classification models deployed to production APIs",
        next_bridge="Would you like me to walk you through Phase 3 — Generative AI?"
    ),
    CanonicalCurriculumPhase(
        phase_number=3,
        phase_name="Generative AI & Agentic Systems",
        duration="Weeks 9–12+",
        focus="LLM architectures, vector databases, multi-agent systems, and parameter-efficient fine-tuning",
        core_modules=["Transformer Architectures & Self-Attention", "Advanced Prompt Engineering & Guardrails", "Production RAG with Vector DBs (FAISS, Chroma, LangChain)", "Multi-Agent Systems & Workflows (LangGraph)", "Parameter-Efficient Fine-Tuning (PEFT/LoRA)"],
        tools=["LangChain", "LangGraph", "FAISS", "ChromaDB", "Transformers", "PEFT/LoRA", "FastAPI"],
        project_count=2,
        business_outcome="Enterprise AI agents with RAG search, document reasoning, and fine-tuned domain LLMs ready for portfolio presentation",
        next_bridge="Would you like me to explain how the 90-day program brings these three phases together through projects?"
    ),
]


# ── Canonical Facts Registry ─────────────────────────────────────────────────
CANONICAL_FACTS_REGISTRY: List[CanonicalFact] = [
    # ── Location & Organization Facts ─────────────────────────────────────────
    CanonicalFact(
        fact_type="headquarters",
        entity="analytics_avenue",
        value={
            "city": "Chennai",
            "state": "Tamil Nadu",
            "country": "India",
            "landmark": "Awfis Rajkamal Pinnacle, Nungambakkam High Road, opp. The Park Hotel, Thousand Lights West, Chennai 600006",
            "display_text": "Analytics Avenue is headquartered in Chennai, Tamil Nadu, India (4th floor, Awfis Rajkamal Pinnacle, Nungambakkam High Road, Chennai 600006)."
        },
        source="official_website_contact_page",
        source_authority=AUTHORITY_OFFICIAL_WEBSITE,
        effective_date="2026-01-01",
        verification_status="verified",
        conflict_group="location_headquarters",
        description="Official registered headquarters from website contact page and company filings."
    ),
    CanonicalFact(
        fact_type="registered_office",
        entity="analytics_avenue",
        value={
            "address": "4th floor, Awfis Rajkamal Pinnacle, Nungambakkam High Road, opp. The Park Hotel, Thousand Lights West, Chennai, Tamil Nadu 600006, India.",
            "city": "Chennai",
            "state": "Tamil Nadu",
            "country": "India",
            "pincode": "600006"
        },
        source="official_website_contact_page",
        source_authority=AUTHORITY_OFFICIAL_WEBSITE,
        effective_date="2026-01-01",
        verification_status="verified",
        conflict_group="location_registered_office",
        description="Primary registered corporate office address."
    ),
    CanonicalFact(
        fact_type="operating_mode",
        entity="analytics_avenue",
        value={
            "mode": "Nationwide Live Online + Monthly In-Person Meetups",
            "online_details": "Live interactive weekend sessions (Saturday classes) with cloud lab access nationwide across India.",
            "offline_details": "Monthly offline meetups and technical workshops in Chennai with Senior Data Scientists."
        },
        source="official_brochure_and_website_2026",
        source_authority=AUTHORITY_OFFICIAL_CURRICULUM,
        effective_date="2026-01-01",
        verification_status="verified",
        conflict_group="location_operating_mode",
        description="Operational delivery mode: nationwide live online + Chennai monthly offline meetups."
    ),
    CanonicalFact(
        fact_type="contact_channels",
        entity="analytics_avenue",
        value={
            "website": "https://analyticsavenue.in",
            "email": "supportteam@analyticsavenue.in",
            "whatsapp": "+91 7550279838",
            "consultation_booking": "https://analyticsavenue.in"
        },
        source="official_website_contact_page",
        source_authority=AUTHORITY_OFFICIAL_WEBSITE,
        effective_date="2026-01-01",
        verification_status="verified",
        conflict_group="company_contact",
        description="Official contact channels and consultation link."
    ),
    CanonicalFact(
        fact_type="company_mission_identity",
        entity="analytics_avenue",
        value={
            "identity": "Analytics Avenue is an AI & Data Solutions company and professional EdTech organisation.",
            "mission": "To take data analytics from every home to every industry.",
            "two_segments": [
                "1. Learning Programmes: Industry-aligned AI & Data training with 1:1 expert mentorship.",
                "2. Enterprise Solutions: Custom AI, intelligent workflow automation, CRM pipelines, and data engineering."
            ],
            "track_record": "1,000+ professionals empowered, 100+ production ML models delivered, 2,000+ consultations conducted."
        },
        source="official_website_and_brochure_2026",
        source_authority=AUTHORITY_OFFICIAL_WEBSITE,
        effective_date="2026-01-01",
        verification_status="verified",
        conflict_group="company_identity",
        description="Official identity, mission, business segments, and credibility metrics."
    ),
    # ── Fees & Payment Policy Facts ──────────────────────────────────────────
    CanonicalFact(
        fact_type="fees_policy",
        entity="all_programs",
        value={
            "policy": "Course fees vary depending on the specific program track, scholarship profile, and batch format.",
            "emi_options": "Flexible 0% interest EMI installment plans are available for all learning programs.",
            "scholarships": "Merit and need-based scholarship assessments are provided during 1:1 consultation.",
            "consultation_link": "https://analyticsavenue.in"
        },
        source="official_admissions_policy_2026",
        source_authority=AUTHORITY_STRUCTURED_FACT,
        effective_date="2026-01-01",
        verification_status="verified",
        conflict_group="fees_policy",
        description="Authoritative fee and EMI policy."
    ),
]


# ── Canonical FAQ Registry (Authoritative Conversational Q&A Layer) ───────────
CANONICAL_FAQ_REGISTRY: List[CanonicalFAQEntity] = [
    # ── Q1: About Analytics Avenue / Dual Business Model ─────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q1_ORG_OVERVIEW",
        question="What does Analytics Avenue do?",
        aliases=[
            "what does analytics avenue do",
            "what exactly does analytics avenue do",
            "tell me about analytics avenue's business",
            "what does your company do",
            "what do you guys do at analytics avenue",
            "what is analytics avenue's business model",
            "what is analytics avenue about",
            "what does aa do",
            "what is aa",
            "what does the company actually do",
            "what kind of work happens here",
            "what does analytics avenue do as an organization",
            "can you explain what analytics avenue does",
            "what are the main areas analytics avenue works on",
            "who are you",
            "who is this",
            "who am i talking to",
            "who is analytics avenue",
            "who are you guys",
            "tell me about yourself",
            "can you introduce yourself",
            "what company is this",
            "may i know about your brand",
            "tell me about your brand",
            "about your brand",
            "what is your brand",
            "about analytics avenue",
            "may i know about analytics avenue",
            "know about your brand",
            "about your organization",
            "about your organisation"
        ],

        answer=(
            "Analytics Avenue operates across two connected areas: Data & AI learning and real-world business solutions.\n\n"
            "• On the learning side, we help individuals develop practical skills in Data Analytics, Data Science, AI, and related technologies.\n"
            "• On the business side, we help organisations solve operational and business challenges using data analytics, predictive models, dashboards, automation, data engineering, and AI-powered solutions."
        ),
        intent_path="ORGANIZATION.overview",
        topic="organization_overview",
        required_facts=[
            "two connected areas",
            "Data & AI learning",
            "real-world business solutions",
            "practical skills in data analytics",
            "solve operational and business challenges",
            "predictive models, dashboards, automation, data engineering, and AI-powered solutions"
        ],
        forbidden_facts=[
            "course duration",
            "saturday live sessions",
            "course fee is",
            "batch timing",
            "course catalog"
        ],
        entities=["Analytics Avenue", "Data & AI learning", "business solutions"],
        collection="organization",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q2: Training Institute vs IT Company Disambiguation ──────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q2_BUSINESS_MODEL",
        question="So, is Analytics Avenue a training institute or an IT company?",
        aliases=[
            "so is analytics avenue a training institute or an it company",
            "is analytics avenue a training institute or an it company",
            "are you a training institute or an it company",
            "is it an institute or it company",
            "are you an edtech or it firm",
            "is analytics avenue only a training institute",
            "is analytics avenue also an it company",
            "training institute or software company",
            "is analytics avenue an it company or a training center",
            "are you an it company or edtech institute",
            "explain the business model of analytics avenue",
            "what is aa business institue or it firm",
            "are you an it company solving business problems",
            "is it both",
            "could you explain the difference between a traditional coaching center and analytics avenue's dual model of learning and business consulting"
        ],
        answer=(
            "Analytics Avenue is both. We have a learning ecosystem focused on developing industry-ready Data and AI professionals, "
            "while our business solutions side works on analytics, data engineering, predictive solutions, business intelligence dashboards, and AI automation.\n\n"
            "The two sides are closely connected, allowing learners to understand how the skills they acquire are actually applied in real business environments."
        ),
        intent_path="ORGANIZATION.business_model",
        topic="business_model",
        required_facts=[
            "both",
            "learning ecosystem",
            "industry-ready Data and AI professionals",
            "business solutions side",
            "analytics, data engineering, predictive solutions, business intelligence dashboards, and AI automation",
            "two sides are closely connected",
            "applied in real business environments"
        ],
        forbidden_facts=[
            "course fee",
            "16-week duration",
            "registration link"
        ],
        entities=["Analytics Avenue", "learning ecosystem", "business solutions organization"],
        collection="organization",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q3: Practical Business Differentiator vs Regular EdTech ─────────────
    CanonicalFAQEntity(
        faq_id="AA_Q3_DIFFERENTIATOR",
        question="What makes Analytics Avenue different from a regular EdTech company?",
        aliases=[
            "what makes analytics avenue different from a regular edtech company",
            "why is analytics avenue different from a normal edtech company",
            "what makes you different from regular edtech",
            "difference between analytics avenue and other edtech",
            "how are you different from other training institutes",
            "what makes analytics avenue unique",
            "why choose analytics avenue over other edtech companies",
            "what is unique about analytics avenue compared to other edtech institutes",
            "how is analytics avenue unique compared with other edtech training brands",
            "how is analytics avenue unique compared with other edtech/ training brands",
            "how is analytics avenue unique compared to other edtech brands",
            "how is analytics avenue unique compared to other training institutes",
            "how is analytics avenue different from competitors",
            "why should i choose analytics avenue over other edtech institutes",
            "tell me about your approach",
            "compare analytics avenue with standard online course platforms",
            "what makes it different",
            "what are the key benefits of joining analytics avenue",
            "what are the key benefits of joining",
            "key benefits of joining analytics avenue",
            "benefits of joining analytics avenue",
            "benefits of joining",
            "why join analytics avenue",
            "i am a mechanical engineer looking to transition into data analytics. can you explain how analytics avenue bridges academic theory with actual industrial projects"
        ],
        answer=(
            "The key differentiator is our focus on practical business application rather than learning tools in isolation.\n\n"
            "For example, instead of simply learning demand forecasting as an abstract technical concept, you work through a supply-chain problem involving inventory planning and future demand. "
            "Similar practical approaches are applied across healthcare, finance, retail, automobile, and other industries."
        ),
        intent_path="ORGANIZATION.differentiator",
        topic="differentiator",
        required_facts=[
            "practical business application",
            "learning tools in isolation",
            "demand forecasting",
            "supply-chain problem",
            "inventory planning and future demand",
            "healthcare, finance, retail, automobile"
        ],
        forbidden_facts=[
            "course duration is 4 months",
            "placement guarantee 100%",
            "saturday batches"
        ],
        entities=["Analytics Avenue", "practical business application", "supply-chain demand forecasting"],
        collection="organization",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q4: Learning Philosophy ─────────────────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q4_LEARNING_PHILOSOPHY",
        question="What is the main learning philosophy behind Analytics Avenue?",
        aliases=[
            "what is the main learning philosophy behind analytics avenue",
            "what is your learning philosophy",
            "how do students learn at analytics avenue",
            "what is the core approach to training at analytics avenue",
            "analytics avenue learning model"
        ],
        answer=(
            "The learning philosophy is simple: learn the skill, understand the business problem, apply the skill to that problem, and create something you can demonstrate.\n\n"
            "Our model combines industry-aligned education, practical projects, mentorship, and career support so learners move beyond theoretical knowledge and build demonstrable evidence of what they can do."
        ),
        intent_path="ORGANIZATION.philosophy",
        topic="learning_philosophy",
        required_facts=[
            "learn the skill, understand the business problem, apply the skill, create something you can demonstrate",
            "industry-aligned education",
            "practical projects",
            "mentorship",
            "build demonstrable evidence"
        ],
        forbidden_facts=[
            "fee installment",
            "schedule consultation"
        ],
        entities=["Analytics Avenue", "learning model", "demonstrable evidence"],
        collection="organization",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q5 (in prompt Q4): Data Analytics Business Application ───────────────
    CanonicalFAQEntity(
        faq_id="AA_Q5_DA_BUSINESS_APPLICATION",
        question="I’m learning Data Analytics, but how is it actually used inside a company?",
        aliases=[
            "i'm learning data analytics, but how is it actually used inside a company",
            "i am learning da, how do companies actually use it",
            "how is data analytics actually used inside a company",
            "how is data analytics actually used in a business",
            "how is data analytics used inside an industry",
            "how is data analytics used in business",
            "how is data analytics applied in real businesses",
            "how do companies use data analytics in practice",
            "practical use of data analytics in companies",
            "how is data analysis used in industry",
            "how do businesses use data analytics",
            "how do companies actually use it",
            "how is data analytics used commercially in corporate businesses",
            "how is that applied"
        ],
        answer=(
            "Data Analytics is ultimately about helping businesses make better decisions.\n\n"
            "For example, a company may have thousands of customer records but no efficient way to identify customers who are likely to stop purchasing. "
            "Analytics helps identify behavioural patterns, segment customers, detect churn risks, and support targeted business actions.\n\n"
            "The goal is not simply to learn a tool, but to use that tool to solve meaningful business problems."
        ),
        intent_path="EDUCATION.data_analytics_application",
        topic="data_analytics_business_application",
        required_facts=[
            "helping businesses make better decisions",
            "customer records",
            "identify behavioural patterns",
            "segment customers",
            "detect churn risks",
            "targeted business actions",
            "solve meaningful business problems, not just learn a tool"
        ],
        forbidden_facts=[
            "course fee is",
            "duration is 12 weeks",
            "course catalog"
        ],
        entities=["Data Analytics", "business decision making", "churn risk detection", "customer segmentation"],
        collection="faq",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q6 (in prompt Q5): Practical Problem Examples ────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q6_PRACTICAL_PROBLEM_EXAMPLES",
        question="Can you give me an example of a practical problem I could actually work on?",
        aliases=[
            "can you give me an example of a practical problem i could actually work on",
            "give me an example of a practical problem i could work on",
            "give me a real-world analytics project example",
            "what kind of practical problem would i solve",
            "example of a real business problem in data analytics",
            "what is a practical project example",
            "practical problem example in analytics",
            "example of a practical problem in data science or analytics",
            "give me a real-life industrial problem example",
            "how is data analytics applied in retail demand forecasting",
            "what projects"
        ],
        answer=(
            "Certainly! Here are practical problem examples you can work on:\n\n"
            "• *Demand Forecasting:* Estimating how much inventory a business requires in the coming weeks or months to optimize supply-chain planning and prevent stockouts.\n"
            "• *Customer Analytics:* Analyzing customer transaction data to identify high-value customers, detect customers at risk of leaving (churn risk), and uncover purchasing behaviour patterns to drive retention."
        ),
        intent_path="PROJECT.practical_examples",
        topic="practical_problem_examples",
        required_facts=[
            "demand forecasting",
            "inventory planning",
            "supply-chain",
            "customer analytics",
            "high-value customers",
            "churn risk",
            "purchasing behaviour patterns"
        ],
        forbidden_facts=[
            "our program fee",
            "click here to enroll",
            "batch starts"
        ],
        entities=["Demand Forecasting", "Customer Analytics", "Inventory Planning", "Churn Modeling"],
        collection="faq",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q7: Practical Industry-Oriented Projects vs Sample Assignments ───────
    CanonicalFAQEntity(
        faq_id="AA_Q7_PROJECT_NATURE",
        question="Are the projects just sample assignments created for practice?",
        aliases=[
            "are the projects just sample assignments created for practice",
            "are projects dummy assignments",
            "are projects real or sample assignments",
            "do we work on real world projects or dummy assignments"
        ],
        answer=(
            "The projects are designed around practical, industry-oriented business scenarios rather than being limited to academic exercises.\n\n"
            "Examples include predictive maintenance, demand forecasting, fraud and risk analytics, healthcare analytics, CRM analytics, and Generative AI applications."
        ),
        intent_path="PROJECT.industry_orientation",
        topic="project_nature",
        required_facts=[
            "practical, industry-oriented business scenarios",
            "predictive maintenance",
            "demand forecasting",
            "fraud and risk analytics",
            "healthcare analytics",
            "CRM analytics",
            "Generative AI applications"
        ],
        forbidden_facts=["course catalog"],
        entities=["Industry Projects", "Predictive Maintenance", "Demand Forecasting"],
        collection="faq",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q8: Recorded Sessions Access for Missed Classes ──────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q8_RECORDED_SESSIONS",
        question="Will I get access to recorded sessions if I miss a class?",
        aliases=[
            "will i get access to recorded sessions if i miss a class",
            "will i get access to recorded sessions id i miss a class",
            "will i get recorded sessions if i miss a class",
            "what if i miss a class",
            "what if i miss a session",
            "what happens if i miss a class",
            "are sessions recorded",
            "are classes recorded",
            "do you provide class recordings",
            "do you provide recordings",
            "will i get recordings if i miss a live class",
            "are recorded sessions available",
            "can i watch recordings of missed sessions",
            "access to recorded classes for revision",
            "recording access for live sessions",
            "is recording available for missed classes",
            "what if i cannot attend a live session",
            "can i watch the session later",
            "recorded classes access",
            "recorded session access",
            "can i get session recordings",
            "missed class recordings"
        ],
        answer=(
            "Yes, absolutely! All live interactive weekend sessions are recorded and made available to you.\n\n"
            "• If you miss a live class, you can access the full recorded session anytime for revision and self-paced catch-up.\n"
            "• You also get continuous 1:1 mentor support and doubt-clearing sessions to ensure you stay completely on track with your curriculum."
        ),
        intent_path="COURSE.mode",
        topic="learning_mode_and_recordings",
        required_facts=[
            "live interactive weekend sessions are recorded",
            "access the full recorded session anytime for revision",
            "mentor support and doubt-clearing"
        ],
        forbidden_facts=[
            "course fee is",
            "100% placement guarantee"
        ],
        entities=["Recorded Sessions", "Live Online Classes", "1:1 Mentor Support", "Revision Access"],
        collection="faq",
        source="official_brochure_and_website_2026",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q9: Career Transition Unique Approach ────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q9_CAREER_TRANSITION",
        question="What makes Analytics Avenue career transition approach unique?",
        aliases=[
            "what makes analytics avenue career transition approach unique",
            "what makes analytics avenue carrer transition approach unique",
            "how is your career transition approach unique",
            "how does analytics avenue help in career transition",
            "how does analytics avenue support career switchers",
            "career transition approach at analytics avenue",
            "why is your career transition approach unique",
            "how can someone from a non-it background transition with analytics avenue",
            "how do you help students transition into data analytics and ai",
            "career transition support for professionals with a career gap",
            "why is analytics avenue career transition unique",
            "career transition approach",
            "how do you help with career transition",
            "how do you help in career transition",
            "how do you support career transition",
            "can you explain career transition support"
        ],
        answer=(
            "Analytics Avenue's career transition approach focuses on practical, evidence-based job readiness rather than generic theory through our structured 5-pillar framework:\n\n"
            "• *1. Hands-on Industry Capstones:* Build production-grade, domain-specific projects across BFSI, E-commerce, Healthcare, and Tech to showcase on your portfolio.\n"
            "• *2. Guaranteed 1-Month Industry Internship:* Work on live client POCs under the direct supervision of Senior Data Scientists from leading MNCs.\n"
            "• *3. 1:1 Resume & LinkedIn Optimization:* Personalized profile reviews, ATS keyword alignment, and industry-standard formatting to maximize interview shortlists.\n"
            "• *4. Mock Technical & HR Interviews:* Practice real-world coding, system design, and behavioral interviews with senior practitioners.\n"
            "• *5. Direct Referral Drives & Alumni Network:* Access exclusive internal referral pipelines and connect with our 5,000+ member Data Professional Community."
        ),
        intent_path="CAREER.transition",
        topic="career_transition",
        required_facts=[
            "Hands-on Industry Capstones",
            "Guaranteed 1-Month Industry Internship",
            "1:1 Resume & LinkedIn Optimization",
            "Mock Technical & HR Interviews",
            "Direct Referral Drives & Alumni Network"
        ],
        forbidden_facts=[
            "course fee is 25000",
            "100% placement guarantee"
        ],
        entities=["Career Transition", "1:1 Mentorship", "Capstone Portfolio", "Resume Support", "5-Pillar Framework"],
        collection="faq",
        source="official_brochure_and_website_2026",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q10: Referral Program ────────────────────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q10_REFERRAL_PROGRAM",
        question="What is the Referral Program?",
        aliases=[
            "what is the referral program",
            "what is the refferal program",
            "what is referral program",
            "what is your referral program",
            "tell me about the referral program",
            "explain the referral program",
            "how does the referral program work",
            "referral program details",
            "referral support",
            "what is the referral network",
            "referral programs"
        ],
        answer=(
            "The Referral Program provides candidates with access to professional networking and referral opportunities through our wider data and technology community.\n\n"
            "• *Community Network:* Access to our 5,000+ data professional community across India for peer connections and internal job updates.\n"
            "• *MNC Referrals:* Professional referral support from industry experts and monthly MNC referral drives to help strengthen your application success."
        ),
        intent_path="CAREER.referral",
        topic="referral_program",
        required_facts=[
            "professional networking and referral opportunities",
            "wider data and technology community",
            "5,000+ data professional community",
            "MNC referral drives"
        ],
        forbidden_facts=[
            "curriculum phase 1",
            "curriculum phase 2",
            "curriculum phase 3"
        ],
        entities=["Referral Program", "Professional Networking", "5000+ Data Community", "MNC Referrals"],
        collection="faq",
        source="faq_doc.pdf & organization_doc.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q11: Placement Guarantee Policy ──────────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q11_PLACEMENT_GUARANTEE",
        question="Is job placement guaranteed?",
        aliases=[
            "is job placement guaranteed",
            "is placement guaranteed",
            "do you guarantee placement",
            "so you will provide a placement for sure",
            "will you provide placement for sure",
            "is there a placement guarantee",
            "do you give 100% placement guarantee",
            "guaranteed placement",
            "can you guarantee a salary package",
            "can you guarantee a ₹42,000–₹50,000 salary package",
            "can you guarantee a 42000-50000 salary package",
            "can you guarantee a 42,000-50,000 salary package",
            "is salary package guaranteed",
            "do you guarantee a salary package",
            "salary guarantee",
            "package guarantee",
            "can you explain the placement process",
            "explain the placement process",
            "what is the placement process",
            "how does the placement process work",
            "placement process"
        ],
        answer=(
            "We provide comprehensive placement support and career guidance. While placement cannot be guaranteed, we work closely with you to maximize your chances of landing the right opportunity through our authoritative 5-pillar placement framework (Hands-on Industry Capstones, Guaranteed 1-Month Industry Internship, 1:1 Resume & LinkedIn Optimization, Mock Technical & HR Interviews, and Direct Referral Drives & Alumni Network)."
        ),
        intent_path="CAREER.placement",
        topic="placement_guarantee",
        required_facts=[
            "comprehensive placement support",
            "placement cannot be guaranteed",
            "maximize your chances",
            "5-pillar placement framework"
        ],
        forbidden_facts=[
            "100% guaranteed job placement",
            "money back"
        ],
        entities=["Placement Support", "Placement Policy", "Career Guidance", "5-Pillar Framework"],
        collection="faq",
        source="faq_doc.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q12: Consultation Purpose & Process ──────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q12_CONSULTATION_INFO",
        question="Why is consultation required before joining, and what happens during it?",
        aliases=[
            "why is consultation required before joining",
            "why is consultation required",
            "why do i need a consultation",
            "what happens during consultation",
            "what happens in consultation",
            "what happens during the consultation call",
            "what is discussed in consultation",
            "why consultation",
            "is consultation mandatory before joining",
            "what will happen during consultation",
            "may i know why i should attend consultation",
            "why should i attend consultation",
            "why i should attend consultation",
            "why attend consultation",
            "what is the need of attending the consultation",
            "what is the need of attending consultation",
            "need of attending the consultation",
            "need of attending consultation",
            "why should i attend the consultation call",
            "purpose of attending consultation",
            "why book a consultation",
            "may i know why should i need to attend the consulation",
            "may i know why should i need to attend the consultation",
            "why should i need to attend the consultation",
            "why should i need to attend the consulation",
            "why need to attend consultation",
            "why do i need to attend consultation",
            "why do i need to attend the consultation",
        ],
        answer=(
            "The 1-on-1 consultation helps assess your background, career goals, and technical readiness to recommend the most suitable learning track and project roadmap. During the session, an advisor reviews your profile, discusses curriculum phases, explains hands-on capstone projects, and answers your specific questions about schedules, fees, and career support."
        ),
        intent_path="SUPPORT.consultation",
        topic="consultation_info",
        required_facts=[
            "assess your background",
            "career goals",
            "recommend the most suitable learning track",
            "reviews your profile",
            "curriculum phases"
        ],
        forbidden_facts=[
            "consultation fee is mandatory",
            "instant enrollment required"
        ],
        entities=["Consultation Session", "Profile Assessment", "Career Guidance Track"],
        collection="faq",
        source="VS_Major FAQS for Automation.pdf",
        source_authority=100,
        version="7.1.0",
        is_current=True,
    ),
    # ── Q13: Program Fees, Pricing & EMI Options ─────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q13_FEES_STRUCTURE",
        question="What is the fee for the program?",
        aliases=[
            "what is the fee for the program",
            "what are the fees",
            "what is the course fee",
            "how much does the course cost",
            "what is the price of the course",
            "fee structure",
            "tell me about the fees",
            "are emi options available",
            "what are the payment options",
            "is there any scholarship",
            "course cost and emi",
            "how much to pay for the program",
            "fees and installments",
            "fees structure",
            "what is the fee",
            "how much is the fee"
        ],
        answer=(
            "Program fees vary depending on the chosen learning track (Data Analytics, Data Engineering, or Generative AI), duration, and applicable scholarships:\n\n"
            "• *Flexible 0% EMI Options:* We offer zero-cost monthly installment plans to support learners.\n"
            "• *Scholarships & Concessions:* Merit-based and profile-evaluated scholarship options are available.\n"
            "• *Personalized Fee Breakdown:* During your 1:1 consultation session, our senior advisor evaluates your background and provides the exact fee structure, batch schedule, and payment plan for your chosen track."
        ),
        intent_path="ENROLLMENT.fees",
        topic="fees_policy",
        required_facts=[
            "learning track",
            "EMI",
            "scholarships",
            "fee structure",
            "consultation"
        ],
        forbidden_facts=[
            "fee is 5000 only",
            "instant full payment mandatory"
        ],
        entities=["Program Fee", "0% EMI", "Scholarship", "Payment Options"],
        collection="faq",
        source="faq_doc.pdf",
        source_authority=100,
        version="7.2.0-retrieval-remediated",
        is_current=True,
    ),
    # ── Q14: Program Enrollment & Admission Procedure ────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q14_ENROLLMENT_PROCESS",
        question="What is the procedure to join the program?",
        aliases=[
            "what is the procedure to join the program",
            "what is the procedure to join",
            "how to join the program",
            "how can i join the program",
            "how to join",
            "what is the enrollment process",
            "enrollment process",
            "admission process",
            "steps to join the program",
            "what are the steps to join",
            "how do i enroll",
            "how to enroll in the program",
            "procedure to join",
            "admission procedure",
            "steps to enroll"
        ],
        answer=(
            "Our enrollment journey follows a structured 6-step process designed to guide learners from evaluation to onboarding:\n\n"
            "1. *Registration:* Register your interest online for your preferred learning track.\n"
            "2. *Program Presentation:* Attend the informative session with our Data Consultant Panel.\n"
            "3. *1-on-1 Consultation:* Meet with a Senior Data Scientist to evaluate your background and career goals.\n"
            "4. *Data Prescription:* Receive a personalized learning curriculum and track recommendation.\n"
            "5. *Enrollment Completion:* Confirm your seat and finalize batch schedule and payment terms.\n"
            "6. *Learning Access & Onboarding:* Get immediate access to course materials, learning platform, and meet your dedicated mentor."
        ),
        intent_path="ENROLLMENT.process",
        topic="admission_process",
        required_facts=[
            "Registration",
            "Consultation",
            "Data Prescription",
            "Enrollment",
            "Learning Access"
        ],
        forbidden_facts=[
            "direct payment without consultation"
        ],
        entities=["Enrollment Process", "Data Prescription", "Consultation Panel", "Registration"],
        collection="faq",
        source="faq_doc.pdf & organization_doc.pdf",
        source_authority=100,
        version="7.2.0-retrieval-remediated",
        is_current=True,
    ),
    # ── Q15: Program Eligibility & Prerequisites ─────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q15_ENROLLMENT_ELIGIBILITY",
        question="Who can join the program?",
        aliases=[
            "who can join the program",
            "am i eligible for this program",
            "who is eligible to join",
            "can freshers join",
            "can non-tech background join",
            "is coding knowledge required",
            "eligibility criteria for the program",
            "who can enroll",
            "qualification required",
            "eligibility",
            "am i eligible"
        ],
        answer=(
            "Analytics Avenue programs are open to learners from diverse educational and technical backgrounds:\n\n"
            "• *Beginner Friendly:* Complete beginners and non-technical graduates can join — no prior coding or math background is required.\n"
            "• *College Students & Freshers:* Suitable for final-year students and fresh graduates seeking high-growth data careers.\n"
            "• *Working Professionals:* Tailored tracks for software engineers, IT analysts, and domain professionals looking to upskill or transition into Data & AI.\n"
            "• *Profile Verification:* Your eligibility and best-fit track are assessed during the free 1-on-1 consultation session with our Senior Data Scientist."
        ),
        intent_path="ENROLLMENT.eligibility",
        topic="program_eligibility",
        required_facts=[
            "Beginner Friendly",
            "non-technical",
            "Freshers",
            "Working Professionals",
            "no prior coding"
        ],
        forbidden_facts=[
            "computer science degree mandatory"
        ],
        entities=["Eligibility Criteria", "Beginners", "Freshers", "Working Professionals"],
        collection="faq",
        source="faq_doc.pdf",
        source_authority=100,
        version="7.2.0-retrieval-remediated",
        is_current=True,
    ),
    # ── Q16: Career Transition Support ───────────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q16_CAREER_TRANSITION",
        question="How do you help me in my career transition?",
        aliases=[
            "how you help me in my career transistion",
            "how you help me in my career transition",
            "how do you help me in my career transition",
            "career transition support",
            "how do you support career transition",
            "can i switch my career to data analytics",
            "career switch support",
            "what makes analytics avenue career transition approach unique",
            "help in my career transition",
            "help me in my career transition",
            # NOTE: "what kind of projects and placement that you will give" was REMOVED.
            # That query contains BOTH a projects requirement AND a placement requirement.
            # It must NOT be short-circuited to a pure career-transition canonical answer.
            # Instead it is decomposed by build_requirements() Case 2 (domain+projects+placement).
            # Similarly, "projects and placement support for finance background" must go through
            # requirement-based retrieval so both finance_projects and placement_support are
            # independently retrieved and answered.
            "how do you help me switch to data analytics",
            "how will you support my career transition",
            "career transition guidance analytics avenue",
        ],
        answer=(
            "Analytics Avenue provides a dedicated career transition framework designed to help professionals successfully switch into Data & AI roles:\n\n"
            "• *1. Skill Upgrade:* Master job-ready competencies across Data Analytics, Python, SQL, Cloud Data Engineering, and Generative AI from fundamentals to advanced concepts.\n"
            "• *2. Strategic Career Guidance:* 1-on-1 career mapping to align your prior domain experience (e.g., sales, operations, finance) with in-demand data roles.\n"
            "• *3. Practical Industry Projects:* Build end-to-end projects across 9+ sectors to create a credible, employer-ready portfolio.\n"
            "• *4. Industry Certifications:* Dedicated guidance to complete 2 recognized cloud/data certifications (AWS, GCP, Databricks, or Snowflake).\n"
            "• *5. Job Readiness & Placement Access:* Resume repositioning, mock technical/HR rounds, and access to our 3 placement channels (organic job calls, project acquisition, and referral network)."
        ),
        intent_path="CAREER.transition",
        topic="career_transition",
        required_facts=[
            "Skill Upgrade",
            "Career Guidance",
            "Practical Industry Projects",
            "Industry Certifications",
            "Job Readiness"
        ],
        forbidden_facts=[
            "overnight placement guarantee"
        ],
        entities=["Career Transition", "Skill Upgrade", "Portfolio Building", "Certifications"],
        collection="faq",
        source="faq_doc.pdf",
        source_authority=100,
        version="7.2.0-retrieval-remediated",
        is_current=True,
    ),
    # ── Q17: Learning Mode / Online vs Offline ──────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q17_LEARNING_MODE",
        question="Is the program online or offline?",
        aliases=[
            "is the program online or offline",
            "is this program online or offline",
            "is it online or offline",
            "is the course online or offline",
            "online or offline",
            "is your program online or classroom",
            "what is the delivery mode",
            "is this a live online or offline course",
            "online classes or offline classes",
            "is this online or in-person",
            "is class online or offline",
            "are classes online or offline",
            "mode of the program",
            "program mode",
        ],
        answer=(
            "The program is delivered in a *Live Online + Monthly Offline* hybrid model:\n\n"
            "• *Live Online Sessions:* Weekend interactive live classes accessible nationwide across India. "
            "You get full cloud lab access and live interaction with instructors every Saturday.\n"
            "• *Monthly Offline Meetups:* In-person technical workshops and meetups held monthly in Chennai "
            "with Senior Data Scientists for hands-on collaboration and networking.\n"
            "• *Recorded Access:* All live sessions are recorded and available for revision anytime."
        ),
        intent_path="COURSE.mode",
        topic="learning_mode",
        required_facts=[
            "Live Online Sessions",
            "nationwide across India",
            "Monthly Offline Meetups",
            "Chennai",
            "Recorded Access"
        ],
        forbidden_facts=["only offline", "only online"],
        entities=["Learning Mode", "Live Online", "Offline Meetups", "Recorded Sessions"],
        collection="faq",
        source="official_brochure_and_website_2026",
        source_authority=100,
        version="7.2.0-remediated",
        is_current=True,
    ),
    # ── Q18: Compound Curriculum and Learning Mode ────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q18_CURRICULUM_AND_MODE",
        question="What will you teach and is the program online or offline?",
        aliases=[
            "what all will you teach and is this program online or offline",
            "what will you teach and is the program online or offline",
            "what do you teach and is it online or offline",
            "what all will you teach and is it online or offline",
            "what all do you teach and is this program online or offline",
            "curriculum and mode of the program",
            "what is the curriculum and delivery mode",
        ],
        answer=(
            "Here is a complete overview of what we teach and our learning delivery mode:\n\n"
            "📚 *Curriculum Progression (3 Phases):*\n"
            "• *Phase 1 — Data Analytics Foundation (Weeks 1–4):* Advanced Excel, SQL & MySQL, Power BI & DAX, Python for Analytics, and Exploratory Data Analysis (EDA).\n"
            "• *Phase 2 — Machine Learning & Applied AI (Weeks 5–8):* Supervised & Unsupervised ML, Feature Engineering, Model Evaluation, and FastAPI Model Serving.\n"
            "• *Phase 3 — Generative AI & Agentic Systems (Weeks 9–12+):* Transformer Architectures, Advanced Prompt Engineering, Production RAG (LangChain/FAISS), Multi-Agent Systems (LangGraph), and Parameter-Efficient Fine-Tuning (PEFT/LoRA).\n\n"
            "🖥️ *Learning Format & Delivery Mode:*\n"
            "• *Live Online:* Weekend interactive live classes (Saturday sessions) with full cloud lab access accessible nationwide across India.\n"
            "• *Monthly Offline Meetups:* In-person technical workshops in Chennai with Senior Data Scientists.\n"
            "• *Recorded Access:* Complete recordings of every live session available 24/7 for revision."
        ),
        intent_path="COURSE.curriculum",
        topic="curriculum_and_mode",
        required_facts=[
            "Phase 1",
            "Phase 2",
            "Phase 3",
            "Live Online",
            "Monthly Offline"
        ],
        forbidden_facts=["fees are", "admission is closed"],
        entities=["Curriculum", "Delivery Mode", "Live Online", "Monthly Offline Meetups"],
        collection="faq",
        source="official_brochure_and_curriculum_2026",
        source_authority=100,
        version="7.2.0-remediated",
        is_current=True,
    ),
    # ── Q19: Generative AI Curriculum ────────────────────────────────────────
    CanonicalFAQEntity(
        faq_id="AA_Q19_GENAI_CURRICULUM",
        question="What is the curriculum covered in Generative AI?",
        aliases=[
            "what are the cirriculum covered in gen ai",
            "what are the curriculum covered in gen ai",
            "what is the curriculum covered in gen ai",
            "what are the curriculum covered in generative ai",
            "what is the curriculum covered in generative ai",
            "what all is covered in gen ai",
            "what topics are covered in gen ai",
            "what is taught in gen ai",
            "generative ai curriculum",
            "gen ai curriculum",
            "gen ai syllabus",
            "generative ai syllabus",
            "what do you teach in gen ai",
            "what are the modules in generative ai",
        ],
        answer=(
            "Our *Generative AI & Agentic Systems* track (Phase 3) covers end-to-end production AI engineering:\n\n"
            "• *Module 1 — Transformer Architectures & LLM Foundations:* Self-attention mechanisms, tokenization, embeddings, and modern transformer architectures.\n"
            "• *Module 2 — Advanced Prompt Engineering & Guardrails:* Few-shot prompting, structured JSON output contracts, system instructions, and safety guardrails.\n"
            "• *Module 3 — Production Retrieval-Augmented Generation (RAG):* Vector databases (FAISS, ChromaDB), semantic search, hybrid retrieval, reranking, and document reasoning with LangChain.\n"
            "• *Module 4 — Multi-Agent Systems & Workflows:* State-driven autonomous agent pipelines, routing, tool calling, and human-in-the-loop flows using LangGraph.\n"
            "• *Module 5 — Fine-Tuning & Model Deployment:* Parameter-Efficient Fine-Tuning (PEFT/LoRA), quantization, and production API serving with FastAPI.\n\n"
            "🛠️ *Tools Covered:* LangChain, LangGraph, FAISS, ChromaDB, Hugging Face, PEFT/LoRA, and FastAPI."
        ),
        intent_path="COURSE.curriculum",
        topic="genai_curriculum",
        required_facts=[
            "Transformer Architectures",
            "Prompt Engineering",
            "Production Retrieval-Augmented Generation",
            "Multi-Agent Systems",
            "Fine-Tuning",
            "LangChain",
            "LangGraph"
        ],
        forbidden_facts=["placement guarantee 100%"],
        entities=["Generative AI", "LangChain", "LangGraph", "FAISS", "RAG", "PEFT/LoRA"],
        collection="faq",
        source="official_curriculum_2026",
        source_authority=100,
        version="7.2.0-remediated",
        is_current=True,
    ),
]


# ── Canonical Projects Registry (Complete, Entity-Retrievable) ───────────────
CANONICAL_PROJECTS_REGISTRY: List[CanonicalProjectEntity] = [
    # ── Data Analytics Program (6 Authoritative Projects) ─────────────────────
    CanonicalProjectEntity(
        project_id="proj_da_01",
        program="Data Analytics",
        program_slug="data_analytics",
        project_name="Marketing Analytics & Campaign ROI Dashboard",
        domain="Marketing & Digital Advertising",
        description="End-to-end multi-channel marketing attribution, lead conversion funnel analytics, and social media advertising ROI dashboards built with Power BI and SQL.",
        skills=["Power BI", "SQL", "DAX", "Data Modeling", "Excel", "Marketing Attribution"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_da_02",
        program="Data Analytics",
        program_slug="data_analytics",
        project_name="Supply Chain Demand Forecasting & Inventory Optimization",
        domain="Supply Chain & Logistics",
        description="Demand forecasting models, safety stock optimization, supplier performance reporting, and fulfillment tracking using Python and Power BI.",
        skills=["Python", "Pandas", "Power BI", "SQL", "Forecasting", "Inventory Modeling"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_da_03",
        program="Data Analytics",
        program_slug="data_analytics",
        project_name="Healthcare Patient Vitals & Clinical Operations Intelligence",
        domain="Healthcare & Hospital Management",
        description="Interactive patient vitals monitoring, hospital bed occupancy forecasting, and clinical outcome intelligence dashboards built in Power BI and Tableau.",
        skills=["Power BI", "Tableau", "SQL", "Healthcare Analytics", "KPI Dashboards"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_da_04",
        program="Data Analytics",
        program_slug="data_analytics",
        project_name="Financial Revenue Tracking & BFSI Churn Modeling",
        domain="Banking, Financial Services & Insurance (BFSI)",
        description="Comprehensive revenue tracking, customer churn prediction, risk exposure modeling, and financial KPI reporting using SQL and Python.",
        skills=["SQL", "Python", "Power BI", "Risk Modeling", "Customer Churn", "Financial KPIs"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_da_05",
        program="Data Analytics",
        program_slug="data_analytics",
        project_name="E-Commerce Customer Segmentation & Lifetime Value (CLV)",
        domain="E-Commerce & Retail",
        description="RFM (Recency, Frequency, Monetary) segmentation, customer lifetime value (CLV) analysis, and cart abandonment funnel diagnosis.",
        skills=["Python", "SQL", "RFM Segmentation", "Power BI", "Exploratory Data Analysis"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_da_06",
        program="Data Analytics",
        program_slug="data_analytics",
        project_name="Automobile Fleet Management & Diagnostic Analytics",
        domain="Automobile & Fleet Operations",
        description="Vehicle diagnostics telemetry reporting, fleet maintenance cost tracking, and predictive service scheduling dashboards.",
        skills=["Power BI", "Python", "SQL", "Diagnostics", "Fleet Analytics"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),

    # ── Data Engineering Program (3 Authoritative Projects) ───────────────────
    CanonicalProjectEntity(
        project_id="proj_de_01",
        program="Data Engineering",
        program_slug="data_engineering",
        project_name="Telemetry IoT Sensor Streaming Pipeline",
        domain="Manufacturing & IoT",
        description="Real-time streaming data ingestion pipeline using Apache Spark / PySpark, AWS S3, and Databricks for IoT anomaly detection.",
        skills=["Apache Spark", "PySpark", "Databricks", "AWS S3", "Python", "Kafka"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_de_02",
        program="Data Engineering",
        program_slug="data_engineering",
        project_name="Enterprise Cloud Data Warehouse ETL Pipeline",
        domain="Enterprise Data Warehousing",
        description="Scalable cloud ETL/ELT architecture transferring raw transactional data into Snowflake and Google BigQuery with automated schema validations.",
        skills=["Snowflake", "Google BigQuery", "SQL", "Python", "ETL Pipelines", "dbt"],
        source="official_brochure_page_20",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_de_03",
        program="Data Engineering",
        program_slug="data_engineering",
        project_name="Real-Time Event Ingestion & Transformation Engine",
        domain="FinTech & E-Commerce Transactions",
        description="High-throughput event streaming pipeline integrating Apache Kafka with Spark SQL for low-latency transaction processing.",
        skills=["Apache Kafka", "Spark SQL", "Data Pipelines", "Python", "Cloud Storage"],
        source="official_brochure_page_20",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),

    # ── Machine Learning Program (3 Authoritative Projects) ───────────────────
    CanonicalProjectEntity(
        project_id="proj_ml_01",
        program="Machine Learning",
        program_slug="machine_learning",
        project_name="Customer Churn Prediction & Retention Modeling",
        domain="Telecom & Subscription Services",
        description="Supervised machine learning pipeline with Scikit-learn: automated feature engineering, hyperparameter tuning, and ROC-AUC model evaluation.",
        skills=["Scikit-learn", "Python", "Feature Engineering", "Classification", "Model Tuning"],
        source="official_brochure_page_19",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_ml_02",
        program="Machine Learning",
        program_slug="machine_learning",
        project_name="Industrial Predictive Maintenance & Anomaly Detection",
        domain="Smart Manufacturing",
        description="Time-series sensor anomaly detection and machine failure prediction using unsupervised learning and ensemble models.",
        skills=["Machine Learning", "Time-Series", "Anomaly Detection", "Scikit-Learn", "Python"],
        source="official_brochure_page_8",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_ml_03",
        program="Machine Learning",
        program_slug="machine_learning",
        project_name="Multi-Sector Demand & Sales Forecasting Engine",
        domain="Retail & E-Commerce",
        description="Automated time-series forecasting engine with ARIMA, Prophet, and XGBoost for quarterly revenue and inventory projections.",
        skills=["XGBoost", "Time-Series Forecasting", "Python", "Pandas", "Scikit-Learn"],
        source="official_brochure_page_19",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),

    # ── Generative AI Program (3 Authoritative Projects) ─────────────────────
    CanonicalProjectEntity(
        project_id="proj_genai_01",
        program="Generative AI",
        program_slug="generative_ai",
        project_name="Enterprise RAG Assistant with Hybrid Search",
        domain="Enterprise Knowledge Management",
        description="Production-grade Retrieval-Augmented Generation system using LangChain, Vector Databases (FAISS/Chroma), and LLMs for grounded Q&A.",
        skills=["LangChain", "Vector Databases", "FAISS", "ChromaDB", "RAG", "LLMs", "Python"],
        source="official_brochure_page_22",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_genai_02",
        program="Generative AI",
        program_slug="generative_ai",
        project_name="Autonomous Agentic AI Workflow with LangGraph",
        domain="Intelligent Process Automation",
        description="Multi-agent autonomous system executing complex multi-step tasks using LangGraph state graphs, function calling, and tool execution.",
        skills=["LangGraph", "Agentic AI", "Function Calling", "Tool Execution", "Python"],
        source="official_brochure_page_22",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
    CanonicalProjectEntity(
        project_id="proj_genai_03",
        program="Generative AI",
        program_slug="generative_ai",
        project_name="Domain-Specific Open-Source LLM Fine-Tuning & Deployment",
        domain="AI Infrastructure & MLOps",
        description="Fine-tuning open-source LLMs (Llama/Mistral) using PEFT/LoRA on Hugging Face, followed by containerized FastAPI model deployment.",
        skills=["Hugging Face", "PEFT/LoRA", "Fine-Tuning", "FastAPI", "Docker", "Model Deployment"],
        source="official_brochure_page_22",
        source_authority=AUTHORITY_OFFICIAL_BROCHURE,
        effective_date="2026-01-01",
        is_current=True,
    ),
]


# ── Authoritative Technical Concepts ─────────────────────────────────────────
CANONICAL_TECHNICAL_CONCEPTS: Dict[str, Dict[str, Any]] = {
    "sql": {
        "title": "Core Concepts in SQL (Structured Query Language) & MySQL",
        "content": (
            "SQL (Structured Query Language) and MySQL are the standard tools for querying, manipulating, and managing relational databases. "
            "Core concepts include:\n"
            "• Data Retrieval & Filtering: `SELECT`, `WHERE`, `DISTINCT`, `ORDER BY` for extracting target records.\n"
            "• Aggregation & Grouping: `GROUP BY` with aggregate functions (`COUNT`, `SUM`, `AVG`, `MIN`, `MAX`) and `HAVING` filters.\n"
            "• Table Joins: Combining relational data using `INNER JOIN`, `LEFT JOIN`, `RIGHT JOIN`, and `FULL OUTER JOIN` based on primary/foreign keys.\n"
            "• Subqueries & CTEs: Writing modular queries using Common Table Expressions (`WITH` clauses) and nested subqueries.\n"
            "• Window Functions: Advanced analytical calculations across record sets using `ROW_NUMBER()`, `RANK()`, `DENSE_RANK()`, `LEAD()`, and `LAG()` over partitions.\n"
            "• Performance Optimization: Designing database indexes, schema normalization, and optimizing query execution plans."
        ),
        "source": "official_curriculum_sql_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "python": {
        "title": "Core Concepts in Python for Data Analytics & AI",
        "content": (
            "Python is the primary language for data engineering, analytics, and AI modeling. Core concepts include:\n"
            "• Data Structures: Lists, Dictionaries, Tuples, Sets, and list/dict comprehensions.\n"
            "• Data Manipulation with Pandas: Series, DataFrames, indexing, filtering, handling missing values, `groupby`, and merging datasets.\n"
            "• Numerical Computing with NumPy: Vectorized n-dimensional arrays, mathematical operations, and broadcasting.\n"
            "• Data Visualisation: Creating statistical charts and exploratory visuals with Matplotlib and Seaborn.\n"
            "• Functions & Modular OOP: Writing reusable functions, decorators, classes, and object-oriented architectures.\n"
            "• Exploratory Data Analysis (EDA): Feature distribution analysis, correlation metrics, outlier treatment, and data cleaning."
        ),
        "source": "official_curriculum_python_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "power_bi": {
        "title": "Core Concepts in Power BI & Business Intelligence",
        "content": (
            "Power BI is Microsoft's enterprise business intelligence and data visualization suite. Core concepts include:\n"
            "• Power Query (ETL): Extracting, cleaning, transforming, and merging disparate data sources into clean models.\n"
            "• Data Modeling: Creating Star Schema and Snowflake Schema relationships with proper cardinality and cross-filtering.\n"
            "• DAX (Data Analysis Expressions): Writing measures and calculated columns using `CALCULATE`, `SUMX`, `FILTER`, and Time Intelligence functions (`TOTALYTD`, `SAMEPERIODLASTYEAR`).\n"
            "• Dashboard Design: Building executive KPIs, drill-through reports, interactive filters, and visual storytelling.\n"
            "• Power BI Service: Report publishing, scheduled automatic data refreshes, and enterprise role-based security (RLS)."
        ),
        "source": "official_curriculum_powerbi_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "statistics": {
        "title": "Core Concepts in Statistics & Probability for Data Science",
        "content": (
            "Statistics provides the mathematical foundation for analyzing patterns and making data-driven inferences. Core concepts include:\n"
            "• Descriptive Statistics: Measures of central tendency (Mean, Median, Mode) and dispersion (Variance, Standard Deviation, IQR).\n"
            "• Probability Distributions: Normal, Binomial, Poisson distributions, and Central Limit Theorem (CLT).\n"
            "• Inferential Statistics & Hypothesis Testing: Null/Alternative hypotheses, p-values, t-tests, z-tests, ANOVA, and Chi-Square tests.\n"
            "• Correlation & Regression: Pearson/Spearman correlation coefficients and Ordinary Least Squares (OLS) regression.\n"
            "• A/B Testing: Designing controlled experiments, sample size estimation, and assessing statistical significance."
        ),
        "source": "official_curriculum_statistics_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "machine_learning": {
        "title": "Core Concepts in Machine Learning & Applied AI",
        "content": (
            "Machine Learning enables computers to learn predictive patterns from historical data. Core concepts include:\n"
            "• Supervised Learning: Predicting continuous targets (Linear Regression, Ridge, Lasso) and discrete labels (Logistic Regression, Decision Trees, Random Forests, XGBoost).\n"
            "• Unsupervised Learning: Discovering inherent structure using Clustering (K-Means, Hierarchical) and Dimensionality Reduction (PCA).\n"
            "• Feature Engineering: Categorical encoding (One-Hot, Target), feature scaling (StandardScaler, MinMaxScaler), and interaction terms.\n"
            "• Model Evaluation: Train/test splitting, K-Fold cross-validation, Precision, Recall, F1-Score, ROC-AUC, and Confusion Matrix analysis.\n"
            "• Bias-Variance Tradeoff: Preventing overfitting/underfitting through regularization and hyperparameter tuning (GridSearchCV, Optuna)."
        ),
        "source": "official_curriculum_ml_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "generative_ai": {
        "title": "Core Concepts in Generative AI & Large Language Models (LLMs)",
        "content": (
            "Generative AI focuses on neural models that generate text, code, and insights based on prompt instructions. Core concepts and software industry implementations include:\n"
            "• Production RAG Systems (Enterprise RAG Assistant): Grounding LLM answers in external domain knowledge using LangChain, dense vector embeddings (FAISS/Chroma), and hybrid keyword search.\n"
            "• Autonomous Agentic Workflows: Multi-agent autonomous systems equipped with tools, memory, and state machines (LangGraph) to plan and execute multi-step workflows.\n"
            "• Fine-Tuning & Model Deployment: Adapting pre-trained foundation models (Llama, Mistral) to domain datasets using Parameter-Efficient Fine-Tuning (PEFT/LoRA) with FastAPI deployment.\n"
            "• Transformers Architecture & Prompt Engineering: Self-attention mechanisms, structured JSON contracts, few-shot prompting, and guardrails."
        ),
        "source": "official_curriculum_genai_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "healthcare_analytics": {
        "title": "Healthcare & Medical Data Analytics in AI",
        "content": (
            "Healthcare and medical data analytics leverage AI and business intelligence to transform clinical patient data into actionable operational insights. Core concepts include:\n"
            "• Healthcare Patient Vitals & Clinical Monitoring: Interactive patient vitals monitoring, hospital bed occupancy forecasting, and clinical outcome intelligence dashboards built in Power BI and SQL.\n"
            "• Operational Intelligence: Forecasting hospital capacity, resource allocation, and bed occupancy rates in Power BI and Tableau.\n"
            "• Clinical Predictive Modeling: Utilizing machine learning algorithms to analyze patient records, identify disease patterns, support diagnosis, generate clinical insights, and predict health outcomes.\n"
            "• Data Privacy & Compliance: Healthcare data governance, HIPAA compliance standards, and anonymized clinical analytics."
        ),
        "source": "official_curriculum_healthcare_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "data_engineering": {
        "title": "Core Concepts in Data Engineering & Cloud Data Pipelines",
        "content": (
            "Data Engineering designs and maintains the architecture, pipelines, and data storage for reliable downstream analytics and AI. Core concepts include:\n"
            "• ETL/ELT Architectures: Designing batch and streaming pipelines to Extract, Transform, and Load raw data into clean formats.\n"
            "• Distributed Computing with Apache Spark: In-memory distributed dataset transformations using PySpark DataFrame APIs and Spark SQL.\n"
            "• Lakehouse & Data Warehousing: Modern Delta Lake architecture on Databricks, Snowflake, and Google BigQuery.\n"
            "• Stream Processing: Managing high-throughput real-time message streams using Apache Kafka.\n"
            "• Pipeline Orchestration: Scheduling, monitoring, and automating resilient data workflows using tools like Apache Airflow."
        ),
        "source": "official_curriculum_de_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "ml_application": {
        "title": "Machine Learning in Manufacturing & Industrial Applications",
        "content": (
            "In manufacturing, Machine Learning is widely used for predictive maintenance, quality engineering anomaly detection, yield optimization, and supply-chain demand forecasting. Core applications include:\n"
            "• Predictive Maintenance: Vibration and sensor telemetry analysis to predict machine failures before they cause costly downtime.\n"
            "• Computer Vision Quality Inspection: Automated defect detection on production assembly lines.\n"
            "• Process Optimization: Real-time parameter tuning to reduce material scrap and maximize factory throughput."
        ),
        "source": "official_curriculum_ml_module",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    }
}


# ── Authoritative Curriculum Modules Registry (Bug 20) ──────────────────────
CANONICAL_CURRICULUM_MODULES: Dict[str, Dict[str, Any]] = {
    "machine_learning": {
        "program": "Machine Learning & Applied AI",
        "program_slug": "machine_learning",
        "modules": [
            "Module 1: Advanced Python, Vectorized NumPy & Data Wrangling with Pandas",
            "Module 2: Exploratory Data Analysis (EDA) & Statistical Inference",
            "Module 3: Supervised Learning (Linear/Logistic Regression, Decision Trees, Random Forests, XGBoost)",
            "Module 4: Unsupervised Learning & Dimensionality Reduction (K-Means, Hierarchical Clustering, PCA)",
            "Module 5: Hyperparameter Optimization, Cross-Validation & MLOps Deployment",
        ],
        "tools": ["Python", "Scikit-Learn", "Pandas", "NumPy", "XGBoost", "FastAPI"],
        "source": "official_curriculum_2026",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "generative_ai": {
        "program": "Generative AI & Agentic Systems",
        "program_slug": "generative_ai",
        "modules": [
            "Module 1: Transformer Architectures, Self-Attention & LLM Foundations",
            "Module 2: Advanced Prompt Engineering, Structured JSON Contracts & Guardrails",
            "Module 3: Production Retrieval-Augmented Generation (RAG) with Vector Databases (FAISS, Chroma, LangChain)",
            "Module 4: Multi-Agent Systems & Autonomous Workflows using LangGraph",
            "Module 5: Parameter-Efficient Fine-Tuning (PEFT/LoRA) & Containerized Deployment",
        ],
        "tools": ["LangChain", "LangGraph", "FAISS", "ChromaDB", "Hugging Face", "PEFT/LoRA", "FastAPI"],
        "source": "official_curriculum_2026",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "data_analytics": {
        "program": "Data Analytics",
        "program_slug": "data_analytics",
        "modules": [
            "Module 1: Advanced Excel & Business Performance Analytics",
            "Module 2: SQL for Analytics (CTEs, Window Functions, Complex Joins, Optimization)",
            "Module 3: Enterprise Business Intelligence & DAX Modeling in Power BI",
            "Module 4: Python for Data Analysis (Pandas, NumPy, Seaborn Visualizations)",
            "Module 5: Real-World Industry Capstone Dashboards & Reporting",
        ],
        "tools": ["SQL", "Power BI", "Python", "Pandas", "Excel", "DAX"],
        "source": "official_curriculum_2026",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    },
    "data_engineering": {
        "program": "Data Engineering",
        "program_slug": "data_engineering",
        "modules": [
            "Module 1: Advanced SQL & Cloud Data Warehousing (Snowflake, Google BigQuery)",
            "Module 2: Python for Data Engineering & Resilient ETL/ELT Architectures",
            "Module 3: Distributed Data Processing with Apache Spark & PySpark on Databricks",
            "Module 4: Real-Time Event Streaming with Apache Kafka",
            "Module 5: Pipeline Orchestration & Workflow Automation with Apache Airflow",
        ],
        "tools": ["Apache Spark", "PySpark", "Snowflake", "BigQuery", "Apache Kafka", "Airflow", "Python"],
        "source": "official_curriculum_2026",
        "source_authority": AUTHORITY_OFFICIAL_CURRICULUM,
    }
}


class CanonicalFactResolutionEngine:
    """
    Engine for resolving canonical facts, handling source conflicts,
    and retrieving structured entity collections.
    """

    @classmethod
    def resolve_fact(cls, conflict_group: str) -> Optional[CanonicalFact]:
        """
        Resolves the winning fact for a given conflict group using the source authority hierarchy:
        1. source_authority (highest wins)
        2. effective_date (most recent wins if authorities are equal)
        """
        candidates = [f for f in CANONICAL_FACTS_REGISTRY if f.conflict_group == conflict_group and f.verification_status == "verified"]
        if not candidates:
            return None

        # Sort by authority descending, then effective_date descending
        sorted_facts = sorted(
            candidates,
            key=lambda f: (f.source_authority, f.effective_date),
            reverse=True
        )
        return sorted_facts[0]

    @classmethod
    def get_canonical_location_profile(cls) -> Dict[str, Any]:
        """
        Returns the authoritative disambiguated location profile.
        Explicitly separates Headquarters, Registered Office, Operational Delivery Mode, and Meetup Venue.
        """
        hq_fact = cls.resolve_fact("location_headquarters")
        reg_fact = cls.resolve_fact("location_registered_office")
        mode_fact = cls.resolve_fact("location_operating_mode")
        contact_fact = cls.resolve_fact("company_contact")

        return {
            "headquarters": hq_fact.value if hq_fact else {"city": "Chennai", "state": "Tamil Nadu", "country": "India"},
            "registered_office": reg_fact.value if reg_fact else {"address": "4th floor, Awfis Rajkamal Pinnacle, Nungambakkam High Road, Chennai, Tamil Nadu 600006"},
            "operating_mode": mode_fact.value if mode_fact else {"mode": "Live Online Nationwide + Monthly Chennai Meetups"},
            "contact": contact_fact.value if contact_fact else {"website": "https://analyticsavenue.in"},
            "formatted_summary": (
                "📍 *Analytics Avenue Office & Location Details:*\n\n"
                "• *Headquarters / Registered Office:* 4th floor, Awfis Rajkamal Pinnacle, Nungambakkam High Road, opp. The Park Hotel, Thousand Lights West, Chennai, Tamil Nadu 600006, India.\n"
                "• *Learning Mode:* Live interactive online sessions nationwide across India.\n"
                "• *Offline Meetups:* Monthly offline meetups in Chennai with Senior Data Scientists.\n\n"
                "🌐 Website: https://analyticsavenue.in | 📧 Email: supportteam@analyticsavenue.in"
            )
        }

    @classmethod
    def get_company_profile(cls) -> Dict[str, Any]:
        """
        Returns authoritative organization identity and profile summary.
        Used for 'Is this Analytics Avenue?', 'What is Analytics Avenue?', etc.
        """
        ident_fact = cls.resolve_fact("company_identity")
        contact_fact = cls.resolve_fact("company_contact")
        return {
            "name": "Analytics Avenue",
            "headquarters": "Chennai, Tamil Nadu, India",
            "key_offerings": ["Data Analytics", "Data Engineering", "Generative AI", "AI & Machine Learning"],
            "identity": ident_fact.value if ident_fact else {},
            "contact": contact_fact.value if contact_fact else {},
            "formatted_summary": (
                "Yes, this is Analytics Avenue! 👋\n\n"
                "Analytics Avenue is a premier AI & Data Solutions organisation and professional EdTech institute. "
                "We provide industry-aligned learning programmes in Data Analytics, Data Engineering, Business Intelligence, and Generative AI "
                "with hands-on production projects and 1:1 mentorship from Senior MNC Data Scientists.\n\n"
                "How can I help you today? Feel free to ask about our programs, curriculum, projects, or mentors! 😊"
            )
        }

    @classmethod
    def get_all_canonical_faqs(cls) -> List[CanonicalFAQEntity]:
        """Retrieve all active canonical FAQ entities."""
        return [f for f in CANONICAL_FAQ_REGISTRY if f.is_current]

    @classmethod
    def get_canonical_faq_by_id(cls, faq_id: str) -> Optional[CanonicalFAQEntity]:
        """Retrieve canonical FAQ by exact ID."""
        for f in CANONICAL_FAQ_REGISTRY:
            if f.faq_id == faq_id and f.is_current:
                return f
        return None

    _FAQ_MATCH_STOPWORDS = {
        "may", "i", "know", "can", "you", "tell", "me", "what", "how", "why", "is", "the",
        "a", "an", "of", "for", "to", "in", "on", "about", "do", "does", "should", "would",
        "could", "please", "we", "our", "your", "this", "that", "these", "those", "it", "abt"
    }

    @classmethod
    def match_canonical_faq(
        cls,
        query: str,
        intent_path: str = ""
    ) -> Optional[Tuple[CanonicalFAQEntity, float]]:
        """
        High-precision canonical FAQ matcher using exact alias matching, token Jaccard similarity,
        content-word overlap, intent verification, and compound-query exclusion guards.

        Phase 2/15 safety invariants (production correctness):
        - Compound queries (domain background + projects AND/OR placement) are NEVER resolved
          to a single canonical FAQ — they require per-requirement multi-retrieval.
        - Semantic fallback threshold raised: 0.62 -> 0.72 to reduce false positives.
        - Intent-domain alignment verified on the semantic path.
        - Full audit log for every match/reject decision.

        Returns (CanonicalFAQEntity, confidence_score) where confidence >= 0.65 if matched,
        or None if compound-query guard fires or no confident match found.
        """
        if not query:
            return None

        q_clean = query.lower().strip()
        q_clean = re.sub(r"\b(cirriculum|curriculam|curriclum|cirriculam)\b", "curriculum", q_clean)
        q_clean = re.sub(r"\b(consulation|consualtion|consultion)\b", "consultation", q_clean)
        q_clean = re.sub(r"\b(transistion|transision)\b", "transition", q_clean)
        q_norm = re.sub(r"[^\w\s]", "", q_clean).strip()
        q_tokens = set(q_norm.split())
        q_content_tokens = q_tokens - cls._FAQ_MATCH_STOPWORDS

        # ── Compound-Query Exclusion Guard (Phase 2 / Phase 15) ───────────────
        # A query containing BOTH a domain-background signal AND (projects OR
        # placement) is a compound multi-requirement query.  No single canonical
        # FAQ can adequately answer it.  Reject immediately so build_requirements()
        # Case 2 handles it with per-requirement retrieval.
        _domain_signals = frozenset({
            "finance", "banking", "financial", "bfsi", "mechanical", "civil",
            "electrical", "nontech", "nonit", "mba", "commerce",
        })
        _project_signals = frozenset({"project", "projects", "capstone", "portfolio"})
        _placement_signals = frozenset({"placement", "placements", "job", "hiring", "interview"})
        has_domain = bool(_domain_signals & q_content_tokens)
        has_projects = bool(_project_signals & q_content_tokens)
        has_placement = bool(_placement_signals & q_content_tokens)
        if has_domain and (has_projects or has_placement):
            logger.info(
                "CANONICAL_FAQ_COMPOUND_GUARD | REJECTED | "
                "query=%.80s | has_domain=%s | has_projects=%s | has_placement=%s | "
                "decision=NULL->requirement-based multi-retrieval",
                query, has_domain, has_projects, has_placement
            )
            return None

        best_match: Optional[CanonicalFAQEntity] = None
        best_score: float = 0.0

        for faq in CANONICAL_FAQ_REGISTRY:
            if not faq.is_current:
                continue

            # 1. Exact alias or question match
            for alias in [faq.question.lower()] + [a.lower() for a in faq.aliases]:
                alias_norm = re.sub(r"[^\w\s]", "", alias).strip()
                if q_norm == alias_norm or q_clean == alias:
                    logger.info(
                        "CANONICAL_FAQ_EXACT_MATCH | faq_id=%s | score=1.0 | query=%.60s",
                        faq.faq_id, query
                    )
                    return faq, 1.0
                if (len(q_norm) > 15 and len(alias_norm) > 15) and (alias_norm in q_norm or q_norm in alias_norm):
                    score = min(len(alias_norm), len(q_norm)) / max(len(q_norm), len(alias_norm))
                    if score > best_score:
                        best_score = score
                        best_match = faq

            # 2. Token overlap / Jaccard similarity across aliases
            for alias in [faq.question.lower()] + [a.lower() for a in faq.aliases]:
                alias_tokens = set(re.sub(r"[^\w\s]", "", alias).split())
                if not alias_tokens:
                    continue

                # Raw token Jaccard
                intersection = q_tokens & alias_tokens
                union = q_tokens | alias_tokens
                raw_jaccard = len(intersection) / len(union) if union else 0.0

                # Content token Jaccard (stopwords removed)
                alias_content = alias_tokens - cls._FAQ_MATCH_STOPWORDS
                if alias_content and q_content_tokens:
                    content_intersection = q_content_tokens & alias_content
                    content_union = q_content_tokens | alias_content
                    content_jaccard = len(content_intersection) / len(content_union) if content_union else 0.0
                    content_recall = len(content_intersection) / len(alias_content) if alias_content else 0.0
                    jaccard = max(raw_jaccard, content_jaccard * 0.90 + content_recall * 0.10)
                else:
                    jaccard = raw_jaccard

                # If intent aligns, boost score
                if intent_path and faq.intent_path == intent_path:
                    jaccard += 0.20

                if jaccard > best_score:
                    best_score = jaccard
                    best_match = faq

        # Decision threshold for canonical FAQ matching
        if best_match and best_score >= 0.65:
            logger.info(
                "CANONICAL_FAQ_TOKEN_MATCH | faq_id=%s | score=%.3f | query=%.60s | intent=%s",
                best_match.faq_id, best_score, query, intent_path
            )
            return best_match, min(1.0, round(best_score, 3))

        # ── Semantic Embedding Fallback ────────────────────────────────────────
        # Threshold raised to 0.72 (was 0.62) to reduce false-positive canonical
        # matches from semantically adjacent but topically different queries.
        # Intent-domain alignment is enforced: CAREER.* must match CAREER.*, etc.
        try:
            semantic_matches = cls.semantic_search_canonical_faqs(
                query=q_clean, top_k=3, min_similarity=0.72
            )
            for s_faq, s_sim in semantic_matches:
                # Intent-domain alignment guard on semantic path
                if intent_path and s_faq.intent_path:
                    cur_domain = intent_path.split(".")[0]
                    faq_domain = s_faq.intent_path.split(".")[0]
                    if cur_domain != faq_domain and cur_domain not in ("GENERAL", "SUPPORT"):
                        logger.info(
                            "CANONICAL_FAQ_SEMANTIC_DOMAIN_MISMATCH | faq_id=%s | "
                            "query_domain=%s | faq_domain=%s | sim=%.4f | SKIPPED",
                            s_faq.faq_id, cur_domain, faq_domain, s_sim
                        )
                        continue
                logger.info(
                    "CANONICAL_FAQ_SEMANTIC_MATCH | faq_id=%s | score=%.4f | query=%.60s",
                    s_faq.faq_id, s_sim, query
                )
                return s_faq, s_sim
        except Exception as sem_err:
            logger.debug("Canonical FAQ semantic match fallback skipped: %s", sem_err)

        return None

    _FAQ_EMBEDDINGS_CACHE: Optional[Dict[str, Any]] = None

    @classmethod
    def _ensure_faq_embeddings(cls) -> Dict[str, Any]:
        """Cache normalized dense embeddings for all canonical FAQ entities."""
        if cls._FAQ_EMBEDDINGS_CACHE is not None:
            return cls._FAQ_EMBEDDINGS_CACHE

        try:
            import numpy as np
            from app.knowledge.embedding_service import get_embedding_service
            embed = get_embedding_service()
            cache: Dict[str, np.ndarray] = {}
            for faq in CANONICAL_FAQ_REGISTRY:
                if not faq.is_current:
                    continue
                # Representation combines question, aliases, and first 250 characters of answer
                text_rep = f"{faq.question} {' '.join(faq.aliases[:6])} {faq.answer[:250]}"
                emb = embed.embed_query(text_rep)
                norm = np.linalg.norm(emb)
                if norm > 0:
                    emb = emb / norm
                cache[faq.faq_id] = emb
            cls._FAQ_EMBEDDINGS_CACHE = cache
            logger.info(f"CANONICAL_FAQ_EMBEDDINGS_INITIALIZED | count={len(cache)}")
            return cache
        except Exception as e:
            logger.warning(f"Failed to initialize canonical FAQ embeddings: {e}")
            return {}

    @classmethod
    def semantic_search_canonical_faqs(
        cls,
        query: str,
        query_embedding: Optional[Any] = None,
        top_k: int = 3,
        min_similarity: float = 0.50
    ) -> List[Tuple[CanonicalFAQEntity, float]]:
        """
        Dense semantic retrieval over canonical FAQ bank.
        Returns top_k (CanonicalFAQEntity, cosine_similarity) matches where similarity >= min_similarity.
        """
        if not query and query_embedding is None:
            return []

        embeddings_cache = cls._ensure_faq_embeddings()
        if not embeddings_cache:
            return []

        import numpy as np
        if query_embedding is None:
            try:
                from app.knowledge.embedding_service import get_embedding_service
                embed = get_embedding_service()
                query_embedding = embed.embed_query(query)
            except Exception as e:
                logger.warning(f"Failed to embed query for canonical semantic search: {e}")
                return []

        q_norm = np.linalg.norm(query_embedding)
        if q_norm == 0:
            return []
        q_unit = query_embedding / q_norm

        scored: List[Tuple[CanonicalFAQEntity, float]] = []
        faq_by_id = {f.faq_id: f for f in CANONICAL_FAQ_REGISTRY}

        for faq_id, faq_emb in embeddings_cache.items():
            sim = float(np.dot(q_unit, faq_emb))
            if sim >= min_similarity and faq_id in faq_by_id:
                scored.append((faq_by_id[faq_id], round(sim, 4)))

        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

    @classmethod
    def get_canonical_placement_profile(cls) -> Dict[str, Any]:
        """
        Authoritative 5-Pillar Placement & Career Transition Profile for Analytics Avenue.
        """
        summary = (
            "Analytics Avenue provides a comprehensive, practical 5-pillar placement and career transition framework:\n\n"
            "• *1. Hands-on Industry Capstones:* Build production-grade, domain-specific projects across BFSI, E-commerce, Healthcare, and Tech to showcase on your portfolio.\n"
            "• *2. Guaranteed 1-Month Industry Internship:* Work on live client POCs under the direct supervision of Senior Data Scientists from leading MNCs.\n"
            "• *3. 1:1 Resume & LinkedIn Optimization:* Personalized profile reviews, ATS keyword alignment, and industry-standard formatting to maximize interview shortlists.\n"
            "• *4. Mock Technical & HR Interviews:* Practice real-world coding, system design, and behavioral interviews with senior practitioners.\n"
            "• *5. Direct Referral Drives & Alumni Network:* Access exclusive internal referral pipelines and connect with our 5,000+ member Data Professional Community."
        )
        return {
            "title": "Analytics Avenue Placement & Career Transition Support",
            "pillars": [
                "Hands-on Industry Capstones",
                "Guaranteed 1-Month Industry Internship",
                "1:1 Resume & LinkedIn Optimization",
                "Mock Technical & HR Interviews",
                "Direct Referral Drives & Alumni Network"
            ],
            "formatted_summary": summary,
            "source_authority": 100,
            "is_current": True
        }

    @classmethod
    def get_canonical_fee_profile(cls) -> Dict[str, Any]:
        """
        Authoritative Fee Structure & Payment Options Profile for Analytics Avenue.
        Verified against faq_doc.pdf (Chunks 147, 148, 221, 225) and VS_Major FAQS for Automation.pdf.
        """
        summary = (
            "Analytics Avenue program fees and payment options are structured based on learning tracks and career goals:\n\n"
            "• *Track-Based Fee Structure:* Fees vary depending on your chosen program track — Freshers (Industry-Ready Data & GenAI), Working Professionals (Advanced Career Upgrade), Career Switchers (Career Transition), or Internship Candidates.\n"
            "• *0% Interest EMI Plans:* We offer flexible zero-cost monthly installment options to support learners throughout their training.\n"
            "• *Scholarships & Concessions:* Merit-based and profile-evaluated scholarship options are available for eligible candidates.\n"
            "• *Transparent Consultation Breakdown:* Complete, transparent fee details and payment schedules are explained in detail during your free 1-on-1 consultation and Data Prescription session with a Senior Data Scientist before enrollment."
        )
        return {
            "title": "Analytics Avenue Program Fees & Payment Options",
            "pillars": [
                "Track-Based Fee Structure",
                "0% Interest EMI Plans",
                "Scholarships & Concessions",
                "Transparent Consultation Breakdown"
            ],
            "formatted_summary": summary,
            "source_authority": 100,
            "source_chunk_ids": ["572871204c06957d247ce9d85d592a9b", "89c4c1cb98fb40fcddbc4dc5e020c41e", "5d8445439092fce2ab40a8562f11e6a1"],
            "source_files": ["faq_doc.pdf", "VS_Major FAQS for Automation.pdf"],
            "knowledge_version": "7.2.0-retrieval-remediated",
            "is_current": True
        }

    @classmethod
    def get_canonical_enrollment_process_profile(cls) -> Dict[str, Any]:
        """
        Authoritative Enrollment & Onboarding Process Profile for Analytics Avenue.
        Verified against faq_doc.pdf (Chunks 143, 223) and organization_doc.pdf (Chunk 28).
        """
        summary = (
            "Our enrollment journey follows a clear, structured 6-step process:\n\n"
            "1. *Registration:* Register your interest online for your target learning track.\n"
            "2. *Program Presentation:* Attend the interactive presentation with our Data Consultant Panel.\n"
            "3. *1-on-1 Consultation:* Meet with a Senior Data Scientist for a personalized profile assessment.\n"
            "4. *Data Prescription:* Receive a customized skill roadmap and track recommendation aligned with your career goals.\n"
            "5. *Enrollment Completion:* Complete the formal enrollment process and payment schedule.\n"
            "6. *Learning Portal Access & Onboarding:* Get immediate access to course materials and meet your dedicated mentor."
        )
        return {
            "title": "Analytics Avenue Enrollment & Onboarding Process",
            "steps": [
                "Registration",
                "Program Presentation",
                "1-on-1 Consultation",
                "Data Prescription",
                "Enrollment Completion",
                "Learning Portal Access & Onboarding"
            ],
            "formatted_summary": summary,
            "source_authority": 100,
            "source_chunk_ids": ["26d6f869e3981fd26e6c60c4d2bc1a3c", "65bb42405b0a3865f2dd6d65532e355b", "d325b4577e8f91725324d597b427969d"],
            "source_files": ["faq_doc.pdf", "organization_doc.pdf"],
            "knowledge_version": "7.2.0-retrieval-remediated",
            "is_current": True
        }

    @classmethod
    def get_canonical_eligibility_profile(cls) -> Dict[str, Any]:
        """
        Authoritative Eligibility & Prerequisites Profile for Analytics Avenue.
        Verified against faq_doc.pdf (Chunk 142).
        """
        summary = (
            "Analytics Avenue programs are open to learners from all educational and technical backgrounds:\n\n"
            "• *Beginner Friendly:* Complete beginners and non-technical graduates can join — no prior coding or math background is required.\n"
            "• *College Students & Freshers:* Suitable for final-year students and fresh graduates seeking high-growth data careers.\n"
            "• *Working Professionals:* Tailored tracks for software engineers, IT analysts, and domain professionals looking to upskill or transition into Data & AI.\n"
            "• *Profile Verification:* Your eligibility and best-fit track are assessed during the free 1-on-1 consultation session with our Senior Data Scientist."
        )
        return {
            "title": "Analytics Avenue Program Eligibility",
            "pillars": [
                "Beginner Friendly (No prior coding required)",
                "College Students & Freshers",
                "Working Professionals",
                "1:1 Profile Verification"
            ],
            "formatted_summary": summary,
            "source_authority": 100,
            "source_chunk_ids": ["d3fbb3db4e1e326c2bc4a54c6096ddb7"],
            "source_files": ["faq_doc.pdf"],
            "knowledge_version": "7.2.0-retrieval-remediated",
            "is_current": True
        }

    @classmethod
    def get_canonical_career_transition_profile(cls) -> Dict[str, Any]:
        """
        Authoritative Career Transition Framework for Analytics Avenue.
        Verified against faq_doc.pdf (Chunk 163).
        """
        summary = (
            "Analytics Avenue's career transition approach provides end-to-end guidance for transitioning into Data & AI roles:\n\n"
            "• *1. Skill Upgrade:* Master job-ready competencies across Data Analytics, Python, SQL, Cloud Data Engineering, and Generative AI (Gen AI) from fundamentals to advanced concepts.\n"
            "• *2. Strategic Career Guidance:* 1-on-1 career mapping to align your prior domain experience (e.g., sales, operations, finance) with in-demand data roles.\n"
            "• *3. Practical Industry Projects:* Build end-to-end projects across 9+ sectors to create a credible, employer-ready portfolio.\n"
            "• *4. Industry Certifications:* Dedicated guidance to complete 2 recognized cloud/data certifications (AWS, GCP, Databricks, or Snowflake).\n"
            "• *5. Job Readiness & Placement Access:* Resume repositioning, mock technical/HR rounds, and access to our 3 placement channels (organic job calls, project acquisition, and referral network)."
        )
        return {
            "title": "Analytics Avenue Career Transition Framework",
            "pillars": [
                "Skill Upgrade",
                "Strategic Career Guidance",
                "Practical Industry Projects",
                "Industry Certifications",
                "Job Readiness & Placement Access"
            ],
            "formatted_summary": summary,
            "source_authority": 100,
            "source_chunk_ids": ["ef66e8060c71ea2c34d8653a019bcb67"],
            "source_files": ["faq_doc.pdf"],
            "knowledge_version": "7.2.0-retrieval-remediated",
            "is_current": True
        }

    @classmethod
    def get_all_canonical_programs(cls) -> List[Dict[str, Any]]:
        """Retrieve all currently active canonical programs."""
        from app.knowledge.entity_normalizer import EntityNormalizer
        return EntityNormalizer.get_all_canonical_programs()

    @classmethod
    def get_projects_for_program(
        cls,
        program_slug: Optional[str] = None,
        completeness_required: bool = True
    ) -> List[CanonicalProjectEntity]:
        """
        Retrieve authoritative project entities. If program_slug is provided,
        filters precisely for that program.
        """
        if not program_slug or program_slug in ("all", "general"):
            return [p for p in CANONICAL_PROJECTS_REGISTRY if p.is_current]

        matched = [
            p for p in CANONICAL_PROJECTS_REGISTRY
            if p.program_slug == program_slug and p.is_current
        ]
        return matched

    @classmethod
    def get_authoritative_project_count(cls, program_slug: str) -> int:
        """Returns the total authoritative count of projects for a given program."""
        return len(cls.get_projects_for_program(program_slug))

    @classmethod
    def get_technical_concept(cls, concept_key: str) -> Optional[Dict[str, Any]]:
        """Retrieve authoritative technical concept definition."""
        norm_key = concept_key.lower().replace(" ", "_").replace("-", "_")
        if norm_key in CANONICAL_TECHNICAL_CONCEPTS:
            return CANONICAL_TECHNICAL_CONCEPTS[norm_key]
        for k, v in CANONICAL_TECHNICAL_CONCEPTS.items():
            if k in norm_key or norm_key in k:
                return v
        return None

    @classmethod
    def get_curriculum_for_program(cls, program_slug: str) -> Optional[Dict[str, Any]]:
        """Retrieve authoritative curriculum breakdown for a program."""
        norm_slug = program_slug.lower().replace(" ", "_").replace("-", "_")
        if norm_slug in CANONICAL_CURRICULUM_MODULES:
            return CANONICAL_CURRICULUM_MODULES[norm_slug]
        for k, v in CANONICAL_CURRICULUM_MODULES.items():
            if k in norm_slug or norm_slug in k:
                return v
        return None

    @classmethod
    def get_curriculum_phase(cls, phase_number: int) -> Optional[CanonicalCurriculumPhase]:
        """Retrieve authoritative curriculum details for a specific phase (1, 2, or 3)."""
        for ph in CANONICAL_CURRICULUM_PHASES:
            if ph.phase_number == phase_number:
                return ph
        return None

    @classmethod
    def get_all_curriculum_phases(cls) -> List[CanonicalCurriculumPhase]:
        """Retrieve all 3 authoritative curriculum phases."""
        return list(CANONICAL_CURRICULUM_PHASES)

    @classmethod
    def get_curriculum_field(cls, phase: int, field_name: str) -> Any:
        """Field-level retrieval for curriculum phases (e.g. tools, core_modules, project_count)."""
        ph = cls.get_curriculum_phase(phase)
        if not ph:
            return None
        ph_dict = ph.to_dict()
        return ph_dict.get(field_name)

    @classmethod
    def get_mentor_field(cls, mentor_name: str, field_name: str) -> Any:
        """Field-level retrieval for a specific mentor."""
        name_lower = mentor_name.lower().strip()
        for m in CANONICAL_MENTORS_REGISTRY:
            if name_lower in m.name.lower():
                m_dict = m.to_dict()
                return m_dict.get(field_name)
        return None

    @classmethod
    def get_location_field(cls, field_name: str) -> Any:
        """Field-level retrieval for location facts."""
        profile = cls.get_canonical_location_profile()
        return profile.get(field_name)

    @classmethod
    def get_fee_field(cls, field_name: str) -> Any:
        """Field-level retrieval for fee and payment policies."""
        fees_fact = cls.resolve_fact("course_fee_policy")
        if fees_fact and isinstance(fees_fact.value, dict):
            return fees_fact.value.get(field_name)
        return "Custom learning track pricing with 0% interest EMI options."

    @classmethod
    def get_mentors_for_program(
        cls,
        program_slug: Optional[str] = None
    ) -> List[CanonicalMentorEntity]:
        """
        Retrieve authoritative mentor entities (Bug 17).
        If program_slug is specified, filters for mentors associated with that program.
        """
        if not program_slug or program_slug in ("all", "general"):
            return [m for m in CANONICAL_MENTORS_REGISTRY if m.is_current]

        norm_slug = program_slug.lower().replace(" ", "_").replace("-", "_")
        matched = [
            m for m in CANONICAL_MENTORS_REGISTRY
            if m.is_current and (norm_slug in m.programs or "all" in m.programs)
        ]
        return matched if matched else [m for m in CANONICAL_MENTORS_REGISTRY if m.is_current]

    @classmethod
    def get_all_mentors(cls) -> List[CanonicalMentorEntity]:
        """Returns all authoritative mentors across all programs."""
        return [m for m in CANONICAL_MENTORS_REGISTRY if m.is_current]


# ── Authoritative Mentors Registry (Brochure Page 3–6, Bug 17) ───────────────
CANONICAL_MENTORS_REGISTRY: List[CanonicalMentorEntity] = [
    CanonicalMentorEntity(
        mentor_id="mentor_00",
        name="Subramani",
        role="Founder & Chief Data Scientist",
        experience="8+ Years",
        domain="Cognizant / LatentView / Analytics Avenue",
        focus="Data science leadership, AI transformation, predictive modeling, telemetry & marketing analytics",
        skills=["Python", "Machine Learning", "Generative AI", "Telemetry Analytics", "Marketing Analytics", "Data Strategy"],
        programs=["data_analytics", "machine_learning", "generative_ai", "data_engineering", "all"],
        certifications=["Senior Data Scientist", "Chief Data Scientist"],
        source="official_brochure_page_3",
        source_authority=95,
    ),
    CanonicalMentorEntity(
        mentor_id="mentor_01",
        name="Prasanna",
        role="BI & Analytics Manager",
        experience="8+ Years",
        domain="MNC – BFSI & SaaS",
        focus="Enterprise reporting, real-time dashboards, AI-integrated BI",
        skills=["Power BI", "DAX", "Dashboard Design", "Copilot AI", "Azure Synapse"],
        programs=["data_analytics", "all"],
        certifications=["Power BI Certified"],
        source="official_brochure_page_4",
        source_authority=80,
    ),
    CanonicalMentorEntity(
        mentor_id="mentor_02",
        name="Nishanth",
        role="Data Engineer",
        experience="6+ Years",
        domain="MNC – Supply Chain & Cloud",
        focus="Cloud data architecture, pipeline automation, scalable ETL",
        skills=["SQL", "Databricks", "AWS Glue", "Apache Spark", "ETL Pipelines"],
        programs=["data_engineering", "data_analytics", "all"],
        certifications=["Databricks Certified"],
        source="official_brochure_page_4",
        source_authority=80,
    ),
    CanonicalMentorEntity(
        mentor_id="mentor_03",
        name="Deepak Raj Bala",
        role="AI / GenAI Specialist",
        experience="3+ Years",
        domain="MNC – Automobile & Telemetry",
        focus="GenAI product development, autonomous AI agents, MLOps",
        skills=["LangChain", "LLMs", "MLOps", "TensorFlow", "Claude"],
        programs=["generative_ai", "machine_learning", "all"],
        certifications=["TensorFlow Developer", "Google Cloud AI"],
        source="official_brochure_page_5",
        source_authority=80,
    ),
    CanonicalMentorEntity(
        mentor_id="mentor_04",
        name="Bala",
        role="Senior Data Scientist",
        experience="7+ Years",
        domain="Cognizant / BFSI & Retail",
        focus="Customer analytics, churn modelling, fraud detection",
        skills=["ML", "Predictive Modelling", "Python", "Gen AI"],
        programs=["machine_learning", "data_analytics", "all"],
        certifications=["IBM Data Science", "Cognizant Certified"],
        source="official_brochure_page_5",
        source_authority=80,
    ),
    CanonicalMentorEntity(
        mentor_id="mentor_05",
        name="Kishore",
        role="Data Science Lead",
        experience="6+ Years",
        domain="MNC – EdTech & E-commerce",
        focus="Business intelligence, market analytics, stakeholder reporting",
        skills=["Tableau", "Analytics Strategy", "Stakeholder Mgmt", "Agile", "Power BI"],
        programs=["data_analytics", "all"],
        certifications=["Tableau Desktop Specialist", "Agile BA"],
        source="official_brochure_page_6",
        source_authority=80,
    ),
    CanonicalMentorEntity(
        mentor_id="mentor_06",
        name="Rizwan Ahmed",
        role="Bio Research Analyst",
        experience="9+ Years",
        domain="MNC – Biotechnology Researcher",
        focus="Advanced statistics, causal inference, global client delivery",
        skills=["Statistical Modelling", "R", "Python", "Causal AI", "A/B Testing"],
        programs=["machine_learning", "data_analytics", "all"],
        certifications=["Stanford ML", "R Programming Specialist"],
        source="official_brochure_page_6",
        source_authority=80,
    ),
]
