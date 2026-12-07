"""Regression tests for the production IndexError in sliding_window_allow.

The deployed app 500'd every request because `results[2]` assumed the Redis
pipeline always returns a 4-element list.  Rate limiting must be fail-open:
any pipeline error / short result must ALLOW the request, never crash.
"""

import pytest

import app.core.rate_limit as rl
from app.core.rate_limit import sliding_window_allow


class _ShortListPipeline:
    """Pipeline double whose execute() returns a short list (the prod bug)."""

    def zremrangebyscore(self, *a, **k):
        return self

    def zadd(self, *a, **k):
        return self

    def zcard(self, *a, **k):
        return self

    def expire(self, *a, **k):
        return self

    async def execute(self):
        return [1, True]  # only 2 items -> results[2] would IndexError


class _ShortListClient:
    def pipeline(self):
        return _ShortListPipeline()

    async def zcard(self, key):
        return 1  # fallback path returns a count


class _ExplodingPipeline:
    def zremrangebyscore(self, *a, **k):
        return self

    def zadd(self, *a, **k):
        return self

    def zcard(self, *a, **k):
        return self

    def expire(self, *a, **k):
        return self

    async def execute(self):
        raise rl.redis.exceptions.ConnectionError("redis down")


class _ExplodingClient:
    def pipeline(self):
        return _ExplodingPipeline()

    async def zcard(self, key):
        raise rl.redis.exceptions.ConnectionError("redis down")


class _NonePipeline:
    def zremrangebyscore(self, *a, **k):
        return self

    def zadd(self, *a, **k):
        return self

    def zcard(self, *a, **k):
        return self

    def expire(self, *a, **k):
        return self

    async def execute(self):
        return None  # some drivers return None on EXEC abort


class _NoneClient:
    def pipeline(self):
        return _NonePipeline()

    async def zcard(self, key):
        return None


@pytest.fixture(autouse=True)
def _restore_client():
    original = rl.redis_client
    yield
    rl.redis_client = original


@pytest.mark.asyncio
async def test_short_pipeline_result_fails_open():
    rl.redis_client = _ShortListClient()
    # Must not raise IndexError; must allow.
    assert await sliding_window_allow("rl:test", 5, 60) is True


@pytest.mark.asyncio
async def test_pipeline_exception_fails_open():
    rl.redis_client = _ExplodingClient()
    assert await sliding_window_allow("rl:test", 5, 60) is True


@pytest.mark.asyncio
async def test_none_pipeline_result_fails_open():
    rl.redis_client = _NoneClient()
    assert await sliding_window_allow("rl:test", 5, 60) is True


@pytest.mark.asyncio
async def test_no_redis_client_fails_open():
    rl.redis_client = None
    assert await sliding_window_allow("rl:test", 5, 60) is True


@pytest.mark.asyncio
async def test_real_limit_still_enforced():
    """With a well-behaved client, the limit is still enforced."""
    import fakeredis.aioredis as fakeredis

    client = fakeredis.FakeRedis(decode_responses=True)
    rl.redis_client = client
    key = "rl:test:enforce"
    # limit 2: first two allowed, third blocked
    assert await sliding_window_allow(key, 2, 60) is True
    assert await sliding_window_allow(key, 2, 60) is True
    assert await sliding_window_allow(key, 2, 60) is False


@pytest.mark.asyncio
async def test_middleware_never_500s_on_bad_redis():
    """End-to-end: with a broken redis client, a request through the middleware
    must not raise — it should reach the app (health endpoint returns 200)."""
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    rl.redis_client = _ExplodingClient()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/health")
    # /health skips rate limiting, but use a normal path too via internal lookup
    # (service key guard will 401/503 — importantly NOT 500 from middleware).
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post(
            "/api/v1/internal/whatsapp/identity/lookup",
            json={"wa_id": "234"},
            headers={"X-Service-Key": "whatever"},
        )
    assert resp.status_code != 500
