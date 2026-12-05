import logging
import re
from typing import Any, Optional
from sqlalchemy.orm import Session
from app import crud, models
from app.config import settings
from app.services.memory_manager import MultiLevelMemoryManager
from app.services.whatsapp_service import WhatsAppService
from app.services.message_types import MessageType

logger = logging.getLogger(__name__)

class ConsultationHandler:
    BUYING_INTENT_REGEXES = [
        # ── Explicit consultation / callback requests ───────────────────────────
        re.compile(r"\b(want|need|request|schedule|book|arrange)\s+(a\s+)?(free\s+)?(call|consultation|consulation|consualtion|callback|discussion|session|meeting)\b", re.IGNORECASE),
        re.compile(r"\b(schedule|book)\s+(a\s+)?(free\s+)?(call|consultation|consulation|consualtion|session|meeting|discussion)\b", re.IGNORECASE),
        re.compile(r"\b(call|contact|reach)\s+me\b", re.IGNORECASE),
        re.compile(r"\bcontact\s+me\b", re.IGNORECASE),
        re.compile(r"\bcallback\b", re.IGNORECASE),
        re.compile(r"\b(please\s+)?(contact|call)\s+me\b", re.IGNORECASE),
        re.compile(r"\b(can|could)\s+(someone|somebody|a\s+consultant|an\s+expert|a\s+counselor)\s+(please\s+)?(call|contact|reach|talk\s+to)\s+me\b", re.IGNORECASE),
        # Speak/talk to consultant/data-scientist/expert
        re.compile(r"\b(speak|talk|chat)\s+(to|with)\s+(?:a\s+|an\s+|the\s+|your\s+)?(consultant|consulant|consaltant|counselor|counsellor|data\s+scientist|expert|advisor|senior|someone|somebody)\b", re.IGNORECASE),
        re.compile(r"\bconnect\s+(me\s+)?(with|to)\s+(?:a\s+|an\s+|the\s+|your\s+)?(consultant|consulant|consaltant|counselor|data\s+scientist|expert|advisor|senior|someone)\b", re.IGNORECASE),
        re.compile(r"\b(want|need)\s+to\s+(speak|talk|chat)\s+(with|to)\s+(?:a\s+|an\s+|the\s+|your\s+)?(consultant|consulant|consaltant|expert|advisor|data\s+scientist|senior|someone|somebody)\b", re.IGNORECASE),
        re.compile(r"\b(can|could)\s+i\s+(talk|speak)\s+(to|with)\s+(?:a\s+|an\s+|the\s+|your\s+)?(consultant|consulant|consaltant|expert|advisor|counselor|senior)\b", re.IGNORECASE),
        re.compile(r"\b(want|need)\s+(a\s+)?callback\b", re.IGNORECASE),
        re.compile(r"\barrange\s+(a\s+)?(call|consultation)\b", re.IGNORECASE),
        # Career guidance / program selection / background suitability
        re.compile(r"\b(need|want|looking\s+for)\s+(career\s+)?guidance\b", re.IGNORECASE),
        re.compile(r"\bwhich\s+(course|program|training)\s+(should|can)\s+i\s+(choose|join|take|enroll|opt\s+for)\b", re.IGNORECASE),
        re.compile(r"\bwhich\s+(course|program)\s+is\s+best\s+for\s+my\s+(career|background|profile)\b", re.IGNORECASE),
        re.compile(r"\b(i\s*am|from)\s+(mechanical|civil|electrical|ece|cse|it|commerce|arts|non[- ]tech|fresher|working)\b.*\b(which\s+(course|program)|how\s+to\s+join|can\s+i\s+join)\b", re.IGNORECASE),
        re.compile(r"\bwhat\s+(course|program)\s+is\s+(suitable|good|recommended|best)\s+for\s+me\b", re.IGNORECASE),
        # Pre-enrollment doubts / clarification
        re.compile(r"\b(have|got)\s+(some\s+|a\s+few\s+)?(doubts|questions|clarifications?)\s+(before|prior\s+to)\s+(joining|enrolling|registering|taking)\b", re.IGNORECASE),
        re.compile(r"\b(need|want)\s+(some\s+|a\s+)?clarification\s+(before|prior\s+to)\s+(joining|enrolling|registering)\b", re.IGNORECASE),
        # Explicit enrollment / purchase / join / interest
        re.compile(r"\b(i\s*am\s+)?interested\s+(in|for|to)\s+(this\s+|the\s+)?(course|program|training|batch|learning|analytics|data\s+engineering|genai|ai|join|enrolling|joining)\b", re.IGNORECASE),
        re.compile(r"\b(yes,?\s*)?(i\s*am\s+)?interested(\s+to\s+join|\s+in\s+joining|\s+in\s+this|\s+in\s+the\s+program|\s+in\s+the\s+course)?\b", re.IGNORECASE),
        re.compile(r"\bwant\s+to\s+(enroll|join|register|sign\s+up|purchase|buy|take\s+this\s+course|take\s+the\s+course|proceed)\b", re.IGNORECASE),
        re.compile(r"\bwould\s+like\s+to\s+(enroll|join|register|sign\s+up|purchase|buy|take\s+this\s+course|proceed)\b", re.IGNORECASE),
        re.compile(r"\binterested\s+in\s+(enrolling|joining|registering)\b", re.IGNORECASE),
        re.compile(r"\b(enroll|register|join)\s+(now|the\s+program|the\s+course|the\s+class|today)\b", re.IGNORECASE),
        re.compile(r"\b(reserve|book)\s+(seat|spot|my\s+seat|my\s+spot)\b", re.IGNORECASE),
        re.compile(r"\b(send|share)\s+(the\s+)?(payment\s+link|payment\s+details|razorpay|enrollment\s+link)\b", re.IGNORECASE),
        re.compile(r"\b(ready|planning)\s+to\s+(join|enroll|register|pay|start\s+the\s+course|proceed)\b", re.IGNORECASE),
        re.compile(r"\bstart\s+the\s+course\b", re.IGNORECASE),
        re.compile(r"\bi\s+want\s+to\s+(join|enroll|register|proceed)\b", re.IGNORECASE),
        # Hinglish / multilingual explicit variants
        re.compile(r"\b(call\s*karo|baat\s*karni|contact\s*karo|connect\s*karo|callback\s*chahiye)\b", re.IGNORECASE),
        re.compile(r"\b(mujhe\s*call|call\s*me\s*back)\b", re.IGNORECASE),
    ]

    STRONG_INTEREST_REGEXES = [
        re.compile(r"\b(i\s*am\s+|i'm\s+)?(very\s+|highly\s+|really\s+)?interested(\s+(in|for|to|about)\s+(this\s+|the\s+)?(course|program|training|batch|learning|analytics|data|genai|engineering|joining|enrolling))?\b", re.IGNORECASE),
        re.compile(r"\b(want|would like|ready|planning)\s+to\s+(join|enroll|register|start|sign up|buy|purchase|proceed)\b", re.IGNORECASE),
        re.compile(r"\b(i\s*want\s+to|ready\s+to|planning\s+to)\s+(join|enroll|register|buy|purchase|proceed)\b", re.IGNORECASE),
        re.compile(r"\b(sign\s+me\s+up|i'm\s+in|im\s+in|let's\s+do\s+it|lets\s+do\s+it|i'd\s+like\s+to\s+proceed|like\s+to\s+proceed)\b", re.IGNORECASE),
        re.compile(r"\binterested\s+in\s+(enrolling|joining|registering|starting|buying)\b", re.IGNORECASE),
        re.compile(r"\b(want\s+to\s+buy\s+the\s+course|ready\s+to\s+join)\b", re.IGNORECASE),
    ]

    @classmethod
    def is_strong_interest(cls, message: str) -> bool:
        msg_clean = message.strip()
        if not msg_clean:
            return False
        # Guard: Informational questions about consultation or procedure are NOT strong buying interest
        for pattern in cls.INFORMATIONAL_CONSULTATION_REGEXES:
            if pattern.search(msg_clean):
                return False
        for pattern in cls.INFORMATIONAL_PROCEDURE_REGEXES:
            if pattern.search(msg_clean):
                return False
        if any(w in msg_clean.lower() for w in ["procedure", "how to join", "steps to join", "how do i join", "who can join", "am i eligible", "what is the procedure"]):
            return False
        for pattern in cls.STRONG_INTEREST_REGEXES:
            if pattern.search(msg_clean):
                return True
        return False

    INFORMATIONAL_CONSULTATION_REGEXES = [
        re.compile(r"\b(why|what happens|what will happen|what is|how does|explain|tell me about|is it mandatory|is\s+consultation\s+(?:required|mandatory|needed|compulsory)|purpose of|what do you (?:do|ask|discuss))\b.*\b(consultation|callback|discussion|call)\b", re.IGNORECASE),
        re.compile(r"\b(consultation|callback)\b.*\b(why|what happens|what is|how does|explain|purpose)\b", re.IGNORECASE),
        re.compile(r"\bwhy\s+(?:is|do\s+we\s+need|do\s+i\s+need)\s+(?:a\s+)?consultation\b", re.IGNORECASE),
        re.compile(r"\bwhat\s+(?:happens|is\s+discussed|do\s+we\s+do)\s+(?:in|during)\s+(?:the\s+)?consultation\b", re.IGNORECASE),
        re.compile(r"\b(?:is|are)\s+(?:a\s+)?consultation\s+(?:mandatory|required|compulsory|necessary)\b", re.IGNORECASE),
    ]

    INFORMATIONAL_PROCEDURE_REGEXES = [
        re.compile(r"\b(?:what\s+is\s+the|explain\s+the|tell\s+me\s+about\s+the|what\s+are\s+the|describe\s+the)\s+(?:procedure|process|steps|criteria)\s+(?:to|for)\s+(?:join|enroll|admission|register|apply)", re.IGNORECASE),
        re.compile(r"\b(?:explain|describe|tell\s+me\s+about|what\s+is)\s+(?:the\s+)?(?:admission|enrollment|joining)\s+(?:process|procedure|steps)\b", re.IGNORECASE),
        re.compile(r"\bprocedure\s+to\s+(?:join|enroll|admission|register)\b", re.IGNORECASE),
        re.compile(r"\b(?:how\s+does|how\s+is\s+the)\s+(?:admission|enrollment|joining)\s+(?:process|procedure)\s+work\b", re.IGNORECASE),
        re.compile(r"\bhow\s+(?:can\s+i|do\s+i|to)\s+(?:join|enroll|register|apply)\b", re.IGNORECASE),
        re.compile(r"\b(?:steps|process|procedure)\s+(?:to|for)\s+(?:join|enroll|register|apply|admission)\b", re.IGNORECASE),
    ]


    @classmethod
    def is_buying_intent(cls, message: str, intent_path: str = "") -> bool:
        """
        Check if the incoming message shows clear buying intent/consultation interest (Fix 4).
        Explicitly excludes informational curiosity/objection questions about consultation and factual joining procedure.
        """
        msg_clean = message.strip()
        if not msg_clean:
            return False

        # 0. Check if this is an informational objection/curiosity question about consultation or procedure
        for pattern in cls.INFORMATIONAL_CONSULTATION_REGEXES:
            if pattern.search(msg_clean):
                return False

        for pattern in cls.INFORMATIONAL_PROCEDURE_REGEXES:
            if pattern.search(msg_clean):
                return False

        # 1. Regex check for explicit booking/scheduling/callback requests
        for pattern in cls.BUYING_INTENT_REGEXES:
            if pattern.search(msg_clean):
                return True

        # 2. Classified intent check (only explicit commercial actions, not general inquiries)
        buying_intents = {
            "SUPPORT.consultation",
            "SUPPORT.callback",
            "SUPPORT.human_help",
            "COURSE.purchase_intent",
            "COURSE.enrollment_intent",
            "ENROLLMENT.registration",
        }
        if intent_path in buying_intents and not any(w in msg_clean.lower() for w in ["why", "what is", "what happens", "how", "procedure", "process"]):
            return True

        return False

    @classmethod
    def format_notification(
        cls,
        lead: models.Lead,
        summary: str,
        state: str,
        detected_intent: str = "SUPPORT.consultation",
        latest_message: str = "N/A",
        interest_score: int = 100,
        correlation_id: str = "N/A",
        program: Optional[str] = None,
        lead_signal: Optional[str] = None,
        key_concerns: Optional[str] = None,
    ) -> str:
        """
        Create a consultant notification string containing candidate details,
        conversation summary, and clear call-to-action instructions for Crm Updates.
        """
        from datetime import datetime, timezone, timedelta

        name = lead.name or "Unknown"
        phone = lead.phone or "Unknown"

        now_utc = datetime.now(tz=timezone.utc)
        ist = now_utc + timedelta(hours=5, minutes=30)
        timestamp = ist.strftime("%d %b %Y, %H:%M IST")

        email_line = f"✉️ *Email:*    {lead.email}\n" if lead.email else ""
        prog_str = program or (lead.memory_v2.get("episodic", {}).get("preferred_course") if lead.memory_v2 else None) or "Analytics Avenue Programs (Data / AI)"
        signal_str = lead_signal or "Buying Intent / Consultation Request"
        concerns_str = key_concerns or (lead.memory_v2.get("episodic", {}).get("background") if lead.memory_v2 else None) or "Candidate expressed direct interest and requested consultation / program guidance."

        notification_text = f"""🔥 *HOT LEAD / CONSULTATION REQUEST*
━━━━━━━━━━━━━━━━━━━━

👤 *Lead Name:* {name}
📱 *Phone:*   {phone}
{email_line}🎯 *Business Intent:* {detected_intent}
🔥 *Lead Signal:* {signal_str}
📚 *Program / Active Program:* {prog_str}
💬 *Latest Message:* {latest_message}

🧠 *Conversation Summary:*
{summary}

❓ *Key Questions / Concerns:*
{concerns_str}

💡 *Recommended Action:*
Senior consultant / salesperson should contact the candidate.

🔗 *Request ID:* {correlation_id}
🕐 *Time:* {timestamp}"""
        return notification_text

    @classmethod
    def format_strong_interest_notification(
        cls,
        lead: models.Lead,
        summary: str,
        state: str,
        detected_intent: str = "strong_interest_detected",
        latest_message: str = "N/A",
        interest_score: int = 75,
        correlation_id: str = "N/A"
    ) -> str:
        """
        Create a notification string for strong interest/enrollment readiness for Crm Updates.
        """
        from datetime import datetime, timezone, timedelta

        name = lead.name or "Unknown"
        phone = lead.phone or "Unknown"

        now_utc = datetime.now(tz=timezone.utc)
        ist = now_utc + timedelta(hours=5, minutes=30)
        timestamp = ist.strftime("%d %b %Y, %H:%M IST")

        # Map interest score to buying-intent level
        if interest_score >= 70:
            buying_intent_level = f"High ({interest_score}/100)"
        elif interest_score >= 30:
            buying_intent_level = f"Medium ({interest_score}/100)"
        else:
            buying_intent_level = f"Low ({interest_score}/100)"

        email_line = f"✉️ *Email:*    {lead.email}\n" if lead.email else ""

        notification_text = f"""🔥 *STRONG INTEREST SIGNAL*
━━━━━━━━━━━━━━━━━━━━

👤 *Candidate Name:* {name}
📱 *Phone:*   {phone}
{email_line}🕐 *Time:*    {timestamp}
💼 *Current Role:* {lead.memory_v2.get('episodic', {}).get('background', 'Not specified') if lead.memory_v2 else 'Not specified'}
🔥 *Buying Intent:* {buying_intent_level}
🔄 *Conversation State:* {state}
🏷️ *Detected Intent:* {detected_intent}
💬 *Latest Customer Message:* {latest_message}
🆔 *Correlation ID:* {correlation_id}

📝 *AI Conversation Summary:*
{summary}

📌 *Action:*
Please follow up — candidate shows strong enrollment interest."""
        return notification_text

    @classmethod
    def sync_consultation_requested_crm_atomic(
        cls,
        db: Session,
        lead: models.Lead,
        memory_mgr: MultiLevelMemoryManager,
        summary: str,
        request_id: str
    ) -> None:
        """
        Atomically update lead fields in DB, update memory CRM status, 
        and write timeline event log in one commit transaction.
        """
        try:
            # 1. Update Lead DB fields
            lead.status = "interested"
            lead.conversation_state = "CONSULTATION"
            lead.consultation_requested = True
            
            # 2. Update memory manager CRM memory
            memory_mgr.crm.lead_status = "interested"
            memory_mgr.crm.consultation_requested = True
            
            # 3. Save memory_v2 back to DB
            lead.memory_v2 = memory_mgr.to_dict()

            # Cancel pending automated follow-ups
            try:
                from app.services.followup_scheduler import FollowupScheduler
                FollowupScheduler.cancel_initial_followups(db, lead.id, reason="consultation_requested")
                FollowupScheduler.cancel_memory_followup(db, lead.id, reason="consultation_requested")
            except Exception as fu_err:
                logger.warning(f"[{request_id}] Followup cancel on consultation error: {fu_err}")
            
            # 4. Create database event log
            log_entry = models.AIEventLog(
                event_name="CONSULTATION_REQUESTED",
                lead_id=lead.id,
                phone=lead.phone,
                request_id=request_id,
                payload={
                    "status": "interested",
                    "stage": "CONSULTATION",
                    "summary": summary
                }
            )
            db.add(log_entry)
            db.commit()
            logger.info(f"[{request_id}] CRM_SYNC_ATOMIC | Atomically updated lead_id={lead.id} status to interested")
        except Exception as e:
            db.rollback()
            logger.error(f"[{request_id}] CRM_SYNC_ATOMIC_FAILED | error={e}")
            raise e

    @classmethod
    def sync_strong_interest_crm_atomic(
        cls,
        db: Session,
        lead: models.Lead,
        memory_mgr: MultiLevelMemoryManager,
        summary: str,
        request_id: str
    ) -> None:
        """
        Atomically update lead fields in DB for strong interest signal.
        """
        try:
            # Only update status to interested if not already higher priority status
            if lead.status not in ("completed", "enrolled", "paused"):
                lead.status = "interested"
            if lead.conversation_state not in ("CONSULTATION", "PAYMENT", "COMPLETED"):
                lead.conversation_state = "INTEREST"
                
            memory_mgr.crm.lead_status = lead.status or "interested"
            lead.memory_v2 = memory_mgr.to_dict()
            
            # Cancel pending automated follow-ups on strong interest
            try:
                from app.services.followup_scheduler import FollowupScheduler
                FollowupScheduler.cancel_initial_followups(db, lead.id, reason="strong_interest_detected")
                FollowupScheduler.cancel_memory_followup(db, lead.id, reason="strong_interest_detected")
            except Exception as fu_err:
                logger.warning(f"[{request_id}] Followup cancel on strong interest error: {fu_err}")

            log_entry = models.AIEventLog(

                event_name="STRONG_INTEREST_SIGNAL",
                lead_id=lead.id,
                phone=lead.phone,
                request_id=request_id,
                payload={
                    "status": lead.status,
                    "stage": lead.conversation_state,
                    "summary": summary
                }
            )
            db.add(log_entry)
            db.commit()
            logger.info(f"[{request_id}] STRONG_INTEREST_CRM_SYNC | Atomically updated lead_id={lead.id} status to interested")
        except Exception as e:
            db.rollback()
            logger.error(f"[{request_id}] STRONG_INTEREST_CRM_SYNC_FAILED | error={e}")
            raise e

    @classmethod
    async def handle_consultation_request(
        cls,
        db: Session,
        lead: models.Lead,
        message: str,
        memory_mgr: MultiLevelMemoryManager,
        request_id: str,
        inbound_message_id: Optional[str] = None,
    ) -> str:
        """
        Handle a candidate's consultation request.
        1. Atomically updates lead fields and logs event in DB
        2. Automatically creates and sends consultant notification to configured CRM updates group
        3. Returns the confirmation message
        """
        # Generate 5-line conversation summary from memory
        summary = cls.generate_summary_from_memory(memory_mgr)

        # Atomically sync updates to CRM
        cls.sync_consultation_requested_crm_atomic(db, lead, memory_mgr, summary, request_id)
        
        from app.services.notification_router import (
            CRMNotificationType,
            resolve_crm_notification_group,
            get_notification_correlation_id,
            log_crm_routing,
        )
        target_group = resolve_crm_notification_group(CRMNotificationType.CONSULTATION_REQUEST)
        inbound_msg_id = inbound_message_id or request_id
        cid = get_notification_correlation_id(CRMNotificationType.CONSULTATION_REQUEST, lead.id, suffix=inbound_msg_id)
        log_crm_routing(CRMNotificationType.CONSULTATION_REQUEST, target_group, lead.id, cid)

        # Format the notification text
        notification_msg = cls.format_notification(
            lead=lead,
            summary=summary,
            state=lead.conversation_state or "ACTIVE_CONVERSATION",
            latest_message=message,
            correlation_id=cid,
        )
        
        # Send notification to the configured CRM updates group
        try:
            logger.info(f"[{cid}] CONSULTATION_INTENT_DETECTED | lead_id={lead.id} | message={message!r}")
            logger.info(f"[{cid}] Queueing consultation notification for CRM group: {target_group}")
            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            payload = {
                "group_name": target_group,
                "message": notification_msg,
                "message_type": MessageType.CRM_NOTIFICATION,
                "crm_notification": True,
                "lead_id": lead.id if lead else None,
                "correlation_id": cid,
                "inbound_message_id": inbound_msg_id,
                "inbound_wamid": inbound_msg_id,
            }
            get_outbound_queue().push("whatsapp", payload, request_id or cid, priority=QueuePriority.CRM_NOTIFICATION)
            logger.info(f"[{cid}] CONSULTANT_NOTIFY_QUEUED | group_name={target_group} | lead_id={lead.id}")
        except Exception as e:
            logger.error(f"[{cid}] Failed to queue group notification: {e}")

        # Return confirmation response
        return "Thank you! A senior consultant from Analytics Avenue will reach out to you shortly to discuss your requirements and arrange the consultation. 😊"

    @classmethod
    def generate_summary_from_memory(cls, memory_mgr: MultiLevelMemoryManager) -> str:
        """Delegate summary generation to memory manager."""
        return memory_mgr.generate_summary_for_notification()
