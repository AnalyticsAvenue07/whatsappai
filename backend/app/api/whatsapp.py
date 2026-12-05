from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends
from sqlalchemy.orm import Session
from app.schemas import WhatsAppMessage
from app.services.whatsapp_service import WhatsAppService
from app.database import get_db
from app import crud

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

@router.post("/send")
async def send_whatsapp_message(
    message: WhatsAppMessage,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Send WhatsApp message — queued through global pacer worker."""
    from app.services.outbound_queue import get_outbound_queue, QueuePriority
    import time
    req_id = f"api_send_{int(time.time())}"
    
    try:
        payload = {
            "phone": message.to,
            "group_name": message.group_name,
            "message": message.message,
            "message_type": "MANUAL",
        }
        enqueued = get_outbound_queue().push(
            task_type="whatsapp",
            payload=payload,
            request_id=req_id,
            priority=QueuePriority.USER_REPLY,
        )
        return {"status": "queued", "enqueued": enqueued, "request_id": req_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/status")
async def get_whatsapp_status():
    """Check WhatsApp connection status"""
    whatsapp_service = WhatsAppService()
    status = await whatsapp_service.get_connection_status()
    return {"status": status}

@router.post("/group/broadcast")
async def broadcast_to_group(
    message: str,
    background_tasks: BackgroundTasks
):
    """Broadcast message to Crm Testing group — queued through global pacer worker."""
    from app.services.outbound_queue import get_outbound_queue, QueuePriority
    import time
    req_id = f"api_bcast_{int(time.time())}"
    
    try:
        payload = {
            "group_name": "Crm Testing",
            "message": message,
            "message_type": "CRM_NOTIFICATION",
            "crm_notification": True,
        }
        enqueued = get_outbound_queue().push(
            task_type="whatsapp",
            payload=payload,
            request_id=req_id,
            priority=QueuePriority.CRM_NOTIFICATION,
        )
        return {"status": "queued", "enqueued": enqueued, "request_id": req_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))