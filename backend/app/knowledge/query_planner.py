import logging
import re
import uuid
from typing import List, Dict, Any, Optional, Set, Tuple
from pydantic import BaseModel, Field
from app.knowledge.entity_normalizer import EntityNormalizer
from app.knowledge.resolved_query import ResolvedQuery, AnswerType, QueryResolutionEngine

logger = logging.getLogger(__name__)


class AtomicQuery(BaseModel):
    atomic_query_id: str             # e.g. "Q1", "Q2"
    normalized_query: str
    intent: str                      # e.g. "TECHNICAL.machine_learning", "ENROLLMENT.fees"
    topic: str                       # e.g. "machine_learning", "fees"
    entity_constraints: List[str] = Field(default_factory=list)
    metadata_filters: Dict[str, Any] = Field(default_factory=dict)
    expected_answer_slots: List[str] = Field(default_factory=list) # e.g. ["definition", "curriculum"]
    retrieval_collections: List[str] = Field(default_factory=lambda: ["faq", "organization"])
    retrieval_depth: int = 3         # 2 to 6
    evidence_requirements: List[str] = Field(default_factory=list)


class QueryRequirement(BaseModel):
    """
    Explicit requirement representing an atomic information need that MUST be fulfilled.
    """
    requirement_id: str             # e.g. "R1", "R2"
    name: str                       # e.g. "curriculum", "learning_format", "finance_projects"
    required: bool = True           # mandatory requirement for generation
    query: str                      # specialized retrieval query for this requirement
    source_constraints: List[str] = Field(default_factory=list) # collections or source files
    evidence_ids: List[str] = Field(default_factory=list)       # IDs of retrieved evidence fulfilling this
    status: str = "PENDING"         # PENDING | SUPPORTED | PARTIAL | MISSING | CONTRADICTED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "requirement_id": self.requirement_id,
            "name": self.name,
            "required": self.required,
            "query": self.query,
            "source_constraints": self.source_constraints,
            "evidence_ids": self.evidence_ids,
            "status": self.status,
        }


class QueryPlan(BaseModel):
    request_id: str
    conversation_id: Optional[str] = None
    raw_query: str = ""
    original_query: str = ""
    normalized_query: str = ""
    semantic_query: str = ""
    query_type: str                  # "single_intent", "multi_intent", "compound", "follow_up", "out_of_domain", "greeting"
    intent: str = ""
    primary_intent: str = ""
    secondary_intents: List[str] = Field(default_factory=list)
    answer_type: str = "DETAIL"
    entity: Optional[str] = None
    active_program: Optional[str] = None
    requirements: List[QueryRequirement] = Field(default_factory=list)
    atomic_queries: List[AtomicQuery] = Field(default_factory=list)
    entities: List[str] = Field(default_factory=list)
    program_entities: List[str] = Field(default_factory=list)
    topics: List[str] = Field(default_factory=list)
    answer_slots: List[str] = Field(default_factory=list)
    unresolved_references: List[str] = Field(default_factory=list)
    conversation_context_required: bool = False
    retrieval_strategy: str = "parallel_hybrid"  # "exact_first", "parallel_hybrid", "temporal_filtered"
    freshness_requirement: str = "current_only"  # "current_only", "any"
    authority_requirement: int = 50              # Minimum authority score
    confidence: float = 1.0

    def __init__(self, **data: Any):
        if "raw_query" not in data and "original_query" in data:
            data["raw_query"] = data["original_query"]
        super().__init__(**data)
        if not self.requirements and self.raw_query:
            try:
                self.requirements = QueryPlanner.build_requirements(
                    raw_query=self.raw_query,
                    normalized_query=self.normalized_query or self.raw_query,
                    intent=self.intent or self.primary_intent,
                    answer_type=self.answer_type,
                    atomic_queries=self.atomic_queries,
                    detected_topics=self.topics,
                )
            except Exception as e:
                logger.warning(f"QUERY_PLAN_INIT_REQUIREMENTS_WARN | error={e}")


