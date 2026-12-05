"""
knowledge_base.py — Analytics Avenue Knowledge Provider

Architecture (Future-Ready RAG Abstraction)
-------------------------------------------
  KnowledgeProvider        : Abstract base class (interface contract).
  StaticKnowledgeProvider  : Concrete implementation — all data hardcoded,
                             no external calls, sub-millisecond lookup.
  RAGKnowledgeProvider     : (future) queries a vector DB / document store.

Switching from Static to RAG:
  1. Implement RAGKnowledgeProvider(KnowledgeProvider).
  2. Change the factory below to return RAGKnowledgeProvider().
  3. Zero changes required in FAQEngine or AIService.

Primary source of truth: https://analyticsavenue.in  (June 2026 snapshot)

IMPORTANT — Scope of this provider:
  • Admissions and learning programme enquiries.
  • Enterprise / business AI solutions enquiries.
  • General company identity, contact, and career information.

Usage
-----
    from app.services.knowledge_base import get_knowledge_provider

    kp = get_knowledge_provider()
    context = kp.get_system_context()   # → AI system prompt injection
    answer  = kp.get_faq_answer("who_is_aa")  # → deterministic FAQ
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Optional


# ─────────────────────────────────────────────────────────────────────────────
# Abstract Base Class
# ─────────────────────────────────────────────────────────────────────────────

class KnowledgeProvider(ABC):
    """Abstract interface for all knowledge sources."""

    @abstractmethod
    def get_course_info(self, topic: Optional[str] = None) -> str:
        """Return course / programme information, optionally filtered by topic."""

    @abstractmethod
    def get_faq_answer(self, question_key: str) -> Optional[str]:
        """Return a deterministic FAQ answer, or None if not found."""

    @abstractmethod
    def get_company_info(self) -> str:
        """Return company background and contact information."""

    @abstractmethod
    def get_system_context(self) -> str:
        """Return the full context string to inject into the AI system prompt."""


# ─────────────────────────────────────────────────────────────────────────────
# Static Knowledge Provider  (source: analyticsavenue.in, June 2026)
# ─────────────────────────────────────────────────────────────────────────────

class StaticKnowledgeProvider(KnowledgeProvider):
    """
    Analytics Avenue authoritative knowledge base.

    Covers two business segments:
      1. Learning Programmes  — individual / corporate upskilling
      2. Enterprise Solutions — AI, automation, analytics for businesses

    All data verified against https://analyticsavenue.in (June 2026).
    Edit the constants below to keep information current.
    """

    # ── Key statistics (from website) ────────────────────────────────────────
    STATS = {
        "consultations": "2,000+",
        "ml_models": "100+",
        "ai_automation_projects": "15+",
        "professionals_empowered": "1,000+",
        "nationwide_professionals": "500+",
        "guest_lectures_mous": "50+",
        "global_brands_worked_with": "15+",
        "sectors": "11+",
        "years": "3+",
    }

    # ── Key links ─────────────────────────────────────────────────────────────
    CONSULT_LINK  = "https://pages.razorpay.com/discussion"
    WEBSITE_LINK  = "https://analyticsavenue.in"
    CAREERS_LINK  = "https://analyticsavenue.in/careers"
    MEETUP_REEL   = "https://www.instagram.com/reel/DJ__-IGpJee/"

    # ── Consultant names — round-robin by lead DB id ──────────────────────────
    CONSULTANT_NAMES: List[str] = ["Deepak", "Madhu", "Lokha", "Vetri", "Priya"]

    # ── Company identity ─────────────────────────────────────────────────────
    _COMPANY_INFO: str = """
Analytics Avenue — AI & Data Solutions company and EdTech organisation.
Mission: "To take data analytics from every home to every industry."

Two Business Segments:
  1. Learning Programmes  : Industry-ready AI & Data training for individuals, professionals,
                            and corporates — with expert mentorship and career guidance.
  2. Enterprise Solutions : AI transformation, intelligent automation, predictive analytics,
                            CRM pipelines, and data engineering services for businesses.

Key Facts (from analyticsavenue.in):
  • 2,000+  personal & professional consultations by the Data Scientists Panel
  • 100+    high-performance ML models — production-ready, highly accurate
  • 15+     Smart AI automation projects — streamline and automate workflows
  • 1,000+  professionals empowered with Data & AI skills
  • 500+    nationwide industry-ready professionals
  • 50+     guest lectures and MOUs — bridging academia with industry
  • 15+     global brands collaborated with (retail, manufacturing, healthcare,
            supply chain, and finance)
  • 11+     sectors with hands-on industry experience
  • 3+      years of transforming careers and businesses
  • Founder of the #UpSkillIndia movement

