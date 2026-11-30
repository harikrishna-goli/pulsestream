"""
Durable Outbox Worker:
Polls OutboxEventModel for PENDING deliveries whose next_retry_at <= now,
dispatches them with HMAC-SHA256 signatures, applies exponential backoff + jitter
up to 5 attempts, and moves permanent failures to DeadLetterQueueModel.
"""

import asyncio
import datetime
import logging
import random
import uuid

from sqlalchemy import select

from app.api.v1.health import WEBHOOKS_DLQ_TOTAL
from app.database import AsyncSessionLocal
from app.models.event import (
    DeadLetterQueueModel,
    OutboxEventModel,
    WebhookEndpointModel,
    utc_now,
)
from app.services.webhook_dispatcher import (
    BASE_BACKOFF_SECONDS,
    MAX_RETRIES,
    send_webhook_once,
)

logger = logging.getLogger(__name__)

_wake_event: asyncio.Event | None = None


def notify_outbox_worker() -> None:
    """Wake the background outbox worker immediately after committing new outbox rows."""
    if _wake_event is not None:
        _wake_event.set()


async def process_outbox_batch(batch_size: int = 20) -> int:
    """Process due PENDING outbox events. Returns number of rows processed."""
    now = utc_now()
    processed = 0

    async with AsyncSessionLocal() as db:
        stmt = (
            select(OutboxEventModel)
            .where(
                OutboxEventModel.status == "PENDING",
                OutboxEventModel.next_retry_at <= now,
            )
            .order_by(OutboxEventModel.next_retry_at.asc())
            .limit(batch_size)
        )
        res = await db.execute(stmt)
        rows = res.scalars().all()
        if not rows:
            return 0

        for row in rows:
            row.status = "IN_FLIGHT"
        await db.commit()

        for row in rows:
            processed += 1
            wh_res = await db.execute(
                select(WebhookEndpointModel).where(
                    WebhookEndpointModel.tenant_id == row.tenant_id,
                    WebhookEndpointModel.target_url == row.destination_url,
                )
            )
            wh = wh_res.scalar_one_or_none()
            secret = wh.secret if wh else "whsec_default"

            ok, status_code, error_msg, retryable = await send_webhook_once(
                target_url=row.destination_url,
                secret=secret,
                payload=row.payload,
            )

            if ok:
                row.status = "DELIVERED"
            else:
                row.attempt_count += 1
                if retryable and row.attempt_count < MAX_RETRIES:
                    backoff = BASE_BACKOFF_SECONDS * (2 ** (row.attempt_count - 1))
                    jitter = random.uniform(0, backoff * 0.5)
                    row.status = "PENDING"
                    row.next_retry_at = utc_now() + datetime.timedelta(seconds=round(backoff + jitter, 3))
                else:
                    row.status = "FAILED"
                    db.add(
                        DeadLetterQueueModel(
                            id=f"dlq_{uuid.uuid4().hex[:16]}",
                            outbox_id=row.id,
                            event_id=row.event_id,
                            tenant_id=row.tenant_id,
                            destination_url=row.destination_url,
                            payload=row.payload,
                            failure_reason=error_msg,
                            last_response_code=status_code,
                        )
                    )
                    WEBHOOKS_DLQ_TOTAL.inc()

        await db.commit()

    return processed


async def run_outbox_worker(poll_interval_seconds: float = 2.0) -> None:
    """Long-running background loop started in FastAPI lifespan."""
    global _wake_event
    _wake_event = asyncio.Event()
    logger.info("Outbox worker started")
    try:
        while True:
            try:
                processed = await process_outbox_batch()
                if processed > 0:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Outbox worker error: %s", exc)

            _wake_event.clear()
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=poll_interval_seconds)
            except asyncio.TimeoutError:
                pass
    except asyncio.CancelledError:
        logger.info("Outbox worker stopped")
        raise
