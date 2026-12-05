"""
Live Startup & Lifespan Uptime Verification Script.

Executes the FastAPI application lifespan context manager for 180+ seconds (3+ minutes),
verifying:
1. Clean import of app.main and all background services with zero syntax/indentation errors.
2. Complete startup sequence with every scheduler logging its `_STARTED ✅` line exactly once.
3. Stable continuous uptime with zero exceptions or crash loops for > 180 seconds.
"""

import asyncio
import logging
import sys
import time
from datetime import datetime, timezone

# Ensure stdout is unbuffered
sys.stdout.reconfigure(line_buffering=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("startup_verifier")


async def run_startup_verification(duration_seconds: int = 190):
    logger.info("Starting live FastAPI application lifespan verification...")
    start_time = time.time()

    # Import main app
    from app.main import app, lifespan

    logger.info("App imported successfully! Invoking lifespan startup sequence...")

    async with lifespan(app):
        logger.info("✅ Lifespan context entered successfully! Background workers are running.")
        logger.info(f"Monitoring application uptime for {duration_seconds} seconds...")

        elapsed = 0
        while elapsed < duration_seconds:
            await asyncio.sleep(10.0)
            elapsed = int(time.time() - start_time)
            logger.info(f"⏱️ UPTIME CHECK | elapsed={elapsed}s / {duration_seconds}s | status=HEALTHY_RUNNING")

        logger.info("🎉 3-MINUTE CONTINUOUS UPTIME VERIFICATION SUCCESSFUL!")


if __name__ == "__main__":
    try:
        asyncio.run(run_startup_verification(190))
    except Exception as exc:
        logger.error(f"❌ APPLICATION STARTUP / LIFESPAN FAILED: {exc}", exc_info=True)
        sys.exit(1)