Monthly meetups in Chennai with Senior Data Scientists.
Faculty: Data Scientists & AI Engineers with international brand experience.

Contact:
  🌐 Website      : https://analyticsavenue.in
  📅 Consultation : https://pages.razorpay.com/discussion
  📧 Email        : support@analyticsavenue.in
""".strip()

    # ── Learning programme catalogue ─────────────────────────────────────────
    _COURSES: Dict[str, Dict] = {
        "data_engineering_genai": {
            "name": "Data Engineering + Generative AI Program",
            "label": "Flagship",
            "duration": "16 weeks",
            "mode": "Live Online — Weekly Saturday sessions",
            "audience": "Freshers, working professionals, career switchers",
            "topics": [
                "Data Engineering Fundamentals & ETL Pipelines",
                "SQL, Python & Pandas for Data Engineering",
                "Generative AI Foundations (LLMs — GPT, Gemini, Claude, Llama)",
                "Prompt Engineering & LangChain",
                "RAG (Retrieval-Augmented Generation) & Vector Databases",
                "Agentic AI & AI Workflow Automation",
                "Fine-tuning & Custom Model Building",
                "Real-world Industrial Capstone Projects",
                "Portfolio Building & Career Preparation",
            ],
            "certification": "Analytics Avenue Certified Data Engineer + GenAI Developer",
            "placement": True,
        },
        "data_analytics": {
            "name": "Data Analytics Program",
            "label": "Popular",
            "duration": "3–4 months",
            "mode": "Online / Offline",
            "audience": "Freshers, non-IT professionals, working professionals",
            "topics": [
                "Python for Data Analysis (NumPy, Pandas, Matplotlib)",
                "SQL & Database Querying",
                "Power BI & Tableau Dashboards",
                "Statistics & Probability for Data Science",
                "Business Intelligence Concepts",
                "Real-world Business Case Studies",
                "Capstone Projects",
            ],
            "certification": "Analytics Avenue Certified Data Analyst",
            "placement": True,
        },
        "generative_ai": {
            "name": "Generative AI Program",
            "label": "Trending",
            "duration": "2–3 months",
            "mode": "Online",
            "audience": "IT professionals, working professionals, freshers",
            "topics": [
                "Foundations of Generative AI",
                "Large Language Models (GPT, Llama, Gemini, Claude)",
                "Prompt Engineering",
                "LangChain & LlamaIndex",
                "RAG & Vector Databases",
                "Fine-tuning & PEFT",
                "Building AI Applications & Chatbots",
            ],
            "certification": "Analytics Avenue Certified GenAI Developer",
            "placement": True,
        },
        "artificial_intelligence_ml": {
            "name": "AI & Machine Learning Program",
            "label": "Core",
            "duration": "3–4 months",
            "mode": "Online",
            "audience": "IT professionals, freshers, working professionals",
            "topics": [
                "Machine Learning Algorithms (Supervised & Unsupervised)",
                "Python for ML (Scikit-learn, TensorFlow, PyTorch)",
                "Feature Engineering & Model Evaluation",
                "Deep Learning Fundamentals",
                "NLP & Text Analytics",
                "Predictive Modelling",
                "Industry Projects",
            ],
            "certification": "Analytics Avenue Certified AI & ML Professional",
            "placement": True,
        },
    }

    _ENTERPRISE_SOLUTIONS: Dict[str, str] = {
        "AI Solutions": "Custom Generative AI, Agentic AI, and Machine Learning solutions for business processes.",
        "CRM Pipeline Design": "End-to-end CRM automation, lead management, and sales pipeline optimisation.",
        "Sales Automation": "AI-driven WhatsApp, email, and outreach automation to grow your pipeline.",
        "Predictive Analytics": "Demand forecasting, churn prediction, and customer behaviour modelling.",
        "Business Intelligence": "Interactive Power BI and Tableau dashboards for real-time decision making.",
        "Data Engineering": "Scalable cloud data pipelines, ETL/ELT, and data warehouse architecture.",
        "AI Automation": "Streamline and automate workflows with 15+ smart AI automation systems delivered.",
        "Digital Marketing": "Data-driven digital marketing strategies and performance analytics.",
        "Web Application Development": "Full-stack web applications and AI-integrated platforms.",
        "Customer Analytics": "360° customer analytics, segmentation, and personalisation engines.",
        "Recommendation Systems": "AI-powered product and content recommendation engines.",
        "Business Process Automation": "End-to-end intelligent automation of manual business processes.",
        "Enterprise AI Consulting": "Strategic AI transformation consulting for organisations.",
        "Marketing Analytics": "Campaign analytics, attribution modelling, and ROI dashboards.",
    }

    # ── Deterministic FAQ answers ─────────────────────────────────────────────
    _FAQS: Dict[str, str] = {

        # ── Identity & greeting ───────────────────────────────────────────────

        "greeting": (
            "Hi there! 👋 Welcome to *Analytics Avenue*. We are an AI & Data company "
            "specialising in upskips for individuals and enterprises.\n\n"
            "How can I help you today? 😊"
        ),

        "help": (
            "I'm here to help you with Analytics Avenue's courses and enterprise solutions! 😊\n\n"
            "You can ask me about:\n"
            "• Course details & curriculum\n"
            "• Batch timings & mode\n"
            "• Placements & internships\n"
            "• Fees & EMI options\n\n"
            "Or book a 1:1 consultation: https://pages.razorpay.com/discussion"
        ),

        "who_is_aa": (
            "*Analytics Avenue* is an AI & Data Solutions company and EdTech organisation. 🌍\n\n"
            "We specialise in:\n"
            "📚 *Learning Programmes* — Data Analytics, Data Engineering, and Generative AI.\n"
            "🏢 *Enterprise Solutions* — Custom AI, workflow automation, and cloud data pipelines.\n\n"
            "Our mission is to take data analytics from every home to every industry.\n"
            "👉 https://analyticsavenue.in"
        ),

        "about": (
            "*About Analytics Avenue* 🌍\n\n"
            "We are an AI & Data company. We empower individuals and enterprises by transforming "
            "data into real business impact.\n\n"
            "Led by experienced Data Scientists, we have delivered 100+ ML models for global brands "
            "and trained 1,000+ professionals.\n\n"
            "📅 Schedule a free 1:1 consultation: https://pages.razorpay.com/discussion"
        ),

        # ── YES / interested ──────────────────────────────────────────────────

        "yes_interested": (
            "*Great to hear you're interested!* 🎉\n\n"
            "Our flagship *Data Engineering + GenAI Program* is the perfect launchpad:\n"
            "→ Hands-on Data Engineering & real GenAI industrial projects\n"
            "→ LangChain, RAG, Agentic AI & LLM workflows\n"
            "→ Portfolio building + career mentoring support\n\n"
            "A Senior Data Consultant will be contacting you shortly. "
            "Please feel free to ask any other questions in the meantime!"
        ),

        # ── Courses & programmes ──────────────────────────────────────────────

        "courses_list": (
            "🌍 *Analytics Avenue offers the following upskilling programmes:*\n\n"
            "🎯 *Data Engineering + GenAI Program* (16 weeks — Flagship)\n"
            "📊 *Data Analytics Program* (3–4 months)\n"
            "✨ *Generative AI Program* (2–3 months)\n"
            "🤖 *AI & Machine Learning Program* (3–4 months)\n\n"
            "All courses feature live Saturday sessions, real-world projects, certifications, and career mentoring.\n\n"
            "📅 Schedule a free consultation to find the right course:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "send_curriculum": (
            "*Here's an overview of our Data Engineering + GenAI Program:* 📚\n\n"
            "📌 *Foundation:* Python, SQL, Data Engineering basics\n"
            "📌 *AI Core:* Prompt Engineering, LLMs (GPT, Gemini, Claude)\n"
            "📌 *Advanced AI:* LangChain, RAG, Vector Databases, Agentic AI\n"
            "📌 *Engineering:* ETL Pipelines, Cloud Data Infrastructure\n"
            "📌 *Projects:* Real-world industrial capstone projects\n"
            "📌 *Mentorship:* Portfolio building and career guidance\n\n"
            "🏆 *Duration:* 16 weeks | *Mode:* Live Saturday sessions\n\n"
            "📅 Book a personalised walkthrough:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "details_request": (
            "*Analytics Avenue — Programme Details* 🌍\n\n"
            "📚 *Duration:* 16 weeks (Flagship) | 3–4 months (Analytics/ML)\n"
            "👨‍🏫 *Faculty:* Data Scientists & AI Engineers (15+ global brands, 11+ sectors)\n"
            "💻 *Learning Mode:* Live interactive online sessions + recordings\n"
            "🛠 *Practical Focus:* Hands-on industrial capstone projects\n"
            "📍 *Monthly meetups:* Chennai with Senior Data Scientists\n\n"
            "Want a personalised walkthrough?\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Technologies ──────────────────────────────────────────────────────

        "technologies": (
            "🛠 *Technologies covered in our programmes:*\n\n"
            "📊 *Data & Analytics:* Python, SQL, Pandas, NumPy, Matplotlib\n"
            "📈 *Visualisation:* Power BI, Tableau\n"
            "🤖 *AI/ML:* Scikit-learn, TensorFlow, PyTorch\n"
            "✨ *GenAI:* GPT, Gemini, Claude, Llama, LangChain, LlamaIndex\n"
            "🔍 *RAG & Search:* Vector Databases, Pinecone, ChromaDB\n"
            "⚙️ *Data Eng:* ETL Pipelines, Hadoop, Apache Spark, Cloud Platforms\n\n"
            "Our curriculum is constantly updated to stay current with industry needs.\n"
            "👉 https://analyticsavenue.in"
        ),

        # ── Projects & internship ──────────────────────────────────────────────

        "projects": (
            "✅ *Yes! All our programmes include real-world industry projects.*\n\n"
            "Our learners work on:\n"
            "• *Capstone projects* built on actual business datasets\n"
            "• *Industry case studies* from retail, healthcare, finance, and more\n"
            "• *GenAI applications* — chatbots, RAG pipelines, AI dashboards\n\n"
            "Every project becomes part of your *professional portfolio* — "
            "strengthening your career profile.\n\n"
            "📅 Learn more: https://pages.razorpay.com/discussion"
        ),

        "internship": (
            "✅ *Yes — Analytics Avenue offers internship opportunities!*\n\n"
            "Our internship programme is designed to give you:\n"
            "• Real-world project experience with live industry data\n"
            "• Mentorship from working Data Scientists and AI Engineers\n"
            "• Portfolio-worthy deliverables\n"
            "• Direct guidance for career growth\n\n"
            "Internships are available for learners who complete our programmes.\n\n"
            "📅 Book a consultation to discuss your eligibility:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Who can join ──────────────────────────────────────────────────────

        "who_can_join": (
            "Our programmes are open to anyone with the drive to succeed in AI and data! 🌍\n\n"
            "✅ *Freshers* — Start your career with the right skills\n"
            "✅ *Working professionals* — Upskill without disrupting your career\n"
            "✅ *Non-IT / Non-coding background* — Our curriculum starts from basics\n"
            "✅ *Career switchers* — Transition into AI/Data roles\n\n"
            "No prior coding experience required for most of our programmes.\n\n"
            "📅 Let us help you find the right fit:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "freshers": (
            "Absolutely! *Freshers are very welcome.* 🎓\n\n"
            "Our programme takes you from zero to industry-ready:\n"
            "✅ Basics to advanced — step by step\n"
            "✅ Hands-on projects from Day 1\n"
            "✅ Portfolio building + career support\n\n"
            "📅 Book a free consultation:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Already employed ──────────────────────────────────────────────────

        "already_employed": (
            "Upskilling while employed is a smart career move! 💡\n\n"
            "Our *live Saturday sessions* are designed specifically for working professionals — "
            "no career disruption, maximum upside.\n\n"
            "Working professionals in our programmes have:\n"
            "✅ Transitioned into AI/ML and Data Engineering roles\n"
            "✅ Gained advanced skills while working\n"
            "✅ Gained hands-on exposure to industry case studies\n\n"
            "📅 Find the right track for your profile:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── No coding background ──────────────────────────────────────────────

        "no_coding_background": (
            "No coding background? *Absolutely no problem!* 🙌\n\n"
            "Many of our top alumni — including marketing professionals, business managers, "
            "teachers, and finance analysts — started with *zero coding experience*.\n\n"
            "Our curriculum starts from the very basics and builds up progressively.\n\n"
            "📅 Book a free consultation to assess your fit:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Non-IT background ──────────────────────────────────────────────────

        "non_it": (
            "Non-IT background is *not a barrier at all!* 🌟\n\n"
            "Analytics Avenue programmes are designed for people from all backgrounds:\n"
            "• Finance, Marketing, Operations, Healthcare, Manufacturing — all welcome.\n"
            "• The curriculum starts from basics and progresses at a manageable pace.\n\n"
            "📅 Book a consultation — we will personalise a learning path for you:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Placement ────────────────────────────────────────────────────────

        "placement": (
            "At Analytics Avenue, we provide placement assistance for our students. 💼\n\n"
            "Our career support includes:\n"
            "• Direct mapping of your profile to suitable positions through our 200+ partners\n"
            "• Alumni placed at top firms like EY, Amazon, Deloitte, KPMG, PwC, Wipro, Accenture, and TCS\n"
            "• Comprehensive resume guidance and profile enhancement\n"
            "• Mock interviews and detailed technical preparation\n"
            "• Access to career guidance sessions with industry experts\n\n"
            "📅 Book your free 1:1 consultation to talk about your goals:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "placement_partners": (
            "💼 *Our 200+ hiring partners include:*\n\n"
            "🏢 EY | Amazon | Deloitte | KPMG | PwC\n"
            "🏢 Wipro | Accenture | TCS | top-tier startups\n\n"
            "📅 Book your consultation to know more:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Career guidance ───────────────────────────────────────────────────

        "career_guidance": (
            "✅ *Yes — career guidance is a core part of what we do!*\n\n"
            "Every learner at Analytics Avenue gets:\n"
            "• Personalised career roadmap based on your goals\n"
            "• Mock interview preparation and profile building\n"
            "• LinkedIn profile and portfolio optimisation\n"
            "• Mentorship from working industry professionals\n\n"
            "📅 Start with a free 1:1 consultation:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Industries covered ────────────────────────────────────────────────

        "industries": (
            "🏭 *Industries covered in our programmes and solutions:*\n\n"
            "📦 Retail & E-commerce  |  🏥 Healthcare\n"
            "🏗 Manufacturing        |  🚚 Supply Chain & Logistics\n"
            "💰 Finance & Banking    |  📱 Technology\n\n"
            "Our faculty has hands-on experience across *11+ sectors* with global brands.\n\n"
            "📅 https://pages.razorpay.com/discussion"
        ),

        # ── Batch timing ──────────────────────────────────────────────────────

        "batch_timing": (
            "📅 *Upcoming batch details:*\n\n"
            "• New batch starts this upcoming week\n"
            "• Live sessions every *Saturday*\n"
            "• Monthly meetups in *Chennai* with Senior Data Scientists\n\n"
            "⚠️ *Seats are limited* — we keep batches small for quality mentorship.\n\n"
            "Book now to confirm your spot:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Consultation & booking ────────────────────────────────────────────

        "book_consultation": (
            "📅 *Book your FREE 1:1 Consultation with our Data Scientists!*\n\n"
            "Our consultants will help you:\n"
            "💭 Understand the right programme for your goals\n"
            "💭 Clarify your career or business questions\n"
            "💭 Explore how AI fits your specific background\n\n"
            "👉 Book here: https://pages.razorpay.com/discussion"
        ),

        "consult": (
            "📅 *Connect with our Data Scientists Panel!*\n\n"
            "Book your FREE 1:1 consultation:\n"
            "👉 https://pages.razorpay.com/discussion\n\n"
            "Our senior consultants will give you a personalised *career or business roadmap*. 🎯"
        ),

        "enroll_now": (
            "🎉 *Let's get you enrolled!*\n\n"
            "You're making one of the best investments in your career. 🚀\n\n"
            "📅 *Complete your enrollment here:*\n"
            "👉 https://pages.razorpay.com/discussion\n\n"
            "Our team will confirm your batch slot and share joining details right away! 🙌"
        ),

        # ── Scholarship / EMI ─────────────────────────────────────────────────

        "scholarship": (
            "💡 *We have flexible payment options:*\n\n"
            "✅ *0% EMI plans* — pay in comfortable instalments\n"
            "✅ *Scholarship eligibility* — based on your profile and motivation\n"
            "✅ *Corporate reimbursement support*\n\n"
            "📅 Speak with our consultant to check eligibility:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Objection handling ────────────────────────────────────────────────

        "need_to_think": (
            "Completely fair — take your time! 😊\n\n"
            "Just so you know — batch seats are limited and kept small for quality mentorship.\n\n"
            "When you're ready, book a free consultation and we will answer every question:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "not_interested": (
            "Completely understood! 🙏 No pressure at all.\n\n"
            "If you ever want to explore how AI or data can help your career or business, we're always here.\n\n"
            "🌐 https://analyticsavenue.in"
        ),

        # ── Certification ──────────────────────────────────────────────────────

        "certification": (
            "Upon successfully completing our programmes, you will receive: 📜\n\n"
            "1. *Certified Data Engineer + GenAI Developer* (Analytics Avenue)\n"
            "2. *Certified Data Analyst* (Analytics Avenue)\n"
            "3. *Certified GenAI Developer* (Analytics Avenue)\n\n"
            "These certifications validate your hands-on experience in building production-ready models and pipelines."
        ),

        # ── Online / offline mode ─────────────────────────────────────────────

        "mode_online": (
            "✅ *Yes — all programmes are available online via live interactive sessions!*\n\n"
            "• Weekly *Saturday* live classes\n"
            "• Recorded session access for revision\n"
            "• Monthly offline meetups in *Chennai*\n\n"
            "📅 Book a consultation: https://pages.razorpay.com/discussion"
        ),

        # ── Enterprise / business enquiries ───────────────────────────────────

        "enterprise_solutions": (
            "🏢 *Analytics Avenue — Enterprise AI & Data Solutions:*\n\n"
            "We partner with businesses for:\n"
            "🤖 *AI Solutions* — Generative AI, Agentic AI, Machine Learning\n"
            "🔄 *CRM & Sales Automation* — pipeline design, WhatsApp & email automation\n"
            "📊 *Business Intelligence* — Power BI, Tableau dashboards\n"
            "⚙️ *Data Engineering* — cloud data pipelines, ETL/ELT, data warehouses\n\n"
            "📅 Book an enterprise consultation:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "ai_automation": (
            "✅ *Analytics Avenue delivers Smart AI Automation solutions!*\n\n"
            "We have delivered *15+ AI automation projects* including:\n"
            "• WhatsApp & email sales automation (CRM pipelines)\n"
            "• Agentic AI workflows for business operations\n"
            "• Customer analytics and personalisation engines\n\n"
            "📅 Discuss your automation needs:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        "corporate_training": (
            "✅ *Yes — Analytics Avenue offers corporate upskilling programmes!*\n\n"
            "We help organisations build AI & Data capabilities:\n"
            "• Custom curriculum designed for your team's needs\n"
            "• Live training sessions by industry Data Scientists\n"
            "• Hands-on projects using your business domain\n\n"
            "📅 Talk to our enterprise team: https://pages.razorpay.com/discussion"
        ),

        # ── Contact & careers ──────────────────────────────────────────────────

        "contact": (
            "📬 *How to reach Analytics Avenue:*\n\n"
            "🌐 Website    : https://analyticsavenue.in\n"
            "📅 Consult    : https://pages.razorpay.com/discussion\n"
            "📧 Email      : support@analyticsavenue.in\n"
            "📱 WhatsApp   : Reply here anytime!\n\n"
            "Our team is available *Mon–Sat, 9 AM – 7 PM IST*."
        ),

        "careers": (
            "💼 *Interested in career opportunities?*\n\n"
            "We are always looking for passionate AI, Data, and EdTech professionals!\n\n"
            "Reach us at support@analyticsavenue.in with your CV."
        ),

        # ── Help / handoff ────────────────────────────────────────────────────

        "help": (
            "I'm here to help! 😊\n\n"
            "For personalised guidance, *book a free 1:1 consultation* with our team:\n"
            "📅 https://pages.razorpay.com/discussion"
        ),

        # ── Learner success stories ───────────────────────────────────────────

        "success_stories": (
            "Yes, absolutely! 🎉\n\n"
            "Many learners have successfully transitioned into Data & AI roles after completing our programmes.\n\n"
            "Our alumni now work at top firms including EY, Amazon, Deloitte, KPMG, PwC, Wipro, Accenture, and TCS.\n\n"
            "This is achieved through hands-on industrial projects, portfolio building, and professional mentoring.\n\n"
            "📅 Book a free consultation to discuss your career path:\n"
            "👉 https://pages.razorpay.com/discussion"
        ),

        # ── Out-of-scope fallback ──────────────────────────────────────────────

        "out_of_scope": (
            "That's a little outside what I can help with here. 😊\n\n"
            "I'm specifically here to assist with Analytics Avenue's *AI & Data programmes* "
            "and *enterprise solutions*.\n\n"
            "Is there anything I can help you with on those topics?\n"
            "👉 https://analyticsavenue.in"
        ),

        # ── Deterministic Fees Response (Issue 4) ──────────────────────────────

        "fees": (
            "Analytics Avenue course fees vary based on the specific programme, scholarship eligibility, and learning mode.\n\n"
            "• *Payment Options:* 0% EMI plans and corporate sponsorships are available.\n"
            "• *Consultation:* To get the exact fee structure and check EMI options, please book a call: https://pages.razorpay.com/discussion"
        ),
    }

    # ── Public API ────────────────────────────────────────────────────────────

    def get_course_info(self, topic: Optional[str] = None) -> str:
        """Return formatted programme info for a specific topic or all programmes."""
        if topic:
            key = topic.lower().replace(" ", "_").replace("-", "_")
            for course_key, course in self._COURSES.items():
                if key in course_key or course_key in key:
                    return self._format_course(course)
        # Return all programmes
        lines = ["*Analytics Avenue — Learning Programmes:*\n"]
        for course in self._COURSES.values():
            lines.append(
                f"• *{course['name']}* [{course['label']}] — {course['duration']}"
            )
        return "\n".join(lines)

    def get_faq_answer(self, question_key: str) -> Optional[str]:
        """Return a deterministic FAQ answer by intent key."""
        return self._FAQS.get(question_key)

    def get_company_info(self) -> str:
        return self._COMPANY_INFO

    def get_system_context(self) -> str:
        """Build the full knowledge context block injected into the AI system prompt."""
        course_list = "\n".join(
            f"  • {c['name']} [{c['label']}]: {c['duration']} | "
            f"Topics: {', '.join(c['topics'][:3])}..."
            for c in self._COURSES.values()
        )
        enterprise_list = "\n".join(
            f"  • {name}: {desc[:80]}..."
            for name, desc in list(self._ENTERPRISE_SOLUTIONS.items())[:8]
        )
        return f"""
