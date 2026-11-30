import datetime
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.database import get_db
from app.middleware.auth import verify_api_key
from app.models.event import DeadLetterQueueModel, OutboxEventModel, utc_now
from app.services.outbox_worker import notify_outbox_worker

router = APIRouter(prefix="/dlq", tags=["Dead Letter Queue"])


class DLQItemResponse(BaseModel):
    id: str
    outbox_id: str
    event_id: str
    tenant_id: str
    destination_url: str
    payload: Dict[str, Any]
    failure_reason: str
    last_response_code: Optional[int] = None
    failed_at: datetime.datetime

    model_config = ConfigDict(from_attributes=True)


class DLQReplayResponse(BaseModel):
    dlq_id: str
    outbox_id: str
    status: str
    message: str


@router.get("", response_model=List[DLQItemResponse])
async def list_dlq_items(
    db: AsyncSession = Depends(get_db),
    tenant_id: str = Depends(verify_api_key),
):
    """List failed webhook deliveries in the Dead Letter Queue for the authenticated tenant."""
    stmt = (
        select(DeadLetterQueueModel)
        .where(DeadLetterQueueModel.tenant_id == tenant_id)
        .order_by(DeadLetterQueueModel.failed_at.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@router.post("/{dlq_id}/replay", response_model=DLQReplayResponse, status_code=status.HTTP_202_ACCEPTED)
async def replay_dlq_item(
    dlq_id: str,
    db: AsyncSession = Depends(get_db),
    tenant_id: str = Depends(verify_api_key),
):
    """Re-queue a Dead Letter Queue item into the Outbox for fresh delivery."""
    stmt = select(DeadLetterQueueModel).where(
        DeadLetterQueueModel.id == dlq_id,
        DeadLetterQueueModel.tenant_id == tenant_id,
    )
    res = await db.execute(stmt)
    dlq_item = res.scalar_one_or_none()
    if not dlq_item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DLQ item not found")

    new_outbox_id = f"out_{uuid.uuid4().hex[:16]}"
    db.add(
        OutboxEventModel(
            id=new_outbox_id,
            event_id=dlq_item.event_id,
            tenant_id=tenant_id,
            destination_url=dlq_item.destination_url,
            payload=dlq_item.payload,
            status="PENDING",
            attempt_count=0,
            next_retry_at=utc_now(),
        )
    )
    await db.delete(dlq_item)
    await db.commit()
    notify_outbox_worker()

    return DLQReplayResponse(
        dlq_id=dlq_id,
        outbox_id=new_outbox_id,
        status="PENDING",
        message="DLQ item re-queued into Outbox for delivery",
    )
