"""
FR-4: Asynchronous Reliable Dispatching (HMAC-SHA256 over exact raw body bytes).
FR-5: Exponential Backoff (up to 5 attempts with randomized jitter) & Dead Letter Queue (DLQ).
SSRF Protection: Blocks private, loopback, link-local, and reserved webhook destinations.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import random
import socket
import uuid
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

from app.api.v1.health import WEBHOOKS_DELIVERED_TOTAL, WEBHOOKS_DLQ_TOTAL
from app.database import AsyncSessionLocal
from app.models.event import DeadLetterQueueModel

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 0.5


def serialize_payload(payload: Dict[str, Any]) -> bytes:
    """Serialize payload deterministically once so signature matches exact raw request bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def generate_hmac_signature(secret: str, payload: Dict[str, Any] | bytes) -> str:
    """Compute HMAC-SHA256 hex digest over raw bytes (or deterministically serialized payload)."""
    payload_bytes = payload if isinstance(payload, bytes) else serialize_payload(payload)
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()


def validate_webhook_url(target_url: str) -> None:
    """
    Validate webhook target URL against SSRF risks.
    Raises ValueError if the URL is invalid or resolves to a private/internal IP address.
    """
    parsed = urlparse(target_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Webhook URL must use http or https scheme")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Webhook URL must include a valid hostname")

    lowered = hostname.lower()
    if lowered in ("localhost", "ip6-localhost") or lowered.endswith((".local", ".internal")):
        raise ValueError("Webhook URL cannot target internal/localhost addresses")

    try:
        addr_infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve webhook hostname: {exc}") from exc

    for info in addr_infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Webhook URL resolves to blocked IP address: {ip_str}")


async def _move_to_dlq(
    event_id: str,
    tenant_id: str,
    target_url: str,
    payload: Dict[str, Any],
    failure_reason: str,
    last_response_code: Optional[int],
    outbox_id: Optional[str] = None,
) -> None:
    """Persist unrecoverable webhook delivery failure to DeadLetterQueueModel."""
    try:
        async with AsyncSessionLocal() as db:
            dlq_entry = DeadLetterQueueModel(
                id=f"dlq_{uuid.uuid4().hex[:16]}",
                outbox_id=outbox_id or f"out_{uuid.uuid4().hex[:16]}",
                event_id=event_id,
                tenant_id=tenant_id,
                destination_url=target_url,
                payload=payload,
                failure_reason=failure_reason,
                last_response_code=last_response_code,
            )
            db.add(dlq_entry)
            await db.commit()
            WEBHOOKS_DLQ_TOTAL.inc()
            logger.error(
                "Webhook moved to DLQ (event_id=%s, url=%s, code=%s, reason=%s)",
                event_id,
                target_url,
                last_response_code,
                failure_reason,
            )
    except Exception as exc:
        logger.exception("Failed to write webhook failure to DLQ: %s", exc)


async def send_webhook_once(
    target_url: str,
    secret: str,
    payload: Dict[str, Any],
) -> tuple[bool, Optional[int], str, bool]:
    """
    Send a single signed HTTP POST request.
    Returns (success, status_code, error_message, retryable).
    """
    try:
        validate_webhook_url(target_url)
    except ValueError as exc:
        return False, None, f"SSRF blocked: {exc}", False

    body_bytes = serialize_payload(payload)
    signature = generate_hmac_signature(secret, body_bytes)
    headers = {
        "Content-Type": "application/json",
        "X-PulseStream-Signature": f"sha256={signature}",
        "User-Agent": "PulseStream-Dispatcher/1.0",
    }

    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            resp = await client.post(target_url, content=body_bytes, headers=headers)
            if resp.is_success:
                WEBHOOKS_DELIVERED_TOTAL.inc()
                return True, resp.status_code, "", False
            retryable = resp.status_code >= 500
            return False, resp.status_code, f"HTTP {resp.status_code}: {resp.text[:200]}", retryable
        except Exception as exc:
            return False, None, f"{type(exc).__name__}: {exc}", True


async def dispatch_webhook(
    target_url: str,
    secret: str,
    payload: Dict[str, Any],
    event_id: str = "unknown",
    tenant_id: str = "unknown",
) -> bool:
    last_status_code: Optional[int] = None
    last_error: str = "Unknown error"

    for attempt in range(1, MAX_RETRIES + 1):
        ok, status_code, error_msg, retryable = await send_webhook_once(target_url, secret, payload)
        last_status_code = status_code
        last_error = error_msg

        if ok:
            logger.info(
                "Webhook delivered (event_id=%s, url=%s, attempt=%d/%d, status=%s)",
                event_id,
                target_url,
                attempt,
                MAX_RETRIES,
                status_code,
            )
            return True

        if not retryable:
            break

        if attempt < MAX_RETRIES:
            backoff = BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
            jitter = random.uniform(0, backoff * 0.5)
            delay = round(backoff + jitter, 3)
            logger.warning(
                "Webhook attempt %d/%d failed (event_id=%s, url=%s, error=%s). Retrying in %.3fs...",
                attempt,
                MAX_RETRIES,
                event_id,
                target_url,
                last_error,
                delay,
            )
            await asyncio.sleep(delay)

    await _move_to_dlq(
        event_id=event_id,
        tenant_id=tenant_id,
        target_url=target_url,
        payload=payload,
        failure_reason=last_error,
        last_response_code=last_status_code,
    )
    return False