ANALYTICS AVENUE — AUTHORITATIVE KNOWLEDGE BASE
================================================
Source   : https://analyticsavenue.in  (June 2026)
Company  : Analytics Avenue — AI & Data Solutions + EdTech organisation
Mission  : "To take data analytics from every home to every industry"
Website  : https://analyticsavenue.in
Consult  : https://pages.razorpay.com/discussion
Email    : support@analyticsavenue.in

IMPORTANT — COMPANY IDENTITY:
  Analytics Avenue is NOT only a training institute.
  It is an AI & Data company that ALSO delivers professional learning programmes.
  Present it as: "an AI & Data company specialising in learning programmes and enterprise solutions."

TWO BUSINESS SEGMENTS:
  1. Learning Programmes — for individuals, working professionals, freshers, corporates
  2. Enterprise AI Solutions — for businesses needing AI, automation, analytics, BI

KEY STATISTICS (from analyticsavenue.in):
  • 2,000+  personal & professional consultations by Data Scientists Panel
  • 100+    high-performance ML models in production
  • 15+     smart AI automation projects delivered
  • 1,000+  professionals empowered with Data & AI skills
  • 500+    nationwide industry-ready professionals
  • 50+     guest lectures and MOUs
  • 15+     global brands collaborated with
  • 11+     industry sectors covered
  • 3+      years of delivering impact