class QueryPlanner:
    """
    Multi-Intent Query Planner & Decomposition Engine.
    Decomposes complex, compound, and multi-intent queries into atomic retrieval units
    with distinct answer slots, while decoupling current intent from historical conversation state.
    """

    TECHNICAL_KEYWORDS = {
        "machine_learning": ["machine learning", "ml", "supervised", "unsupervised", "regression", "classification", "scikit-learn", "random forest", "clustering", "xgboost", "gradient boosting", "decision tree"],
        "generative_ai": ["generative ai", "genai", "gen ai", "llm", "large language model", "transformer", "gpt", "rag", "langchain", "prompt engineering", "fine-tuning"],
        "data_engineering": ["data engineering", "spark", "pyspark", "databricks", "etl", "pipeline", "big data", "hadoop", "delta lake"],
        "data_analytics": ["data analytics", "data analysis", "analytics course", "analytics track", "eda"],
        "sql": ["sql", "mysql", "queries", "subqueries", "joins", "group by", "database schema"],
        "python": ["python", "pandas", "numpy", "matplotlib", "seaborn", "oop in python"],
        "power_bi": ["power bi", "powerbi", "dax", "power query", "dashboards", "business intelligence", "bi tool", "pbi"]
    }

    BUSINESS_INTENT_KEYWORDS = {
        "catalog": ["course catalog", "programs offered", "what courses do you offer", "list of courses", "what programs do you offer", "all programs", "available tracks", "your programs", "programs"],
        "fees": ["fee structure", "fees structure", "fees", "fee", "cost", "pricing", "emi options", "installment", "payment options", "scholarship"],
        "placement": ["placement support", "placements", "placement assistance", "placement", "campus placement", "hiring partners", "salary package", "average package", "job assistance"],
        "projects": ["capstone projects", "capstone project", "real-world projects", "industry projects", "projects", "capstone", "portfolio project"],
        "curriculum": ["course curriculum", "syllabus", "topics covered", "course modules", "course outline", "curriculum breakdown", "curriculum"],
        "duration": ["program duration", "how many weeks", "how many months", "how long is the course", "batch timing", "class schedule", "batch schedule", "weekend batch", "weekday batch", "duration"],
        "consultation": ["schedule a call", "schedule consultation", "book a consultation", "speak to consultant", "talk with consultant", "counselor call", "callback", "book consultation", "consultation"],
        "recommendation": ["which course is best", "which program to choose", "recommend a program", "suitable for me", "best course for", "program recommendation"],
        "mentors": ["who are the mentors", "faculty details", "who teaches", "trainers profile", "meet our mentors", "mentor profile", "instructors", "mentors"],
        "career_support": ["resume building", "resume review", "mock interview", "interview prep", "linkedin profile guidance", "career support", "career services"],
        "career_transition": ["career transition", "career switch", "switch career", "change career", "transition approach", "transition to data analytics"],
        "mode": ["recorded sessions", "recorded session", "miss a class", "missed class", "live session", "learning mode", "online or offline", "watch later"],
        "ml_application": ["machine learning application", "machine learning use case", "applied machine learning", "industrial machine learning"],
        "career_fit": ["career gap", "carrer gap", "gap in career", "break in career", "restart career", "career restart"],
        "value_proposition": ["why should i join", "why join", "why choose", "what makes you different", "why analytics avenue", "benefits of joining", "what sets you apart"],
        "pre_enrollment_doubt": ["doubt about the program", "question about program", "pre-enrollment doubt", "ask doubt"],
    }

    @classmethod
    def build_requirements(
        cls,
        raw_query: str,
        normalized_query: str,
        intent: str,
        answer_type: str = "DETAIL",
        atomic_queries: Optional[List[AtomicQuery]] = None,
        detected_topics: Optional[List[str]] = None,
        resolved_query: Optional[Any] = None,
    ) -> List[QueryRequirement]:
        """
        Decomposes user query into explicit, trackable QueryRequirement objects (Phase 4).
        """
        q_lower = (normalized_query or raw_query).lower()
        topics = detected_topics or []
        requirements: List[QueryRequirement] = []

        # 1. Compound Curriculum + Learning Mode Check (Phase 2 Case 1)
        is_curriculum = any(k in q_lower for k in ["teach", "curriculum", "syllabus", "modules", "topics", "learn"])
        is_mode = any(k in q_lower for k in ["online or offline", "online", "offline", "classroom", "delivery mode", "mode"])
        if is_curriculum and is_mode:
            requirements.append(QueryRequirement(
                requirement_id="R1",
                name="curriculum",
                required=True,
                query="what all will you teach curriculum syllabus modules phases data analytics machine learning generative ai",
                source_constraints=["faq", "organization", "curriculum"],
            ))
            requirements.append(QueryRequirement(
                requirement_id="R2",
                name="learning_format",
                required=True,
                query="is this program online or offline delivery mode learning format live classes weekend offline meetups chennai",
                source_constraints=["faq", "organization"],
            ))
            if any(k in q_lower for k in ["recording", "recordings", "miss"]):
                requirements.append(QueryRequirement(
                    requirement_id="R3",
                    name="recordings",
                    required=False,
                    query="recorded sessions revision access available if missed",
                    source_constraints=["faq"],
                ))
            return requirements

        # 2. Finance / Domain Background + Projects + Placements (Phase 2 Case 10)
        has_domain = any(d in q_lower for d in ["finance", "banking", "financial", "mechanical", "civil", "electrical", "non-tech", "non-it"])
        has_projects = any(p in q_lower for p in ["project", "projects", "capstone", "portfolio"])
        has_placement = any(pl in q_lower for pl in ["placement", "placements", "job", "career support", "hiring", "interview"])
        if has_domain and (has_projects or has_placement):
            domain_name = "finance" if "finance" in q_lower or "banking" in q_lower else "domain"
            if has_projects:
                requirements.append(QueryRequirement(
                    requirement_id="R1",
                    name=f"{domain_name}_projects",
                    required=True,
                    query=f"{domain_name} projects portfolio credit risk fraud detection customer churn dashboard real-world capstone",
                    source_constraints=["faq", "organization", "projects"],
                ))
            if has_placement:
                rid = "R2" if has_projects else "R1"
                requirements.append(QueryRequirement(
                    requirement_id=rid,
                    name="placement_support",
                    required=True,
                    query="placement support career transition hiring partners mock interviews resume repositioning referral",
                    source_constraints=["faq", "organization"],
                ))
            return requirements

        # 3. Entity-Set Mentors Check (Phase 2 Cases 8 & 9)
        if any(k in q_lower for k in ["who are the mentors", "who are all the mentors", "what mentors do you have", "list all mentors", "all mentors", "meet our mentors", "mentors teaching"]):
            requirements.append(QueryRequirement(
                requirement_id="R1",
                name="mentor_roster",
                required=True,
                query="who are all the mentors faculty trainers senior data scientists mnc experience subramani deepak prasanna nishanth bala kishore rizwan",
                source_constraints=["faq", "organization"],
            ))
            return requirements

        # 4. Atomic Queries Mapping if present and multi-query
        if atomic_queries and len(atomic_queries) > 1:
            for idx, aq in enumerate(atomic_queries, 1):
                requirements.append(QueryRequirement(
                    requirement_id=f"R{idx}",
                    name=aq.topic or f"slot_{idx}",
                    required=True,
                    query=aq.normalized_query,
                    source_constraints=aq.retrieval_collections,
                ))
            return requirements

        # 5. Single Topic / Canonical Match Fallback
        canon_id = getattr(resolved_query, "canonical_faq_id", None) if resolved_query else None
        is_canon = getattr(resolved_query, "is_canonical_hit", False) if resolved_query else False
        top_name = (topics[0] if topics else (intent.split(".")[-1] if "." in intent else "inquiry"))
        ev_ids = [canon_id] if (is_canon and canon_id) else []
        status = "SUPPORTED" if ev_ids else "PENDING"
        requirements.append(QueryRequirement(
            requirement_id="R1",
            name=top_name,
            required=True,
            query=normalized_query or raw_query,
            source_constraints=["faq", "organization"],
            evidence_ids=ev_ids,
            status=status,
        ))
        return requirements

    @classmethod
    def plan(
        cls,
        user_message: str,
        conversation_context: Optional[Dict[str, Any]] = None,
        request_id: Optional[str] = None,
        resolved_query: Optional[Any] = None,
    ) -> QueryPlan:
        """Alias for plan_query."""
        return cls.plan_query(user_message, conversation_context=conversation_context, request_id=request_id, resolved_query=resolved_query)

    @classmethod
    def plan_query(
        cls,
        user_message: str,
        conversation_context: Optional[Dict[str, Any]] = None,
        request_id: Optional[str] = None,
        resolved_query: Optional[Any] = None,
    ) -> QueryPlan:
        """
        Constructs a typed QueryPlan from user input and dialogue context.
        """
        req_id = request_id or f"plan_{uuid.uuid4().hex[:8]}"
        q_clean = user_message.strip()
        q_lower = q_clean.lower()

        # Step 0: Authoritative Query Resolution (reuse if already resolved)
        if resolved_query is not None:
            resolved = resolved_query
        else:
            resolved = QueryResolutionEngine.resolve(
                q_clean,
                conversation_context=conversation_context
            )
        normalized_q = resolved.normalized_query
        extracted_entities = EntityNormalizer.extract_entities(normalized_q)

        # Step 0.5: Pre-scan for compound patterns (do not fast-path compound multi-intent queries to single FAQ)
        is_compound_pattern = False
        detected_topics: List[str] = []
        for topic_key, kws in cls.TECHNICAL_KEYWORDS.items():
            if any(re.search(rf"\b{re.escape(kw)}\b", normalized_q.lower()) for kw in kws):
                detected_topics.append(topic_key)

        all_business_patterns = []
        for b_key, kws in cls.BUSINESS_INTENT_KEYWORDS.items():
            for kw in kws:
                all_business_patterns.append((len(kw), kw, b_key))
        all_business_patterns.sort(key=lambda x: x[0], reverse=True)

        detected_business: List[str] = []
        matched_spans: List[Tuple[int, int]] = []
        q_norm_l = normalized_q.lower()

        for _, kw, b_key in all_business_patterns:
            pattern = rf"\b{re.escape(kw)}\b"
            for m in re.finditer(pattern, q_norm_l):
                span = (m.start(), m.end())
                if not any(s[0] <= span[0] and span[1] <= s[1] for s in matched_spans):
                    matched_spans.append(span)
                    if b_key not in detected_business:
                        detected_business.append(b_key)

        fee_only_match = bool(re.search(r"\b(what|how\s+much|tell\s+me)\b.*?\b(fee|cost|price|pricing|emi|installment)\b", q_lower)) and not any(k in q_lower for k in ("and", "also", "both", "list", "offerings"))
        if len(detected_topics) >= 2:
            is_compound_pattern = True
        elif "catalog" in detected_business and "fees" in detected_business and not fee_only_match:
            is_compound_pattern = True
        elif "recommendation" in detected_business and "fees" in detected_business:
            is_compound_pattern = True
        elif len(detected_business) > 1 and bool(re.search(r"\b(and\s+(?:also|what|how|where|when|why|is|are|will|can|could|do|does|tell\s+me)|and\s+then|and\s+also|as\s+well\s+as)\b|[?;]", normalized_q)):
            is_compound_pattern = True
        elif any(k in q_lower for k in ["teach", "curriculum", "syllabus"]) and any(m in q_lower for m in ["online", "offline", "mode"]):
            is_compound_pattern = True

        # Fast path for canonical FAQ or authoritative domain intents
        is_contextual_followup = bool(
            conversation_context and (
                conversation_context.get("current_program") or conversation_context.get("active_program")
            ) and re.search(r"\b(about|what about|how about|it|this|that)\b", q_lower)
        )

        # ── Defence-in-depth compound-query guard (Phase 4 / Phase 10) ─────────
        # Even if canonical_fact_engine.match_canonical_faq() returns a hit, we must
        # independently verify the query is not a compound domain+projects+placement
        # request.  Canonical source authority means "this source is authoritative"
        # NOT "this source automatically answers every semantically nearby question."
        _planner_domain_signals = frozenset({
            "finance", "banking", "financial", "bfsi", "mechanical", "civil",
            "electrical", "nontech", "nonit", "mba", "commerce",
        })
        _planner_project_signals = frozenset({"project", "projects", "capstone", "portfolio"})
        _planner_placement_signals = frozenset({"placement", "placements", "job", "hiring", "interview"})
        _q_lower_tokens = set(re.sub(r"[^\w\s]", "", normalized_q.lower()).split())
        _planner_has_domain = bool(_planner_domain_signals & _q_lower_tokens)
        _planner_has_projects = bool(_planner_project_signals & _q_lower_tokens)
        _planner_has_placement = bool(_planner_placement_signals & _q_lower_tokens)
        _is_compound_domain_query = _planner_has_domain and (_planner_has_projects or _planner_has_placement)

        if resolved.is_canonical_hit and not is_compound_pattern and not is_contextual_followup and not _is_compound_domain_query:
            context_prog = conversation_context.get("current_program") or conversation_context.get("active_program") if conversation_context else None
            canon_topics = [resolved.topic] if resolved.topic else []
            for dt in detected_topics:
                if dt not in canon_topics:
                    canon_topics.append(dt)
            if context_prog and context_prog not in canon_topics:
                canon_topics.append(context_prog)
            logger.info(
                f"[{req_id}] CANONICAL_FAST_PATH_ACCEPTED | canonical_id={resolved.canonical_faq_id} | "
                f"compound_guard=PASS | intent={resolved.intent} | query={q_clean[:60]!r}"
            )
            return QueryPlan(
                request_id=req_id,
                original_query=q_clean,
                normalized_query=resolved.normalized_query,
                query_type="canonical_faq",
                primary_intent=resolved.intent,
                atomic_queries=[
                    AtomicQuery(
                        atomic_query_id="Q1",
                        normalized_query=resolved.standalone_query,
                        intent=resolved.intent,
                        topic=resolved.topic,
                        entity_constraints=[resolved.entity],
                        metadata_filters={"is_current": True},
                        expected_answer_slots=resolved.required_slots or [f"{resolved.topic}_info"],
                        retrieval_collections=resolved.allowed_collections,
                        retrieval_depth=3
                    )
                ],
                entities=[resolved.entity],
                topics=canon_topics,
                answer_slots=resolved.required_slots or [f"{resolved.topic}_info"],
                conversation_context_required=bool(conversation_context and (conversation_context.get("current_program") or conversation_context.get("active_program") or conversation_context.get("has_history"))),
                confidence=resolved.confidence
            )
        elif resolved.is_canonical_hit and _is_compound_domain_query:
            logger.info(
                f"[{req_id}] CANONICAL_FAST_PATH_REJECTED | reason=compound_domain_query | "
                f"canonical_id={resolved.canonical_faq_id} | "
                f"has_domain={_planner_has_domain} | has_projects={_planner_has_projects} | "
                f"has_placement={_planner_has_placement} | query={q_clean[:60]!r}"
            )

        # Step 2: Detect Conversational, Greeting, Identity, & Acknowledgement Fast Paths
        greeting_patterns = [r"^(hi|hello|hey|good\s+(morning|afternoon|evening)|hola|namaste)\b"]
        if any(re.search(p, q_lower) for p in greeting_patterns) and len(q_lower.split()) <= 4:
            return QueryPlan(
                request_id=req_id,
                original_query=q_clean,
                normalized_query=normalized_q,
                query_type="greeting",
                primary_intent="GREETING",
                atomic_queries=[],
                confidence=1.0
            )

        identity_patterns = [
            r"\b(may\s+i\s+know\s+)?(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+am\s+i\s+talking\s+to|who\s+is\s+speaking|who\s+is\s+talking)\b",
            r"\b(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+am\s+i\s+talking\s+to|who\s+is\s+it)\b",
            r"\b(can\s+you\s+|please\s+)?(introduce\s+yourself|tell\s+me\s+about\s+yourself)\b",
            r"\b(what\s+is\s+this\s+company|what\s+company\s+is\s+this|what\s+is\s+your\s+company|what\s+do\s+you\s+guys\s+do|what\s+do\s+you\s+do)\b",
            r"^(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+is\s+it|what\s+is\s+this)\??$",
            r"\bwhat\s+is\s+analytics.?avenue\b",
            r"\btell\s+me\s+about\s+analytics.?avenue\b",
        ]
        if any(re.search(p, q_lower) for p in identity_patterns):
            return QueryPlan(
                request_id=req_id,
                original_query=q_clean,
                normalized_query=normalized_q,
                query_type="identity",
                primary_intent="SUPPORT.company",
                atomic_queries=[],
                confidence=1.0
            )

        ack_patterns = [
            r"^(thanks?|thank\s+you|thank\s+u|thx|tq)[\s!.]*$",
            r"^(ok|okay|got\s+it|noted|understood|sure|fine|cool|awesome)[\s!.]*(thanks?|thank\s+you)?[\s!.]*$",
            r"\b(thank\s+you|thanks\s+a\s+lot|thank\s+you\s+so\s+much)\b",
        ]
        if any(re.search(p, q_lower) for p in ack_patterns) and len(q_lower.split()) <= 4:
            return QueryPlan(
                request_id=req_id,
                original_query=q_clean,
                normalized_query=normalized_q,
                query_type="acknowledgement",
                primary_intent="SUPPORT.acknowledgement",
                atomic_queries=[],
                confidence=1.0
            )

        # Elliptical Follow-up Reference Check
        followup_ref_patterns = [
            r"^(what\s+does\s+this\s+mean|what\s+is\s+this\s+means?|what\s+do\s+you\s+mean|explain\s+that|can\s+you\s+explain\s+this|why\s+is\s+that|how\s+does\s+that\s+work)\??$",
            r"^(can\s+you\s+)?explain\s+what\s+you\s+just\s+said\??$",
            r"^what\s+is\s+this\??$",
        ]
        if any(re.search(p, q_lower) for p in followup_ref_patterns):
            has_prior_history = bool(conversation_context and (conversation_context.get("has_history") or conversation_context.get("current_program") or conversation_context.get("previous_assistant_response")))
            if has_prior_history or q_lower != "what is this":
                return QueryPlan(
                    request_id=req_id,
                    original_query=q_clean,
                    normalized_query=normalized_q,
                    query_type="follow_up",
                    primary_intent="FOLLOW_UP_REFERENCE",
                    unresolved_references=["previous_assistant_message"],
                    conversation_context_required=True,
                    atomic_queries=[],
                    confidence=1.0
                )
            else:
                # "what is this" without prior context -> identity
                return QueryPlan(
                    request_id=req_id,
                    original_query=q_clean,
                    normalized_query=normalized_q,
                    query_type="identity",
                    primary_intent="SUPPORT.company",
                    atomic_queries=[],
                    confidence=1.0
                )

        # Step 3: Extract technical topics & business intents with longest-first matching
        detected_topics: List[str] = []
        for topic_key, kws in cls.TECHNICAL_KEYWORDS.items():
            if any(re.search(rf"\b{re.escape(kw)}\b", normalized_q.lower()) for kw in kws):
                detected_topics.append(topic_key)

        all_business_patterns = []
        for b_key, kws in cls.BUSINESS_INTENT_KEYWORDS.items():
            for kw in kws:
                all_business_patterns.append((len(kw), kw, b_key))
        all_business_patterns.sort(key=lambda x: x[0], reverse=True)

        detected_business: List[str] = []
        matched_spans: List[Tuple[int, int]] = []
        q_norm_l = normalized_q.lower()

        for _, kw, b_key in all_business_patterns:
            pattern = rf"\b{re.escape(kw)}\b"
            for m in re.finditer(pattern, q_norm_l):
                span = (m.start(), m.end())
                if not any(s[0] <= span[0] and span[1] <= s[1] for s in matched_spans):
                    matched_spans.append(span)
                    if b_key not in detected_business:
                        detected_business.append(b_key)

        # Prioritize business intents
        priority_order = [
            "consultation", "ml_application", "career_fit", "career_support",
            "value_proposition", "mentors", "pre_enrollment_doubt", "projects",
            "curriculum", "fees", "duration", "placement", "recommendation", "catalog"
        ]
        detected_business.sort(key=lambda x: priority_order.index(x) if x in priority_order else 99)

        # Step 4: Context-aware follow-up resolution ("What about placement?", "How much is it?")
        # CRITICAL GUARD: Do NOT match pronouns on identity or conversational questions
        is_follow_up = False
        context_prog = None
        if conversation_context:
            context_prog = conversation_context.get("current_program") or conversation_context.get("active_program")

        is_identity_phrase = any(re.search(p, q_lower) for p in identity_patterns)
        pronoun_match = bool(re.search(r"\b(it|this|that|the course|the program|fees|placement)\b", q_lower)) and not is_identity_phrase
        if pronoun_match and len(q_lower.split()) <= 6 and not detected_topics and context_prog and detected_business:
            is_follow_up = True
            detected_topics.append(context_prog)
            normalized_q = f"{normalized_q} for {context_prog.replace('_', ' ')}"

        # Step 5: Compound Query Decomposition
        atomic_queries: List[AtomicQuery] = []
        all_slots: List[str] = []
        secondary_intents: List[str] = []

        # Case A: Contextual follow-up on a specific business aspect (e.g. "What about placement?")
        if is_follow_up and detected_business:
            b = detected_business[0]
            prog = context_prog or "data_analytics"
            query_type = "follow_up"
            primary_intent = f"CAREER.{b}" if b == "placement" else (f"ENROLLMENT.{b}" if b in ["fees", "duration"] else f"COURSE.{b}")
            all_slots.append(f"{prog}_{b}_info")
            atomic_queries.append(
                AtomicQuery(
                    atomic_query_id="Q1",
                    normalized_query=f"{prog.replace('_', ' ').title()} {b} and career support",
                    intent=primary_intent,
                    topic=prog,
                    entity_constraints=[prog, b],
                    metadata_filters={"is_current": True},
                    expected_answer_slots=[f"{prog}_{b}_info"],
                    retrieval_collections=["organization", "faq"],
                    retrieval_depth=3
                )
            )

        # Case B: Recommendation + Fees (e.g. "What course is best for mechanical engineer and what is fee?")
        elif "recommendation" in detected_business:
            query_type = "compound" if "fees" in detected_business else "single_intent"
            primary_intent = "CAREER.recommendation"
            if "fees" in detected_business:
                secondary_intents.append("ENROLLMENT.fees")
            atomic_queries.append(
                AtomicQuery(
                    atomic_query_id="Q1",
                    normalized_query=f"Best program recommendation for background: {normalized_q}",
                    intent="CAREER.recommendation",
                    topic="recommendation",
                    entity_constraints=extracted_entities.get("programs", []),
                    expected_answer_slots=["career_fit", "recommended_program"],
                    retrieval_collections=["organization", "faq"],
                    retrieval_depth=3
                )
            )
            if "fees" in detected_business:
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id="Q2",
                        normalized_query="Program fee structure and EMI options",
                        intent="ENROLLMENT.fees",
                        topic="fees",
                        entity_constraints=["fees"],
                        expected_answer_slots=["fee_amount", "payment_options"],
                        retrieval_collections=["organization", "faq"],
                        retrieval_depth=2
                    )
                )
                all_slots.extend(["career_fit", "fee_amount"])
            else:
                all_slots.append("career_fit")

        # Case C: Multi-technical topic query (e.g. "Explain Machine Learning and Generative AI")
        elif len(detected_topics) >= 2:
            query_type = "compound"
            primary_intent = f"TECHNICAL.{detected_topics[0]}"
            for idx, t in enumerate(detected_topics):
                intent_name = f"TECHNICAL.{t}"
                if idx > 0:
                    secondary_intents.append(intent_name)
                slot_name = f"{t}_concept"
                all_slots.append(slot_name)
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id=f"Q{idx + 1}",
                        normalized_query=f"What is {t.replace('_', ' ')} and core concepts in curriculum?",
                        intent=intent_name,
                        topic=t,
                        entity_constraints=[t],
                        metadata_filters={"topic": t, "is_current": True},
                        expected_answer_slots=[f"{t}_overview", f"{t}_syllabus"],
                        retrieval_collections=["organization", "faq"],
                        retrieval_depth=3,
                        evidence_requirements=["authoritative_curriculum"]
                    )
                )

        # Case D: Programs Catalog + Fees (e.g. "Explain your programs and the fees structure")
        elif "catalog" in detected_business and "fees" in detected_business:
            is_fee_only = bool(re.search(r"\b(what|how\s+much|tell\s+me)\b.*?\b(fee|cost|price|pricing|emi|installment)\b", q_lower)) and not any(k in q_lower for k in ("and", "also", "both", "list", "offerings"))
            if is_fee_only:
                query_type = "single_intent"
                primary_intent = "ENROLLMENT.fees"
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id="Q1",
                        normalized_query=normalized_q,
                        intent="ENROLLMENT.fees",
                        topic="fees",
                        expected_answer_slots=["fee_structure", "emi_options"],
                        retrieval_collections=["organization", "faq"],
                        retrieval_depth=3
                    )
                )
                all_slots.extend(["fee_structure", "emi_options"])
            else:
                query_type = "compound"
                primary_intent = "COURSE.catalog"
                secondary_intents.append("ENROLLMENT.fees")
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id="Q1",
                        normalized_query="Available course programs and curriculum tracks",
                        intent="COURSE.catalog",
                        topic="catalog",
                        expected_answer_slots=["programs_overview"],
                        retrieval_collections=["organization", "faq"],
                        retrieval_depth=4
                    )
                )
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id="Q2",
                        normalized_query="Program fee structure and EMI installment options",
                        intent="ENROLLMENT.fees",
                        topic="fees",
                        expected_answer_slots=["fee_structure"],
                        retrieval_collections=["organization", "faq"],
                        retrieval_depth=3
                    )
                )
                all_slots.extend(["programs_overview", "fee_structure"])

        # Case E: Multi-Intent / Mixed Technical & Business Intents (Fix 6: Only for genuine compound requests)
        elif detected_business and len(detected_business) > 1 and bool(re.search(r"\b(and\s+(?:also|what|how|where|when|why|is|are|will|can|could|do|does|tell\s+me)|and\s+then|and\s+also|as\s+well\s+as)\b|[?;]", normalized_q)) and "recommendation" not in detected_business and "fees" not in detected_business:
            t = detected_topics[0] if detected_topics else "data_analytics"
            query_type = "compound"
            primary_intent = resolved.intent
            for idx, b in enumerate(detected_business):
                if b == "mode":
                    sub_intent = "COURSE.mode"
                elif b == "curriculum":
                    sub_intent = "COURSE.curriculum"
                elif b == "placement":
                    sub_intent = "CAREER.placement"
                elif b == "fees":
                    sub_intent = "ENROLLMENT.fees"
                elif b == "duration":
                    sub_intent = "COURSE.duration"
                elif b == "mentors":
                    sub_intent = "COURSE.mentors"
                elif b == "projects":
                    sub_intent = "PROJECT.list"
                elif b == "career_support":
                    sub_intent = "CAREER.transition"
                elif b == "career_fit":
                    sub_intent = "COURSE.career_fit"
                elif b == "career_transition":
                    sub_intent = "CAREER.transition"
                elif b == "value_proposition":
                    sub_intent = "COURSE.value_proposition"
                elif b == "catalog":
                    sub_intent = "COURSE.catalog"
                elif b == "consultation":
                    sub_intent = "SUPPORT.consultation"
                elif b == "recommendation":
                    sub_intent = "CAREER.recommendation"
                elif b == "ml_application":
                    sub_intent = "TECHNICAL.ml_application"
                elif b == "pre_enrollment_doubt":
                    sub_intent = "COURSE.pre_enrollment_doubt"
                else:
                    sub_intent = f"COURSE.{b}"

                if idx > 0:
                    secondary_intents.append(sub_intent)
                expected_slots = [f"{t}_{b}_info"]
                all_slots.extend(expected_slots)
                coll = resolved.allowed_collections
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id=f"Q{idx + 1}",
                        normalized_query=f"{t.replace('_', ' ')} {b} details",
                        intent=sub_intent,
                        topic=b,
                        entity_constraints=[t, b],
                        metadata_filters={"is_current": True},
                        expected_answer_slots=expected_slots,
                        retrieval_collections=coll,
                        retrieval_depth=3
                    )
                )

        # Case F: Single Intent Query (Consumes Authoritative ResolvedQuery)
        else:
            query_type = "single_intent"
            primary_intent = resolved.intent
            expected_slots = resolved.required_slots if resolved.required_slots else [f"{resolved.topic}_info"]
            all_slots.extend(expected_slots)

            # Lane A: Intent-Aware Atomic Retrieval
            atomic_queries.append(
                AtomicQuery(
                    atomic_query_id="Q1",
                    normalized_query=resolved.standalone_query,
                    intent=resolved.intent,
                    topic=resolved.topic,
                    entity_constraints=resolved.extracted_entities or [resolved.entity],
                    metadata_filters={"is_current": True},
                    expected_answer_slots=expected_slots,
                    retrieval_collections=resolved.allowed_collections,
                    retrieval_depth=4
                )
            )

            # Lane B: Intent-Independent Broad Semantic Retrieval for Low/Moderate Confidence & Novel Queries
            if resolved.confidence < 0.85 or primary_intent in ("COURSE.general_inquiry", "GENERAL.conversational", "GENERAL.broad") or not resolved.required_slots:
                logger.info(f"[{req_id}] DUAL_LANE_RETRIEVAL_PLAN | adding Lane B broad intent-agnostic atomic query | confidence={resolved.confidence:.2f}")
                atomic_queries.append(
                    AtomicQuery(
                        atomic_query_id="Q_BROAD",
                        normalized_query=resolved.normalized_query or resolved.original_query,
                        intent="GENERAL.broad_retrieval",
                        topic="broad",
                        entity_constraints=[],
                        metadata_filters={},
                        expected_answer_slots=expected_slots,
                        retrieval_collections=["organization", "faq"],
                        retrieval_depth=4
                    )
                )

        # Invariant: QueryPlanner consistency check
        if primary_intent != resolved.intent and not (primary_intent == "CAREER.recommendation" and resolved.intent == "CAREER.course_recommendation"):
            logger.warning(
                f"[{req_id}] INTENT_CONSISTENCY_CHECK | resolved={resolved.intent} | "
                f"planner={primary_intent} | result=REPAIRED_TO_RESOLVED"
            )
            primary_intent = resolved.intent
        else:
            logger.info(
                f"[{req_id}] INTENT_CONSISTENCY_CHECK | resolved={resolved.intent} | "
                f"planner={primary_intent} | result=PASS"
            )

        reqs = cls.build_requirements(
            raw_query=q_clean,
            normalized_query=normalized_q,
            intent=primary_intent,
            answer_type=resolved.answer_type.value if hasattr(resolved.answer_type, "value") else str(resolved.answer_type),
            atomic_queries=atomic_queries,
            detected_topics=detected_topics or [resolved.topic],
            resolved_query=resolved,
        )

        plan = QueryPlan(
            request_id=req_id,
            raw_query=q_clean,
            original_query=q_clean,
            normalized_query=normalized_q,
            semantic_query=resolved.standalone_query,
            query_type=query_type,
            intent=primary_intent,
            primary_intent=primary_intent,
            secondary_intents=secondary_intents,
            answer_type=resolved.answer_type.value if hasattr(resolved.answer_type, "value") else str(resolved.answer_type),
            entity=resolved.entity,
            active_program=extracted_entities.get("programs", [None])[0] if extracted_entities.get("programs") else None,
            requirements=reqs,
            atomic_queries=atomic_queries,
            entities=extracted_entities.get("all", []),
            program_entities=extracted_entities.get("programs", []),
            topics=detected_topics or [resolved.topic],
            answer_slots=all_slots,
            conversation_context_required=is_follow_up,
            confidence=resolved.confidence
        )

        logger.info(
            f"QUERY_PLANNER_OUTPUT | req_id={req_id} | type={plan.query_type} | "
            f"primary={plan.primary_intent} | secondary={plan.secondary_intents} | "
            f"requirements_count={len(plan.requirements)} | atomic_count={len(plan.atomic_queries)} | slots={plan.answer_slots}"
        )

        return plan

