"""
Response Blueprint Engine for Analytics Avenue WhatsApp Sales AI.

Constructs strongly-typed response blueprints with exact word count boundaries,
mandatory and forbidden section contracts, and evidence subset filtering.
"""

import re
import logging
from typing import Dict, Any, List, Optional
from app.services.response_blueprint import ResponseBlueprint, SalesObjectives

logger = logging.getLogger(__name__)


class ResponseBlueprintEngine:
    """
    Constructs deterministic response blueprints governing response length,
    required sections, forbidden content, and next state transitions.
    """

    @classmethod
    def create_blueprint(
        cls,
        intent: str,
        user_question: str = "",
        dialogue_state: Optional[Dict[str, Any]] = None,
        entity: str = "",
        retrieved_evidence: Optional[List[Dict[str, Any]]] = None,
    ) -> ResponseBlueprint:
        """
        Builds a strongly-typed ResponseBlueprint based on intent, dialogue state,
        and user request phrasing.
        """
        state = dialogue_state or {}
        q_lower = user_question.lower().strip()
        pending_action = state.get("pending_action", "")
        current_phase = state.get("curriculum_phase", 0)

        # ── 1. GREETING / ACKNOWLEDGEMENT ─────────────────────────────────────
        if intent == "SUPPORT.greeting" or (len(q_lower.split()) <= 2 and q_lower in ("hi", "hello", "hey", "good morning", "good afternoon")):
            return ResponseBlueprint(
                intent="SUPPORT.greeting",
                entity="greeting",
                request_mode="direct",
                response_mode="direct",
                required_sections=["warm_greeting", "identity_hook", "open_question"],
                forbidden_content_keys=["curriculum_dump", "fee_table", "mentor_list", "prohibited_guarantee"],
                target_min_words=20,
                target_max_words=45,
                absolute_max_words=55,
                requires_bridge_question=False,
                sales_objectives=SalesObjectives(
                    answer_objective="Greet the lead warmly and introduce Analytics Avenue.",
                    conversation_objective="Invite the lead to share their learning or career goal.",
                    sales_objective="Establish an approachable, senior consultative tone.",
                )
            )

        # ── AFFIRMATION DETECTION & PENDING ACTION ROUTING ────────────────────
        cleaned_words = set(re.findall(r"\b\w+\b", q_lower))
        affirmative_words = {"yes", "y", "sure", "yeah", "yep", "ok", "okay", "please", "proceed", "continue"}
        is_affirmation = bool(cleaned_words and cleaned_words.issubset(affirmative_words | {"go", "ahead", "tell", "me", "yes"})) or q_lower in ("yes please", "sure thing", "go ahead", "yes, please", "sure, go ahead")

        # ── 2. BROAD PROGRAM OVERVIEW (CONCISE 3-PHASE JOURNEY) ───────────────
        is_program_overview = (
            intent == "COURSE.program_overview"
            or (
                "program" in q_lower
                and "curriculum" not in q_lower
                and "syllabus" not in q_lower
                and "module" not in q_lower
                and "phase" not in q_lower
                and "fee" not in q_lower
                and "cost" not in q_lower
                and not is_affirmation
            )
        )
        if is_program_overview:
            return ResponseBlueprint(
                intent="COURSE.program_overview",
                entity="program",
                phase_to_show=None,
                request_mode="overview",
                response_mode="progressive",
                required_sections=["program_hook", "three_phases_summary", "bridge_question"],
                forbidden_content_keys=[
                    "curriculum_dump", "fee_breakdown", "full_mentor_roster",
                    "all_projects_dump", "prohibited_guarantee"
                ],
                target_min_words=50,
                target_max_words=80,
                absolute_max_words=100,
                requires_bridge_question=True,
                suggested_bridge="Would you like me to walk you through the Phase 1 curriculum in detail?",
                next_action="phase_1_curriculum",
                sales_objectives=SalesObjectives(
                    answer_objective="Provide a concise, high-level overview of the 3-phase Nationwide GenAI Program.",
                    conversation_objective="Invite candidate to explore Phase 1 curriculum.",
                    sales_objective="Deliver an inspiring, structured overview without catalog dumping.",
                )
            )

        # ── 3. CURRICULUM PROGRESSION: PHASE 1 (DATA ANALYTICS) ───────────────
        is_explicit_p2 = "phase 2" in q_lower or ("machine learning" in q_lower and "analytics" not in q_lower and "gen ai" not in q_lower) or (is_affirmation and pending_action == "phase_2_ml")
        is_explicit_p3 = "phase 3" in q_lower or ("gen ai" in q_lower and "analytics" not in q_lower and "machine learning" not in q_lower) or (is_affirmation and pending_action == "phase_3_genai")
        is_synthesis = "90 day" in q_lower or "synthesis" in q_lower or (is_affirmation and pending_action == "program_synthesis")
        is_broad_curriculum = (
            intent.startswith("COURSE.curriculum")
            or "curriculum" in q_lower
            or "syllabus" in q_lower
            or "what do you teach" in q_lower
            or "modules" in q_lower
            or (is_affirmation and pending_action in ("phase_1_curriculum", "curriculum"))
        )

        if (is_broad_curriculum or (is_affirmation and pending_action in ("phase_1_curriculum", "curriculum"))) and not (is_explicit_p2 or is_explicit_p3 or is_synthesis):
            return ResponseBlueprint(
                intent="COURSE.curriculum_phase1",
                entity="curriculum",
                phase_to_show=1,
                request_mode="overview",
                response_mode="progressive",
                required_sections=["phase_title", "core_modules", "tools_stack", "practical_focus", "bridge_question"],
                forbidden_content_keys=[
                    "phase_2_deep_dive", "phase_3_deep_dive", "fee_breakdown",
                    "full_mentor_roster", "prohibited_guarantee"
                ],
                target_min_words=60,
                target_max_words=90,
                absolute_max_words=110,
                requires_bridge_question=True,
                suggested_bridge="Would you like me to walk you through Phase 2 — Machine Learning?",
                next_action="phase_2_ml",
                sales_objectives=SalesObjectives(
                    answer_objective="Explain Phase 1 (Data Analytics foundation) clearly with tools and projects.",
                    conversation_objective="Secure confirmation to introduce Phase 2.",
                    sales_objective="Demonstrate rigorous foundational depth without overwhelming the lead.",
                )
            )

        # ── 4. CURRICULUM PROGRESSION: PHASE 2 (MACHINE LEARNING) ───────────────
        if is_explicit_p2 and not (is_explicit_p3 or is_synthesis):
            return ResponseBlueprint(
                intent="COURSE.curriculum_phase2",
                entity="curriculum",
                phase_to_show=2,
                request_mode="deep_dive",
                response_mode="progressive",
                required_sections=["phase_title", "core_modules", "tools_stack", "practical_focus", "bridge_question"],
                forbidden_content_keys=[
                    "phase_1_recap", "phase_3_deep_dive", "fee_breakdown",
                    "full_mentor_roster", "prohibited_guarantee"
                ],
                target_min_words=60,
                target_max_words=90,
                absolute_max_words=110,
                requires_bridge_question=True,
                suggested_bridge="Would you like me to walk you through Phase 3 — Generative AI?",
                next_action="phase_3_genai",
                sales_objectives=SalesObjectives(
                    answer_objective="Detail Phase 2 (Machine Learning & Predictive Modeling) and industrial use cases.",
                    conversation_objective="Secure confirmation to introduce Phase 3.",
                    sales_objective="Highlight high-value predictive modeling skills and real-world deployment.",
                )
            )

        # ── 5. CURRICULUM PROGRESSION: PHASE 3 (GENERATIVE AI) ─────────────────
        if is_explicit_p3 and not is_synthesis:
            return ResponseBlueprint(
                intent="COURSE.curriculum_phase3",
                entity="curriculum",
                phase_to_show=3,
                request_mode="deep_dive",
                response_mode="progressive",
                required_sections=["phase_title", "core_modules", "tools_stack", "practical_focus", "bridge_question"],
                forbidden_content_keys=[
                    "phase_1_recap", "phase_2_recap", "fee_breakdown",
                    "full_mentor_roster", "prohibited_guarantee"
                ],
                target_min_words=60,
                target_max_words=90,
                absolute_max_words=110,
                requires_bridge_question=True,
                suggested_bridge="Would you like me to explain how the 90-day program brings these three phases together through projects?",
                next_action="program_synthesis",
                sales_objectives=SalesObjectives(
                    answer_objective="Explain Phase 3 (Generative AI, LLMs, RAG, Multi-Agent Systems).",
                    conversation_objective="Transition to 90-day practical project synthesis.",
                    sales_objective="Showcase cutting-edge 2026 AI skills and production deployment readiness.",
                )
            )

        # ── 6. CURRICULUM SYNTHESIS (90-DAY JOURNEY) ──────────────────────────
        if is_synthesis:
            return ResponseBlueprint(
                intent="COURSE.program_synthesis",
                entity="curriculum_synthesis",
                phase_to_show=None,
                request_mode="overview",
                response_mode="consultative",
                required_sections=["synthesis_overview", "portfolio_capstones", "mentorship_support", "consultation_bridge"],
                forbidden_content_keys=["individual_tool_breakdowns", "prohibited_guarantee"],
                target_min_words=60,
                target_max_words=110,
                absolute_max_words=135,
                requires_bridge_question=True,
                suggested_bridge="Would you like to book a 1:1 consultation with a Senior Data Scientist to discuss your profile?",
                next_action="consultation",
                sales_objectives=SalesObjectives(
                    answer_objective="Synthesize the complete 90-day transformation from Analytics to Generative AI.",
                    conversation_objective="Guide lead toward booking a 1:1 profile evaluation.",
                    sales_objective="Create confidence in holistic end-to-end career transition.",
                )
            )

        # ── 7. MENTORS / FACULTY ──────────────────────────────────────────────
        if intent.startswith("COURSE.mentors") or "mentor" in q_lower or "faculty" in q_lower or "instructor" in q_lower:
            return ResponseBlueprint(
                intent="COURSE.mentors",
                entity="mentors",
                request_mode="direct",
                response_mode="direct",
                required_sections=["lead_mentor_profiles", "industry_experience", "mentorship_format"],
                forbidden_content_keys=["full_curriculum_dump", "fee_breakdown", "prohibited_guarantee"],
                target_min_words=40,
                target_max_words=100,
                absolute_max_words=125,
                requires_bridge_question=True,
                suggested_bridge="Would you like to know about the practical projects you will work on under their guidance?",
                next_action="projects",
                sales_objectives=SalesObjectives(
                    answer_objective="Present senior MNC practitioner mentors (Subramani, Prasanna, Nishanth, etc.).",
                    conversation_objective="Bridge to practical project mentorship.",
                    sales_objective="Build high credibility through verified industry credentials.",
                )
            )

        # ── 7. PROJECTS / PORTFOLIO ───────────────────────────────────────────
        if intent.startswith("PROJECT.") or "project" in q_lower or "capstone" in q_lower or "portfolio" in q_lower:
            return ResponseBlueprint(
                intent=intent if intent.startswith("PROJECT.") else "PROJECT.list",
                entity="projects",
                request_mode="direct",
                response_mode="direct",
                required_sections=["project_highlights", "business_domains", "practical_skills"],
                forbidden_content_keys=["full_curriculum_dump", "full_mentor_roster", "prohibited_guarantee"],
                target_min_words=50,
                target_max_words=120,
                absolute_max_words=150,
                requires_bridge_question=True,
                suggested_bridge="Would you like to see how these projects fit into the curriculum phases?",
                next_action="curriculum_overview",
                sales_objectives=SalesObjectives(
                    answer_objective="Detail real-world business projects (BFSI churn, healthcare telemetry, AI agents).",
                    conversation_objective="Connect projects to structured learning phases.",
                    sales_objective="Emphasize production-ready portfolio deliverables.",
                )
            )

        # ── 8. FEES / EMI / PAYMENT ───────────────────────────────────────────
        if intent.startswith("ENROLLMENT.fees") or any(k in q_lower for k in ("fee", "cost", "price", "emi", "payment", "tuition")):
            return ResponseBlueprint(
                intent="ENROLLMENT.fees",
                entity="fees",
                request_mode="direct",
                response_mode="consultative",
                required_sections=["fee_policy", "emi_options", "value_statement", "consultation_bridge"],
                forbidden_content_keys=["full_curriculum_dump", "invented_discount", "prohibited_guarantee"],
                target_min_words=45,
                target_max_words=75,
                absolute_max_words=95,
                requires_bridge_question=True,
                suggested_bridge="Would you like to speak with our admissions team to explore scholarship and EMI options?",
                next_action="consultation",
                sales_objectives=SalesObjectives(
                    answer_objective="Explain flexible program pricing and 0% interest EMI options clearly.",
                    conversation_objective="Invite lead to connect for customized plan.",
                    sales_objective="Frame tuition as a high-ROI career investment without aggressive urgency.",
                )
            )

        # ── 9. LOCATION & HEADQUARTERS ────────────────────────────────────────
        if intent.startswith("SUPPORT.location") or any(k in q_lower for k in ("location", "where are you", "office", "address", "city", "chennai")):
            return ResponseBlueprint(
                intent="SUPPORT.location",
                entity="location",
                request_mode="direct",
                response_mode="direct",
                required_sections=["headquarters_address", "delivery_mode", "meetup_details"],
                forbidden_content_keys=["curriculum_dump", "fee_breakdown", "prohibited_guarantee"],
                target_min_words=40,
                target_max_words=70,
                absolute_max_words=90,
                requires_bridge_question=False,
                sales_objectives=SalesObjectives(
                    answer_objective="Provide exact Chennai HQ details and nationwide live online delivery format.",
                    conversation_objective="Confirm lead's preferred mode of learning.",
                    sales_objective="Demonstrate established physical presence and hybrid meetup model.",
                )
            )

        # ── 10. COMPANY OVERVIEW / IDENTITY ───────────────────────────────────
        if intent.startswith("SUPPORT.company") or "who are you" in q_lower or "about analytics avenue" in q_lower:
            return ResponseBlueprint(
                intent="SUPPORT.company",
                entity="company",
                request_mode="direct",
                response_mode="direct",
                required_sections=["company_identity", "core_focus", "value_proposition"],
                forbidden_content_keys=["prohibited_guarantee"],
                target_min_words=40,
                target_max_words=75,
                absolute_max_words=95,
                requires_bridge_question=True,
                suggested_bridge="Which program track are you most interested in exploring?",
                next_action="curriculum_overview",
                sales_objectives=SalesObjectives(
                    answer_objective="Affirm Analytics Avenue as a premier AI & Data Solutions organisation.",
                    conversation_objective="Discover lead's specific technical area of interest.",
                    sales_objective="Position organization as high-expertise industry leaders.",
                )
            )

        # ── 11. CAREER TRANSITION / BACKGROUND FIT ────────────────────────────
        if intent.startswith("CAREER.") or any(k in q_lower for k in ("transition", "non-it", "experience", "background", "career gap")):
            return ResponseBlueprint(
                intent="CAREER.course_recommendation",
                entity="career",
                request_mode="consultative",
                response_mode="consultative",
                required_sections=["profile_validation", "recommended_pathway", "bridge_support"],
                forbidden_content_keys=["prohibited_guarantee", "invented_salary_metrics"],
                target_min_words=50,
                target_max_words=85,
                absolute_max_words=105,
                requires_bridge_question=True,
                suggested_bridge="Would you like to walk through the curriculum of the recommended track?",
                next_action="curriculum_overview",
                sales_objectives=SalesObjectives(
                    answer_objective="Validate lead's domain background and explain how past experience converts to data skills.",
                    conversation_objective="Recommend appropriate starting phase.",
                    sales_objective="Build confidence through consultative encouragement.",
                )
            )

        # ── 12. MODE / RECORDED SESSIONS / YES_NO FACT ────────────────────────
        if intent in ("COURSE.mode", "COURSE.recorded_sessions") or any(k in q_lower for k in ("recording", "recorded", "miss a class", "missed class", "watch later")):
            return ResponseBlueprint(
                intent="COURSE.mode",
                entity="mode",
                request_mode="direct",
                response_mode="direct",
                required_sections=["direct_answer", "recording_access_details"],
                forbidden_content_keys=["curriculum_dump", "fee_breakdown", "prohibited_guarantee", "sales_pitch_filler"],
                target_min_words=25,
                target_max_words=55,
                absolute_max_words=70,
                requires_bridge_question=False,
                sales_objectives=SalesObjectives(
                    answer_objective="Confirm live interactive weekend classes with full recorded session access.",
                    conversation_objective="Keep answer crisp and reassuring.",
                    sales_objective="Reassure candidate on flexibility without aggressive pitching.",
                )
            )

        # ── 13. DURATION / SCHEDULE / WORKLOAD ───────────────────────────────
        if intent in ("COURSE.duration", "COURSE.schedule") or any(k in q_lower for k in ("duration", "how long", "schedule", "workload", "time commitment", "hours per week", "dedicate each week")):
            return ResponseBlueprint(
                intent="COURSE.duration",
                entity="duration",
                request_mode="direct",
                response_mode="direct",
                required_sections=["direct_answer", "schedule_breakdown"],
                forbidden_content_keys=["fee_breakdown", "full_mentor_roster", "prohibited_guarantee", "sales_pitch_filler"],
                target_min_words=30,
                target_max_words=65,
                absolute_max_words=80,
                requires_bridge_question=False,
                sales_objectives=SalesObjectives(
                    answer_objective="Provide clear program duration and weekend live schedule details directly from source knowledge.",
                    conversation_objective="Answer time questions concisely.",
                    sales_objective="Provide transparent commitment expectations.",
                )
            )

        # ── DEFAULT / COMPLEX MULTI-INTENT ────────────────────────────────────
        is_multi = len(q_lower.split("and")) > 2 or ("," in q_lower and len(q_lower.split()) > 12)
        return ResponseBlueprint(
            intent=intent or "GENERAL.conversational",
            entity=entity or "general",
            request_mode="direct" if not is_multi else "multi_intent",
            response_mode="direct",
            required_sections=["direct_answer", "clarifying_points"],
            forbidden_content_keys=["prohibited_guarantee", "evaluator_artifacts"],
            target_min_words=100 if is_multi else 40,
            target_max_words=140 if is_multi else 80,
            absolute_max_words=160 if is_multi else 95,
            requires_bridge_question=False,
            sales_objectives=SalesObjectives(
                answer_objective="Answer the user question accurately and helpfully using verified facts.",
                conversation_objective="Keep conversation flowing naturally.",
                sales_objective="Maintain a calm, senior consultant tone.",
            )
        )

    @classmethod
    def filter_evidence_for_blueprint(
        cls,
        blueprint: ResponseBlueprint,
        retrieved_evidence: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Evidence Selection Guard:
        Inspects 'What user asked' (via blueprint) vs 'What RAG found'.
        Returns ONLY the evidence items necessary to satisfy the blueprint's required sections.
        """
        if not retrieved_evidence:
            return []

        filtered: List[Dict[str, Any]] = []
        phase_target = blueprint.phase_to_show

        for item in retrieved_evidence:
            content = str(item.get("content", item.get("text", ""))).lower()
            item_type = str(item.get("type", "")).lower()

            # If blueprint is strictly for a specific phase, filter out other phases
            if phase_target is not None:
                if phase_target == 1:
                    # Keep Phase 1 / Data Analytics, drop Phase 2 / Phase 3 specific text
                    if "phase 2" in content or "phase 3" in content:
                        # If chunk contains multiple phases, keep only if it has phase 1
                        if "phase 1" not in content and "data analytics" not in content:
                            continue
                elif phase_target == 2:
                    if "phase 1" in content and "phase 2" not in content:
                        continue
                    if "phase 3" in content and "phase 2" not in content:
                        continue
                elif phase_target == 3:
                    if ("phase 1" in content or "phase 2" in content) and "phase 3" not in content:
                        continue

            # Check forbidden content keys
            has_forbidden = False
            for f_key in blueprint.forbidden_content_keys:
                if f_key == "fee_breakdown" and ("inr" in content or "emi" in content or "tuition" in content):
                    has_forbidden = True
                    break
                if f_key == "full_mentor_roster" and content.count("years") > 3:
                    has_forbidden = True
                    break

            if not has_forbidden:
                filtered.append(item)

        logger.info(
            f"EVIDENCE_SELECTION_GUARD | original_count={len(retrieved_evidence)} -> "
            f"filtered_count={len(filtered)} | intent={blueprint.intent} | phase={blueprint.phase_to_show}"
        )
        return filtered if filtered else retrieved_evidence[:2]