FACULTY & CREDIBILITY:
  • Data Scientists & AI Engineers with hands-on experience at international brands
  • Sectors: retail, manufacturing, healthcare, supply chain, finance, and more
  • Founder leads the #UpSkillIndia national movement

LEARNING PROGRAMMES:
{course_list}

ENTERPRISE SOLUTIONS:
{enterprise_list}

ALUMNI & CAREER SUPPORT:
  • Alumni at top firms like EY, Amazon, Deloitte, KPMG, PwC, Wipro, Accenture, TCS
  • Career guidance, portfolio building, and expert mentoring included
  • Placement assistance is provided upon request (resume guidance, mock interviews, preparation support)

BATCH SCHEDULE:
  • Weekly Saturday live sessions (nationwide online)
  • Monthly offline meetups in Chennai with Senior Data Scientists
  • New batch starts every upcoming week | Seats limited

WHO CAN JOIN LEARNING PROGRAMMES:
  • Freshers (any degree) | Working professionals | Non-IT / Non-coding backgrounds
  • Career switchers | Entrepreneurs | Corporate teams

PLACEMENT SUPPORT GUARDRAILS — ONLY DISCUSS WHEN EXPLICITLY ASKED:
  • Never promise guaranteed jobs or salaries.
  • Refer to "placement assistance" and "career support".

