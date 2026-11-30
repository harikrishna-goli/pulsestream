import asyncio
import datetime
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.main import app
from app.models.event import (
    DeadLetterQueueModel,
    EventModel,
    IdempotencyRecordModel,
    OutboxEventModel,
)
from app.services.outbox_worker import process_outbox_batch


@pytest.mark.asyncio
async def test_users_register_me_and_delete():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_usr_1"})
        assert reg.status_code == 201
        token = reg.json()["api_token"]
        assert token.startswith("ps_alive_")

        me = await ac.get("/api/v1/users/me", headers={"X-API-Key": token})
        assert me.status_code == 200
        assert me.json()["tenant_id"] == "tenant_usr_1"

        del_missing = await ac.delete("/api/v1/users/delete")
        assert del_missing.status_code == 401

        del_unknown = await ac.delete("/api/v1/users/delete", headers={"X-API-Key": "ps_alive_unknown"})
        assert del_unknown.status_code == 404

        del_ok = await ac.delete("/api/v1/users/delete", headers={"X-API-Key": token})
        assert del_ok.status_code == 202
        assert del_ok.json()["is_active"] is False

        me_after = await ac.get("/api/v1/users/me", headers={"X-API-Key": token})
        assert me_after.status_code == 401


@pytest.mark.asyncio
async def test_list_api_keys_and_webhooks_crud_and_ssrf():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_wh_1"})
        assert reg.status_code == 201
        headers = {"X-API-Key": reg.json()["api_token"]}

        list_keys = await ac.get("/api/v1/api-keys/", headers=headers)
        assert list_keys.status_code == 200
        assert len(list_keys.json()) >= 1
        assert "raw_key" not in list_keys.json()[0]

        # SSRF blocked on registration -> 400
        ssrf_res = await ac.post(
            "/api/v1/webhooks",
            json={"tenant_id": "tenant_wh_1", "target_url": "http://127.0.0.1:8000/steal", "secret": "s1"},
            headers=headers,
        )
        assert ssrf_res.status_code == 400

        with patch("app.api.v1.webhooks.validate_webhook_url"):
            wh_payload = {"tenant_id": "tenant_wh_1", "target_url": "https://example.com/hook1", "secret": "s1"}
            wh1 = await ac.post("/api/v1/webhooks", json=wh_payload, headers=headers)
            assert wh1.status_code == 201

            wh_dup = await ac.post("/api/v1/webhooks", json=wh_payload, headers=headers)
            assert wh_dup.status_code == 400

        wh_list = await ac.get("/api/v1/webhooks", headers=headers)
        assert wh_list.status_code == 200
        assert any(w["target_url"] == "https://example.com/hook1" for w in wh_list.json())


@pytest.mark.asyncio
async def test_cross_tenant_event_isolation_and_per_tenant_idempotency():
    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.setex = AsyncMock()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        t1 = (await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_iso_1"})).json()["api_token"]
        t2 = (await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_iso_2"})).json()["api_token"]

        with patch("app.api.v1.events.get_redis_client", return_value=fake_redis):
            r1 = await ac.post(
                "/api/v1/events",
                json={"tenant_id": "tenant_iso_1", "event_type": "order.paid", "payload": {"who": "t1"}},
                headers={"X-API-Key": t1, "Idempotency-Key": "shared-idem-key"},
            )
            assert r1.status_code == 201

            # Second tenant using the SAME Idempotency-Key gets its OWN event, not t1's data
            r2 = await ac.post(
                "/api/v1/events",
                json={"tenant_id": "tenant_iso_2", "event_type": "order.paid", "payload": {"who": "t2"}},
                headers={"X-API-Key": t2, "Idempotency-Key": "shared-idem-key"},
            )
            assert r2.status_code == 201
            assert r2.json()["id"] != r1.json()["id"]
            assert r2.json()["tenant_id"] == "tenant_iso_2"

            # Cross-tenant GET /events/{id} must return 404
            stolen = await ac.get(f"/api/v1/events/{r1.json()['id']}", headers={"X-API-Key": t2})
            assert stolen.status_code == 404


@pytest.mark.asyncio
async def test_concurrent_idempotency_is_atomic():
    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.setex = AsyncMock()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        token = (await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_conc_1"})).json()["api_token"]
        headers = {"X-API-Key": token, "Idempotency-Key": "concurrent-key-1"}
        payload = {"tenant_id": "tenant_conc_1", "event_type": "order.paid", "payload": {"n": 1}}

        with patch("app.api.v1.events.get_redis_client", return_value=fake_redis):
            responses = await asyncio.gather(
                *[ac.post("/api/v1/events", json=payload, headers=headers) for _ in range(10)]
            )

        assert all(r.status_code == 201 for r in responses)
        ids = {r.json()["id"] for r in responses}
        assert len(ids) == 1

    async with AsyncSessionLocal() as db:
        res = await db.execute(select(EventModel).where(EventModel.tenant_id == "tenant_conc_1"))
        assert len(res.scalars().all()) == 1


@pytest.mark.asyncio
async def test_outbox_worker_and_dlq_replay():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        token = (await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_outbox_1"})).json()["api_token"]
        headers = {"X-API-Key": token}

        # Seed parent EventModel + DLQ item for tenant_outbox_1 (Postgres enforces FK on outbox_events.event_id)
        dlq_id = f"dlq_{uuid.uuid4().hex[:12]}"
        async with AsyncSessionLocal() as db:
            db.add(
                EventModel(
                    id="evt_old",
                    tenant_id="tenant_outbox_1",
                    event_type="order.paid",
                    payload={"event_id": "evt_old"},
                    status="ingested",
                )
            )
            db.add(
                DeadLetterQueueModel(
                    id=dlq_id,
                    outbox_id="out_old",
                    event_id="evt_old",
                    tenant_id="tenant_outbox_1",
                    destination_url="https://example.com/hook",
                    payload={"event_id": "evt_old"},
                    failure_reason="HTTP 500",
                    last_response_code=500,
                )
            )
            await db.commit()

        dlq_list = await ac.get("/api/v1/dlq", headers=headers)
        assert dlq_list.status_code == 200
        assert any(d["id"] == dlq_id for d in dlq_list.json())

        replay = await ac.post(f"/api/v1/dlq/{dlq_id}/replay", headers=headers)
        assert replay.status_code == 202
        outbox_id = replay.json()["outbox_id"]

        with patch("app.services.outbox_worker.send_webhook_once", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = (True, 200, "", False)
            processed = await process_outbox_batch()
            assert processed >= 1

        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(select(OutboxEventModel).where(OutboxEventModel.id == outbox_id))
            ).scalar_one()
            assert row.status == "DELIVERED"


@pytest.mark.asyncio
async def test_health_readyz_and_metrics():
    fake_redis = MagicMock()
    fake_redis.ping = AsyncMock(return_value=True)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        with patch("app.api.v1.health.get_redis_client", return_value=fake_redis):
            ready = await ac.get("/readyz")
            assert ready.status_code == 200
            assert ready.json()["database"] == "connected"
            assert ready.json()["redis"] == "connected"

        metrics = await ac.get("/metrics")
        assert metrics.status_code == 200
        assert "pulsestream_events_ingested_total" in metrics.text

        broken_engine = MagicMock()
        broken_engine.connect.side_effect = RuntimeError("db down")
        with patch("app.api.v1.health.engine", broken_engine):
            unready = await ac.get("/readyz")
            assert unready.status_code == 503
            assert unready.json()["status"] == "not_ready"
