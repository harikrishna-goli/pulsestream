import asyncio
import datetime
import json
import uuid
from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.api.v1.health import EVENTS_INGESTED_TOTAL
from app.database import get_db
from app.middleware.auth import verify_api_key
from app.models.event import (
    EventModel,
    IdempotencyRecordModel,
    OutboxEventModel,
    WebhookEndpointModel,
    utc_now,
)
from app.schemas.event import EventCreate, EventResponse
from app.services.outbox_worker import notify_outbox_worker
from app.services.redis import get_redis_client

router = APIRouter(prefix="/events", tags=["Events"])

IDEMPOTENCY_TTL_SECONDS = 86400  # 24 hours


def _idem_redis_key(tenant_id: str, idempotency_key: str) -> str:
    return f"idem:{tenant_id}:{idempotency_key}"


async def _get_idempotency_response(
    tenant_id: str, idempotency_key: str, db: AsyncSession
) -> dict | None:
    """Check Redis first (fast), fall back to DB (source of truth), scoped per tenant."""
    redis = get_redis_client()
    cache_key = _idem_redis_key(tenant_id, idempotency_key)

    try:
        cached = await redis.get(cache_key)
        if cached:
            return json.loads(cached)
    except Exception:
        pass

    now = utc_now()
    stmt = select(IdempotencyRecordModel).where(
        IdempotencyRecordModel.tenant_id == tenant_id,
        IdempotencyRecordModel.key == idempotency_key,
    )
    res = await db.execute(stmt)
    record = res.scalar_one_or_none()
    if record:
        if record.expires_at > now:
            return json.loads(record.response_body)
        # Expired record (>24h): remove so key can be reused
        await db.execute(
            delete(IdempotencyRecordModel).where(
                IdempotencyRecordModel.tenant_id == tenant_id,
                IdempotencyRecordModel.key == idempotency_key,
            )
        )
        await db.commit()

    return None


@router.post("", response_model=EventResponse, status_code=status.HTTP_201_CREATED)
async def ingest_event(
    event_in: EventCreate,
    db: AsyncSession = Depends(get_db),
    tenant_id: str = Depends(verify_api_key),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    # 1. Fast-path Idempotency Check (Redis -> DB, 24hr window, per-tenant)
    if idempotency_key:
        cached_response = await _get_idempotency_response(tenant_id, idempotency_key, db)
        if cached_response:
            return cached_response

    # 2. Build Event + Outbox + Idempotency record in a SINGLE atomic transaction
    now = utc_now()
    event_id = f"evt_{uuid.uuid4().hex[:16]}"
    event_db = EventModel(
        id=event_id,
        tenant_id=tenant_id,
        event_type=event_in.event_type,
        payload=event_in.payload,
        status="ingested",
        created_at=now,
    )
    db.add(event_db)

    wh_stmt = select(WebhookEndpointModel).where(
        WebhookEndpointModel.tenant_id == tenant_id,
        WebhookEndpointModel.is_active == True,
    )
    wh_res = await db.execute(wh_stmt)
    webhooks = wh_res.scalars().all()
    for wh in webhooks:
        db.add(
            OutboxEventModel(
                id=f"out_{uuid.uuid4().hex[:16]}",
                event_id=event_id,
                tenant_id=tenant_id,
                destination_url=wh.target_url,
                payload={"event_id": event_id, "type": event_in.event_type, "data": event_in.payload},
                status="PENDING",
                attempt_count=0,
                next_retry_at=now,
                created_at=now,
            )
        )

    serialized_response: str | None = None
    if idempotency_key:
        response_data = EventResponse.model_validate(event_db).model_dump()
        serialized_response = json.dumps(response_data, default=str)
        db.add(
            IdempotencyRecordModel(
                tenant_id=tenant_id,
                key=idempotency_key,
                response_code=201,
                response_body=serialized_response,
                created_at=now,
                expires_at=now + datetime.timedelta(seconds=IDEMPOTENCY_TTL_SECONDS),
            )
        )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if idempotency_key:
            for _ in range(5):
                stmt = select(IdempotencyRecordModel).where(
                    IdempotencyRecordModel.tenant_id == tenant_id,
                    IdempotencyRecordModel.key == idempotency_key,
                )
                res = await db.execute(stmt)
                existing = res.scalar_one_or_none()
                if existing:
                    return json.loads(existing.response_body)
                await asyncio.sleep(0.01)
        raise

    # 3. Cache idempotency response in Redis (24h TTL) & wake outbox worker
    if idempotency_key and serialized_response:
        try:
            await get_redis_client().setex(
                _idem_redis_key(tenant_id, idempotency_key),
                IDEMPOTENCY_TTL_SECONDS,
                serialized_response,
            )
        except Exception:
            pass

    EVENTS_INGESTED_TOTAL.inc()
    if webhooks:
        notify_outbox_worker()

    return event_db


@router.get("", response_model=list[EventResponse])
async def list_events(
    db: AsyncSession = Depends(get_db),
    tenant_id: str = Depends(verify_api_key),
):
    stmt = select(EventModel).where(EventModel.tenant_id == tenant_id).order_by(EventModel.created_at.desc())
    res = await db.execute(stmt)
    return res.scalars().all()


@router.get("/{event_id}", response_model=EventResponse)
async def get_event(
    event_id: str,
    db: AsyncSession = Depends(get_db),
    tenant_id: str = Depends(verify_api_key),
):
    stmt = select(EventModel).where(EventModel.id == event_id, EventModel.tenant_id == tenant_id)
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event