ADMISSIONS TEAM: Mon–Sat, 9 AM – 7 PM IST
"""

    # ── Public API ────────────────────────────────────────────────────────────

    def get_course_info(self, topic: Optional[str] = None) -> str:
        """Return formatted programme info for a specific topic or all programmes."""
        if topic:
            key = topic.lower().replace(" ", "_").replace("-", "_")
            for course_key, course in self._COURSES.items():
                if key in course_key or course_key in key:
                    return self._format_course(course)
        # Return all programmes
        lines = ["*Analytics Avenue — Learning Programmes:*\n"]
        for course in self._COURSES.values():
            lines.append(
                f"• *{course['name']}* [{course['label']}] — {course['duration']}"
                + (" ✅ Placement support" if course["placement"] else "")
            )
        return "\n".join(lines)

    def get_faq_answer(self, question_key: str) -> Optional[str]:
        """Return a deterministic FAQ answer by intent key."""
        return self._FAQS.get(question_key)

    def get_company_info(self) -> str:
        return self._COMPANY_INFO

    def get_system_context(self) -> str:
        """Build the full knowledge context block injected into the AI system prompt."""
        course_list = "\n".join(
            f"  • {c['name']} [{c['label']}]: {c['duration']} | "
            f"Topics: {', '.join(c['topics'][:3])}..."
            for c in self._COURSES.values()
        )
        enterprise_list = "\n".join(
            f"  • {name}: {desc[:80]}..."
            for name, desc in list(self._ENTERPRISE_SOLUTIONS.items())[:8]
        )
        return f"""
