from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List
from app import crud, schemas
from app.database import get_db
from app.services.ai_service import AIService

router = APIRouter(prefix="/conversations", tags=["conversations"])

@router.post("/{lead_id}/respond", response_model=schemas.AIResponse)
async def generate_ai_response(
    lead_id: int,
    message: str,
    db: Session = Depends(get_db)
):
    """Generate AI response for lead message"""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    
    ai_service = AIService()
    
    # Get conversation history
    conversations = crud.get_conversations_by_lead(db, lead_id, limit=10)
    history = [
        {"role": "user" if conv.direction == "incoming" else "assistant", 
         "content": conv.message if conv.direction == "incoming" else conv.response}
        for conv in conversations
    ]
    
    # Generate AI response
    ai_response = await ai_service.generate_response(
        message=message,
        lead_name=lead.name or "Customer",
        conversation_history=history
    )
    
    # Save conversation
    conversation = schemas.ConversationCreate(
        lead_id=lead_id,
        message=message,
        response=ai_response.response,
        direction="incoming"
    )
    crud.create_conversation(db, conversation)
    
    return ai_response


@router.get("/ai/diagnostics/{lead_id}")
async def get_ai_diagnostics(
    lead_id: int,
    db: Session = Depends(get_db)
):
    """Retrieve RAG and LangGraph diagnostics for a lead conversation."""
    lead = crud.get_lead(db, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
        
    # Query latest events for this lead
    events = db.query(models.AIEventLog).filter_by(lead_id=lead_id).order_by(models.AIEventLog.created_at.desc()).limit(20).all()
    
    # Query latest learning records
    learning_records = db.query(models.AILearningRecord).filter_by(lead_id=lead_id).order_by(models.AILearningRecord.created_at.desc()).limit(5).all()
    
    # Query checkpoints
    checkpoint = db.query(models.LangGraphCheckpointRecord).filter(models.LangGraphCheckpointRecord.thread_id.like(f"{lead.phone}%")).order_by(models.LangGraphCheckpointRecord.created_at.desc()).first()
    
    # Prepare diagnostics payload
    event_list = []
    for e in events:
        event_list.append({
            "event_name": e.event_name,
            "request_id": e.request_id,
            "created_at": e.created_at,
            "payload": e.payload
        })
        
    checkpoint_info = None
    if checkpoint:
        checkpoint_info = {
            "checkpoint_id": checkpoint.checkpoint_id,
            "parent_checkpoint_id": checkpoint.parent_checkpoint_id,
            "graph_version": checkpoint.graph_version,
            "prompt_version": checkpoint.prompt_version,
            "memory_version": checkpoint.memory_version,
            "retriever_version": checkpoint.retriever_version,
            "created_at": checkpoint.created_at
        }
        
    # Get conversation history
    conversations = crud.get_conversations_by_lead(db, lead_id, limit=5)
    timeline = []
    for conv in reversed(conversations):
        timeline.append({
            "direction": conv.direction,
            "message": conv.message,
            "response": conv.response,
            "quality_score": conv.quality_score,
            "hit_type": conv.hit_type,
            "timestamp": conv.timestamp
        })

    return {
        "lead_id": lead_id,
        "phone": lead.phone,
        "conversation_stage": lead.conversation_stage,
        "conversation_state": lead.conversation_state,
        "timeline": timeline,
        "checkpoint": checkpoint_info,
        "events": event_list,
        "learning_records": [
            {
                "question": r.question,
                "intent_path": r.intent_path,
                "similarity_score": r.similarity_score,
                "final_answer": r.final_answer,
                "created_at": r.created_at
            } for r in learning_records
        ]
    }