import logging
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.orm import Session
from app import models

logger = logging.getLogger(__name__)

class MessageLifecycleTracker:
    @staticmethod
    def create_lifecycle(db: Session, message_id: str, phone: str, request_id: str, status: str) -> None:
        try:
            # Check if already exists
            existing = db.query(models.MessageLifecycle).filter(models.MessageLifecycle.message_id == message_id).first()
            if existing:
                # If it already exists, just update the request_id if needed
                if request_id and existing.request_id != request_id:
                    existing.request_id = request_id
                    db.commit()
                return
            
            now = datetime.now(timezone.utc)
            record = models.MessageLifecycle(
                message_id=message_id,
                phone=phone,
                request_id=request_id,
                status=status,
                received_at=now if status in ("RECEIVED", "MESSAGE_RECEIVED") else None,
                queued_at=now if status in ("QUEUED", "QUEUE") else None,
                processing_at=now if status in ("PROCESSING", "HANDLER") else None,
            )
            db.add(record)
            db.commit()
            logger.info(f"[{request_id}] LIFECYCLE_STAGE_REACHED | message_id={message_id} | stage={status}")
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to create lifecycle for message_id={message_id}: {e}")

    @staticmethod
    def update_lifecycle(db: Session, request_id: str, status: str, error: Optional[str] = None) -> None:
        try:
            record = db.query(models.MessageLifecycle).filter(models.MessageLifecycle.request_id == request_id).first()
            if not record:
                # Try finding by message_id in case request_id is not mapped yet
                record = db.query(models.MessageLifecycle).filter(models.MessageLifecycle.message_id == request_id).first()
                if not record:
                    now = datetime.now(timezone.utc)
                    record = models.MessageLifecycle(
                        message_id=request_id,
                        phone="unknown",
                        request_id=request_id,
                        status=status,
                    )
                    db.add(record)
            
            record.status = status
            now = datetime.now(timezone.utc)
            
            # Map statuses to columns
            if status in ("RECEIVED", "MESSAGE_RECEIVED"):
                record.received_at = now
            elif status in ("QUEUED", "QUEUE"):
                record.queued_at = now
            elif status in ("PROCESSING", "HANDLER", "AI_PROCESSING"):
                record.processing_at = now
            elif status in ("RETRIEVAL", "RAG"):
                record.retrieval_at = now
            elif status in ("LLM", "LANGGRAPH", "GENERATION", "AI_FINALIZED"):
                record.llm_at = now
            elif status in ("VALIDATION", "DEDUP_CHECK"):
                record.validation_at = now
            elif status == "FORMATTING":
                record.formatting_at = now
            elif status in ("OUTBOUND", "OUTBOUND_QUEUED", "OUTBOUND_SENDING", "OUTBOUND_SENT", "SENT"):
                record.outbound_at = now
            elif status in ("DELIVERED", "MESSAGE_DELIVERED", "COMPLETED"):
                record.delivered_at = now
            
            if error:
                record.error = error
                
            db.commit()
            logger.info(f"[{request_id}] LIFECYCLE_STAGE_REACHED | stage={status} | error={bool(error)}")
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to update lifecycle for request_id={request_id}: {e}")

    @staticmethod
    def get_lifecycle_status(db: Session, request_id: str) -> Optional[str]:
        """Returns the current persisted lifecycle status for a request_id."""
        try:
            record = db.query(models.MessageLifecycle).filter(models.MessageLifecycle.request_id == request_id).first()
            if not record:
                record = db.query(models.MessageLifecycle).filter(models.MessageLifecycle.message_id == request_id).first()
            return record.status if record else None
        except Exception as e:
            logger.warning(f"Failed to fetch lifecycle for request_id={request_id}: {e}")
            return None


get_lifecycle_status = MessageLifecycleTracker.get_lifecycle_status


