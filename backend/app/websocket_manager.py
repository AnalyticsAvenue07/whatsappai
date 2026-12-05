from typing import List, Dict
from fastapi import WebSocket
import json

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []
        self.lead_subscribers: Dict[int, List[WebSocket]] = {}

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        # Remove from lead subscribers
        for lead_id in self.lead_subscribers:
            if websocket in self.lead_subscribers[lead_id]:
                self.lead_subscribers[lead_id].remove(websocket)

    async def broadcast(self, message: dict):
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except:
                pass

    async def send_lead_update(self, lead_id: int, update_type: str, data: dict):
        message = {
            "type": "lead_update",
            "lead_id": lead_id,
            "update_type": update_type,
            "data": data
        }
        await self.broadcast(message)

    async def send_notification(self, notification: dict):
        message = {
            "type": "notification",
            "data": notification
        }
        await self.broadcast(message)

    async def send_new_lead_event(self, lead_data: dict):
        """
        Broadcast NEW_LEAD_RECEIVED event to all connected clients.

        Called by the scheduler when a new lead is ingested from TeleCRM.
        Frontend listens for this event to refresh the lead list in real-time.
        """
        from datetime import datetime, timezone

        message = {
            "type": "NEW_LEAD_RECEIVED",
            "data": lead_data,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }
        await self.broadcast(message)

manager = ConnectionManager()