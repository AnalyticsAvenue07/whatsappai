import asyncio
import logging
from datetime import datetime, timezone, timedelta
from app.database import SessionLocal
from app import models, crud

logger = logging.getLogger(__name__)

# Strong reference to prevent garbage collection
_idle_detector_task: asyncio.Task = None

async def _conversation_idle_detector_loop():
    logger.info("Background conversation idle detector loop started.")
    while True:
        try:
            # Run checks every 2 minutes
            await asyncio.sleep(120)
            
            db = SessionLocal()
            try:
                now = datetime.now(timezone.utc)
                cutoff_24h = now - timedelta(hours=24)
                cutoff_30m = now - timedelta(minutes=30)

                # 1. Transition to CLOSED (idle > 24 hours)
                leads_to_close = db.query(models.Lead).filter(
                    models.Lead.last_message_time < cutoff_24h,
                    models.Lead.conversation_state.notin_(["CLOSED", "PAUSED", "HANDOFF_ACTIVE"])
                ).all()
                
                for lead in leads_to_close:
                    lead.conversation_state = "CLOSED"
                    logger.info(f"[IDLE_DETECTION] lead_id={lead.id} | state transitioned to CLOSED (idle > 24h)")
                
                # 2. Transition to IDLE (idle > 30 minutes, currently ACTIVE_CONVERSATION)
                leads_to_idle = db.query(models.Lead).filter(
                    models.Lead.last_message_time < cutoff_30m,
                    models.Lead.conversation_state.in_(["ACTIVE_CONVERSATION", "GREETING_SENT"])
                ).all()
                
                for lead in leads_to_idle:
                    prev_state = lead.conversation_state
                    lead.conversation_state = "IDLE"
                    logger.info(f"[IDLE_DETECTION] lead_id={lead.id} | state transitioned from {prev_state} to IDLE (idle > 30m)")

                    # Schedule post-conversation consultant follow-up & memory follow-up for leads that had an active conversation with real interaction
                    if prev_state == "ACTIVE_CONVERSATION":
                        try:
                            has_real_interaction = (
                                lead.last_customer_message_at is not None
                                or db.query(models.Conversation).filter(
                                    models.Conversation.lead_id == lead.id,
                                    models.Conversation.direction == "incoming"
                                ).first() is not None
                            )
                            if has_real_interaction:
                                lead.conversation_stopped_at = lead.last_message_time or now
                                from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
                                FollowupScheduler.schedule_post_conversation_followups(
                                    db=db,
                                    lead_id=lead.id,
                                    conversation_stopped_at=lead.conversation_stopped_at,
                                    request_id=f"idle_stop_{lead.id}",
                                )
                                FollowupScheduler.schedule_memory_followup(db, lead.id, f"idle_transition_{lead.id}")
                                get_followup_scheduler().wake()
                        except Exception as _fu_err:
                            logger.warning(f"[IDLE_DETECTION] Error scheduling followups for lead_id={lead.id}: {_fu_err}")

                db.commit()
            except Exception as e:
                db.rollback()
                logger.error(f"[IDLE_DETECTION_ERROR] Error running idle checks: {e}")
            finally:
                db.close()
                
        except asyncio.CancelledError:
            logger.info("Background conversation idle detector loop cancelled.")
            break
        except Exception as e:
            logger.error(f"[IDLE_DETECTION_ERROR] Unhandled exception in loop: {e}")
            await asyncio.sleep(10)

def start_idle_detector_task():
    global _idle_detector_task
    if _idle_detector_task is None or _idle_detector_task.done():
        _idle_detector_task = asyncio.create_task(_conversation_idle_detector_loop())
        logger.info("Spawned background conversation idle detector task.")
