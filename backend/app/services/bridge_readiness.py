import asyncio
import logging
import httpx
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional

from app.config import settings
from app.services.outbound_pacer import get_outbound_pacer

logger = logging.getLogger(__name__)

class BridgeReadinessWatcher:
    """
    Background worker that monitors the WhatsApp bridge readiness and session health.
    Enforces a stabilization period after bridge becomes READY before signaling
    the outbound queue to process messages.
    """
    def __init__(self):
        self._ready = False
        self._stabilized = False
        self._stabilization_end_time: Optional[datetime] = None
        self._status: Dict[str, Any] = {}
        self._watcher_task: Optional[asyncio.Task] = None
        self._running = False
        self._ready_event = asyncio.Event()

    async def start(self):
        if self._running:
            return
        self._running = True
        self._ready_event.clear()
        self._watcher_task = asyncio.create_task(self._poll_loop())
        logger.info("BridgeReadinessWatcher started background polling loop")

    async def stop(self):
        self._running = False
        if self._watcher_task:
            self._watcher_task.cancel()
            try:
                await self._watcher_task
            except asyncio.CancelledError:
                pass
            self._watcher_task = None
        logger.info("BridgeReadinessWatcher stopped background polling loop")

    def is_ready(self) -> bool:
        if getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api").lower() == "cloud_api":
            return True
        return self._ready

    def is_stabilized(self) -> bool:
        if getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api").lower() == "cloud_api":
            self._state = "QUEUE_ENABLED"
            return True
        if not self._ready:
            self._state = "CONNECTING"
            return False
        if not self._stabilized and self._stabilization_end_time:
            if datetime.now(tz=timezone.utc) >= self._stabilization_end_time:
                self._stabilized = True
                self._state = "QUEUE_ENABLED"
                logger.info("BRIDGE_STABILIZATION_COMPLETED | state=QUEUE_ENABLED")
            else:
                self._state = "STABILIZING"
        elif self._stabilized:
            self._state = "QUEUE_ENABLED"
        return self._stabilized


    def remaining_stabilization_seconds(self) -> float:
        """Return the number of seconds remaining in the bridge stabilization window."""
        if self._stabilized or not self._ready or self._stabilization_end_time is None:
            return 0.0
        return max(0.0, (self._stabilization_end_time - datetime.now(tz=timezone.utc)).total_seconds())

    def get_status(self) -> Dict[str, Any]:
        return {**self._status, "bridge_state": self._state}

    async def wait_until_ready(self, timeout: float = 120.0) -> bool:
        """
        Wait until the bridge is ready.
        Returns True if ready, raises asyncio.TimeoutError on timeout.
        """
        if self._ready and self.is_stabilized():
            return True
        await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
        return True

    async def _poll_loop(self):
        from app.services.outbound_queue import get_outbound_queue
        
        while self._running:
            try:
                async with httpx.AsyncClient() as client:
                    response = await client.get(f"{settings.WHATSAPP_BRIDGE_URL}/status", timeout=5.0)
                    if response.status_code == 200:
                        data = response.json()
                        self._status = data
                        bridge_ready = data.get("bridge_ready", False)
                        session_ready = data.get("session_ready", True) and data.get("status") == "connected"
                        reconnecting = data.get("reconnecting", False)
                        prekey_critical = data.get("prekey_low", False) or data.get("prekey_status") == "CRITICAL"
                        stream_error = data.get("stream_error", False) or data.get("socket_error", False)
                        socket_conn = data.get("socket_connected", True)

                        is_now_ready = (
                            bridge_ready and
                            session_ready and
                            not reconnecting and
                            not prekey_critical and
                            not stream_error and
                            socket_conn
                        )
                    else:
                        is_now_ready = False
                        self._status = {"error": f"HTTP status {response.status_code}"}
            except Exception as e:
                is_now_ready = False
                self._status = {"error": str(e)}

            # Session health verification
            signal_errors = self._status.get("signal_error_attempts", 0)
            is_session_healthy = is_now_ready and (signal_errors < 5)

            # Handle state transitions
            if is_session_healthy != self._ready:
                self._ready = is_session_healthy
                logger.info(
                    f"BRIDGE_READINESS_TRANSITION | old_ready={not is_session_healthy} | "
                    f"new_ready={is_session_healthy} | status={self._status}"
                )
                
                if is_session_healthy:
                    get_outbound_pacer().record_account_linked()
                    if self._status.get("fresh_qr_linked", False):
                        try:
                            from app.services.whatsapp_pacing_scheduler import get_whatsapp_pacing_scheduler
                            get_whatsapp_pacing_scheduler().record_fresh_qr_relink()
                        except Exception as p_err:
                            logger.error(f"Error recording fresh QR relink in pacing scheduler: {p_err}")
                    self._stabilized = False
                    self._state = "STABILIZING"
                    stabilization_secs = settings.WHATSAPP_BRIDGE_STABILIZATION_SECONDS
                    self._stabilization_end_time = datetime.now(tz=timezone.utc) + timedelta(seconds=stabilization_secs)
                    logger.info(
                        f"BRIDGE_STABILIZATION_STARTED | state=STABILIZING | "
                        f"stabilization_seconds={stabilization_secs} | "
                        f"end_time={self._stabilization_end_time.isoformat()}"
                    )
                    # We will set ready_event after stabilization completes in loop check below
                else:
                    self._stabilized = False
                    self._state = "CONNECTING"
                    self._ready_event.clear()
                    logger.info("QUEUE_PAUSED | state=CONNECTING | reason=bridge_unhealthy_or_disconnected")
                    try:
                        get_outbound_queue().pause()
                    except Exception as ex:
                        logger.error(f"Error pausing outbound queue on transition: {ex}")

            # Check stabilization progress
            if self._ready and not self._stabilized:
                if self._stabilization_end_time and datetime.now(tz=timezone.utc) >= self._stabilization_end_time:
                    self._stabilized = True
                    self._ready_event.set()
                    
                    # Stamp DB Recovery Watermark & Generation
                    from app.database import SessionLocal
                    from app import crud
                    db = SessionLocal()
                    try:
                        watermark, gen = crud.record_bridge_recovery(db)
                        watermark_iso = watermark.isoformat() if watermark else datetime.now(tz=timezone.utc).isoformat()
                        logger.info(f"BRIDGE_READY | state=STABILIZED | timestamp={watermark_iso}")
                        logger.info(f"BRIDGE_RECOVERY | state=READY | generation={gen} | watermark={watermark_iso}")
                        logger.info(f"RECOVERY_WATERMARK_CREATED | recovery_generation={gen} | recovery_watermark={watermark_iso}")
                    except Exception as rec_err:
                        logger.error(f"Error recording bridge recovery watermark: {rec_err}")
                    finally:
                        db.close()

                    logger.info("BRIDGE_STABILIZATION_COMPLETED | bridge_ready=True")
                    logger.info("QUEUE_RESUMED | reason=bridge_stabilized")
                    try:
                        get_outbound_queue().resume()
                    except Exception as ex:
                        logger.error(f"Error resuming outbound queue on stabilization: {ex}")
            elif self._ready and self._stabilized:
                try:
                    outbound_q = get_outbound_queue()
                    if outbound_q.is_paused():
                        logger.info("QUEUE_RESUMED | reason=bridge_stabilized_reassert")
                        outbound_q.resume()
                except Exception as ex:
                    logger.error(f"Error re-asserting outbound queue resume: {ex}")

            # Sleep — 60s standby health check when cloud_api is active; 2s/5s when baileys is active
            if getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api").lower() == "cloud_api":
                sleep_time = 60.0
            else:
                sleep_time = 2.0 if not (self._ready and self._stabilized) else 5.0

            try:
                await asyncio.sleep(sleep_time)
            except asyncio.CancelledError:
                break

_watcher_instance = BridgeReadinessWatcher()

def get_bridge_readiness_watcher() -> BridgeReadinessWatcher:
    return _watcher_instance

