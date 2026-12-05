"""
SMTP Connectivity Diagnostics Utility.

Provides non-destructive diagnostics for SMTP infrastructure:
  1. DNS resolution of SMTP hostname
  2. TCP socket connectivity to SMTP host and port
  3. TLS/STARTTLS protocol negotiation
  4. Authentication handshake verification

CRITICAL: Never logs or exposes credentials.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Any, Dict, Optional

import aiosmtplib

logger = logging.getLogger(__name__)


async def check_smtp_connectivity(
    host: str,
    port: int,
    username: str,
    password: str,
    start_tls: bool = True,
    use_tls: bool = False,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """
    Perform a step-by-step diagnostic on SMTP connectivity.
    Returns structured results per step.
    """
    result: Dict[str, Any] = {
        "success": False,
        "host": host,
        "port": port,
        "dns_resolved": False,
        "tcp_connected": False,
        "tls_established": False,
        "auth_successful": False,
        "failed_step": None,
        "error_category": None,
        "error_message": None,
        "duration_ms": 0.0,
    }

    start_time = time.time()

    # Step 1: DNS Resolution
    try:
        loop = asyncio.get_running_loop()
        addr_info = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
        if not addr_info:
            raise socket.gaierror(f"No IP addresses resolved for host {host}")
        result["dns_resolved"] = True
        logger.info(f"SMTP_DIAGNOSTIC_DNS_OK | host={host}")
    except Exception as e:
        result["failed_step"] = "DNS_RESOLUTION"
        result["error_category"] = "DNS_ERROR"
        result["error_message"] = str(e)
        result["duration_ms"] = round((time.time() - start_time) * 1000, 2)
        logger.error(f"SMTP_DIAGNOSTIC_DNS_FAIL | host={host} | error={e}")
        return result

    # Step 2 & 3 & 4: SMTP Connect, TLS & Auth via aiosmtplib
    smtp: Optional[aiosmtplib.SMTP] = None
    try:
        smtp = aiosmtplib.SMTP(
            hostname=host,
            port=port,
            start_tls=start_tls,
            use_tls=use_tls,
            timeout=timeout,
        )
        # Connect & Handshake
        await smtp.connect()
        result["tcp_connected"] = True
        result["tls_established"] = True
        logger.info(f"SMTP_DIAGNOSTIC_TCP_TLS_OK | host={host} | port={port}")

        # Auth
        if username and password:
            await smtp.login(username, password)
            result["auth_successful"] = True
            logger.info(f"SMTP_DIAGNOSTIC_AUTH_OK | username={username[:4]}***")

        result["success"] = True
        logger.info("SMTP_DIAGNOSTIC_ALL_PASSED ✅")

        try:
            await smtp.quit()
        except Exception:
            pass

    except aiosmtplib.SMTPAuthenticationError as auth_err:
        result["failed_step"] = "AUTH"
        result["error_category"] = "AUTH_FAILURE"
        result["error_message"] = f"SMTP auth failed ({auth_err.code}): {auth_err.message}"
        logger.error(f"SMTP_DIAGNOSTIC_AUTH_FAIL | code={auth_err.code}")
    except aiosmtplib.SMTPServerDisconnected as disc_err:
        if result["tcp_connected"]:
            result["failed_step"] = "AUTH_OR_COMMAND"
            result["error_category"] = "SERVER_DISCONNECTED_UNEXPECTED_EOF"
            result["error_message"] = f"Server closed connection during transaction (Unexpected EOF): {disc_err}"
            logger.error(f"SMTP_DIAGNOSTIC_EOF_FAIL | error={disc_err}")
        else:
            result["failed_step"] = "TCP_CONNECT"
            result["error_category"] = "CONNECTION_DISCONNECTED"
            result["error_message"] = str(disc_err)
            logger.error(f"SMTP_DIAGNOSTIC_DISC_FAIL | error={disc_err}")
    except (aiosmtplib.SMTPConnectError, socket.gaierror, ConnectionRefusedError, ConnectionResetError) as conn_err:
        result["failed_step"] = "TCP_CONNECT"
        result["error_category"] = "CONNECTION_ERROR"
        result["error_message"] = str(conn_err)
        logger.error(f"SMTP_DIAGNOSTIC_CONN_FAIL | error={conn_err}")
    except asyncio.TimeoutError:
        result["failed_step"] = "TIMEOUT"
        result["error_category"] = "TIMEOUT"
        result["error_message"] = f"SMTP operation timed out after {timeout}s"
        logger.error(f"SMTP_DIAGNOSTIC_TIMEOUT | timeout={timeout}s")
    except Exception as exc:
        result["failed_step"] = "GENERAL"
        result["error_category"] = type(exc).__name__
        result["error_message"] = str(exc)
        logger.error(f"SMTP_DIAGNOSTIC_GENERAL_FAIL | error_type={type(exc).__name__} | error={exc}")
    finally:
        result["duration_ms"] = round((time.time() - start_time) * 1000, 2)
        if smtp is not None:
            try:
                await smtp.quit()
            except Exception:
                pass

    return result
