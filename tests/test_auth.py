import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app


@pytest.mark.asyncio
async def test_register_tenant_and_prevent_duplicate_409():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res1 = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_unique_1"})
        assert res1.status_code == 201
        assert res1.json()["api_token"].startswith("ps_alive_")

        res2 = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_unique_1"})
        assert res2.status_code == 409


@pytest.mark.asyncio
async def test_create_api_key_requires_auth_and_tenant_match():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # Unauthenticated -> 401
        unauth = await ac.post("/api/v1/api-keys/", json={"tenant_id": "tenant_alpha", "name": "Key"})
        assert unauth.status_code == 401

        # Bootstrap tenant_alpha
        reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_alpha"})
        assert reg.status_code == 201
        alpha_token = reg.json()["api_token"]

        # Creating key for another tenant -> 403
        cross = await ac.post(
            "/api/v1/api-keys/",
            json={"tenant_id": "tenant_victim", "name": "Stolen Key"},
            headers={"X-API-Key": alpha_token},
        )
        assert cross.status_code == 403

        # Creating additional key for own tenant -> 201
        ok = await ac.post(
            "/api/v1/api-keys/",
            json={"tenant_id": "tenant_alpha", "name": "Ingestion Key 2"},
            headers={"X-API-Key": alpha_token},
        )
        assert ok.status_code == 201
        data = ok.json()
        assert data["tenant_id"] == "tenant_alpha"
        assert len(data["raw_key"]) >= 32
        assert data["key_prefix"].endswith("...")
        assert "key_" in data["id"]


@pytest.mark.asyncio
async def test_access_without_key_rejected():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        event_payload = {
            "tenant_id": "tenant_alpha",
            "event_type": "order.created",
            "payload": {"price": 100},
        }
        res = await ac.post("/api/v1/events", json=event_payload)
        assert res.status_code == 401
        assert res.json()["detail"] == "API Key missing"


@pytest.mark.asyncio
async def test_access_with_invalid_key_rejected():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        headers = {"X-API-Key": "fake_random_secret_string"}
        res = await ac.post(
            "/api/v1/events",
            json={"tenant_id": "tenant_alpha", "event_type": "test", "payload": {}},
            headers=headers,
        )
        assert res.status_code == 401
        assert res.json()["detail"] == "Invalid API Key"


@pytest.mark.asyncio
async def test_access_with_valid_key_accepted():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_beta"})
        assert reg.status_code == 201
        raw_key = reg.json()["api_token"]

        headers = {"X-API-Key": raw_key}
        res = await ac.post(
            "/api/v1/events",
            json={"tenant_id": "tenant_beta", "event_type": "payment.received", "payload": {"amount": 50}},
            headers=headers,
        )
        assert res.status_code == 201
        assert res.json()["tenant_id"] == "tenant_beta"


@pytest.mark.asyncio
async def test_revoke_key_immediately_cuts_access():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_gamma"})
        assert reg.status_code == 201
        initial_token = reg.json()["api_token"]

        create_res = await ac.post(
            "/api/v1/api-keys/",
            json={"tenant_id": "tenant_gamma", "name": "Temp Key"},
            headers={"X-API-Key": initial_token},
        )
        data = create_res.json()
        key_id = data["id"]
        raw_key = data["raw_key"]
        headers = {"X-API-Key": raw_key}

        del_res = await ac.delete(f"/api/v1/api-keys/{key_id}", headers=headers)
        assert del_res.status_code == 200
        assert del_res.json()["is_active"] is False

        subsequent_res = await ac.post(
            "/api/v1/events",
            json={"tenant_id": "tenant_gamma", "event_type": "test", "payload": {}},
            headers=headers,
        )
        assert subsequent_res.status_code == 401
        assert subsequent_res.json()["detail"] == "Invalid API Key"


@pytest.mark.asyncio
async def test_cross_tenant_revocation_prevented():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        t1_reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_one"})
        t1_token = t1_reg.json()["api_token"]
        t1_key_res = await ac.post(
            "/api/v1/api-keys/",
            json={"tenant_id": "tenant_one", "name": "T1 Key"},
            headers={"X-API-Key": t1_token},
        )
        t1_key_id = t1_key_res.json()["id"]

        t2_reg = await ac.post("/api/v1/users/register", json={"tenant_id": "tenant_two"})
        t2_raw_key = t2_reg.json()["api_token"]

        attack_res = await ac.delete(
            f"/api/v1/api-keys/{t1_key_id}",
            headers={"X-API-Key": t2_raw_key},
        )
        assert attack_res.status_code == 404