ANALYTICS AVENUE — AUTHORITATIVE KNOWLEDGE BASE
================================================
Source   : https://analyticsavenue.in  (June 2026)
Company  : Analytics Avenue — AI & Data Solutions + EdTech organisation
Mission  : "To take data analytics from every home to every industry"
Website  : https://analyticsavenue.in
Consult  : https://pages.razorpay.com/discussion
Email    : support@analyticsavenue.in

IMPORTANT — COMPANY IDENTITY:
  Analytics Avenue is NOT only a training institute.
  It is an AI & Data company that ALSO delivers professional learning programmes.
  Present it as: "an AI & Data company specialising in learning programmes and enterprise solutions."

TWO BUSINESS SEGMENTS:
  1. Learning Programmes — for individuals, working professionals, freshers, corporates
  2. Enterprise AI Solutions — for businesses needing AI, automation, analytics, BI

KEY STATISTICS (from analyticsavenue.in):
  • 2,000+  personal & professional consultations by Data Scientists Panel
  • 100+    high-performance ML models in production
  • 15+     smart AI automation projects delivered
  • 1,000+  professionals empowered with Data & AI skills
  • 500+    nationwide industry-ready professionals
  • 50+     guest lectures and MOUs
  • 15+     global brands collaborated with
  • 11+     industry sectors covered
  • 3+      years of delivering impact

