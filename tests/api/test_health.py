# tests/api/test_health.py

from tests.api.helpers import BrokenRedis


async def test_health(gw):
    response = await gw.client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_when_postgres_and_redis_are_up(gw):
    response = await gw.client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "postgres": "ok", "redis": "ok"}


async def test_ready_reports_a_redis_outage(gw):
    real_redis = gw.app.state.redis
    gw.app.state.redis = BrokenRedis()  # swap in a dead Redis for this one request
    try:
        response = await gw.client.get("/ready")
    finally:
        gw.app.state.redis = real_redis  # always put the real one back
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "postgres": "ok", "redis": "unavailable"}


async def test_every_response_has_a_unique_request_id(gw):
    first = await gw.client.get("/health")
    second = await gw.client.get("/health")
    assert first.headers["x-request-id"].startswith("req_")
    assert first.headers["x-request-id"] != second.headers["x-request-id"]


async def test_error_responses_have_a_request_id_too(gw):
    response = await gw.client.get("/v1/models")  # no key, so a 401
    assert response.status_code == 401
    assert response.headers["x-request-id"].startswith("req_")