FACULTY & CREDIBILITY:
  • Data Scientists & AI Engineers with hands-on experience at international brands
  • Sectors: retail, manufacturing, healthcare, supply chain, finance, and more
  • Founder leads the #UpSkillIndia national movement

LEARNING PROGRAMMES:
{course_list}

ENTERPRISE SOLUTIONS:
{enterprise_list}

ALUMNI & CAREER SUPPORT:
  • Alumni at top firms like EY, Amazon, Deloitte, KPMG, PwC, Wipro, Accenture, TCS
  • Career guidance, portfolio building, and expert mentoring included
  • Placement assistance is provided upon request (resume guidance, mock interviews, preparation support)

BATCH SCHEDULE:
  • Weekly Saturday live sessions (nationwide online)
  • Monthly offline meetups in Chennai with Senior Data Scientists
  • New batch starts every upcoming week | Seats limited

WHO CAN JOIN LEARNING PROGRAMMES:
  • Freshers (any degree) | Working professionals | Non-IT / Non-coding backgrounds
  • Career switchers | Entrepreneurs | Corporate teams

PLACEMENT SUPPORT GUARDRAILS — ONLY DISCUSS WHEN EXPLICITLY ASKED:
  • Never promise guaranteed jobs or salaries.
  • Refer to "placement assistance" and "career support".

ADMISSIONS TEAM: Mon–Sat, 9 AM – 7 PM IST
""".strip()

    @classmethod
    def get_consultant_name(cls, lead_db_id: int) -> str:
        """Return a deterministic consultant name based on lead DB id (round-robin)."""
        return cls.CONSULTANT_NAMES[lead_db_id % len(cls.CONSULTANT_NAMES)]

    # ── Private helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _format_course(course: dict) -> str:
        topics = "\n".join(f"  • {t}" for t in course["topics"])
        placement_line = "✅ Placement assistance included" if course["placement"] else "📜 Certification included"
        return (
            f"*{course['name']}* [{course['label']}]\n"
            f"⏱ Duration : {course['duration']}\n"
            f"💻 Mode     : {course['mode']}\n"
            f"👥 For      : {course['audience']}\n\n"
            f"Topics covered:\n{topics}\n\n"
            f"{placement_line}\n"
            f"🏅 Certification: {course['certification']}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Backward-compatible alias
# ─────────────────────────────────────────────────────────────────────────────

# Keep AvyKnowledgeProvider as an alias so existing imports continue to work
AvyKnowledgeProvider = StaticKnowledgeProvider


# ─────────────────────────────────────────────────────────────────────────────
# Factory  (swap here to enable RAG — no other changes needed)
# ─────────────────────────────────────────────────────────────────────────────

def get_knowledge_provider() -> KnowledgeProvider:
    """
    Return the active KnowledgeProvider singleton.
    Delegates directly to EnterpriseKnowledgeService singleton in KMS.
    """
    try:
        from app.knowledge.knowledge_service import get_knowledge_service
        provider = get_knowledge_service()
        if hasattr(provider, "initialize") and not getattr(provider, "initialized", False):
            provider.initialize()
        return provider
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Failed to load EnterpriseKnowledgeService: {e}. Falling back to Static.")
        return StaticKnowledgeProvider()


