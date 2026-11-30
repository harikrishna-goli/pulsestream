import logging
import time
from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import settings
from app.services.redis import get_redis_client

logger = logging.getLogger(__name__)

TOKEN_BUCKET_LUA_SCRIPT = """
-- KEYS[1]: Rate limit key, e.g. "ratelimit:ip:1.2.3.4"
-- ARGV[1]: Capacity (e.g. 60)
-- ARGV[2]: Refill rate per second (e.g. 1.0)
-- ARGV[3]: Current timestamp in seconds (float)
-- ARGV[4]: Cost per request (default 1)

local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])

local data = redis.call("HMGET", key, "tokens", "last_updated")
local tokens = tonumber(data[1])
local last_updated = tonumber(data[2])

if not tokens then
    tokens = capacity
    last_updated = now
else
    local delta = math.max(0, now - last_updated)
    tokens = math.min(capacity, tokens + delta * refill_rate)
    last_updated = now
end

if tokens >= cost then
    tokens = tokens - cost
    redis.call("HMSET", key, "tokens", tokens, "last_updated", last_updated)
    redis.call("EXPIRE", key, math.ceil(capacity / refill_rate) * 2)
    return {1, math.floor(tokens), 0} -- {Allowed=1, Remaining, RetryAfter=0}
else
    local needed = cost - tokens
    local retry_after = math.ceil(needed / refill_rate)
    redis.call("HMSET", key, "tokens", tokens, "last_updated", last_updated)
    return {0, math.floor(tokens), retry_after} -- {Allowed=0, Remaining, RetryAfter}
end
"""


async def evluate_rate_limit(
    redis_client,
    identifier: str,
    limit: int = 60,
    window_seconds: int = 60,
    cost: int = 1,
) -> tuple[bool, int, int]:
    """
    Evaluate the rate limit for a given identifier using Redis Lua script (EVALSHA).
    Returns (allowed, remaining, retry_after).
    """
    key = f"ratelimit:{identifier}"
    refill_rate = limit / window_seconds
    now = time.time()

    lua_runner = redis_client.register_script(TOKEN_BUCKET_LUA_SCRIPT)

    try:
        result = await lua_runner(keys=[key], args=[limit, refill_rate, now, cost])
        allowed, remaining, retry_after = bool(result[0]), int(result[1]), int(result[2])
        return allowed, remaining, retry_after

    except Exception as e:
        logger.warning(f"Redis error while evaluating rate limit for {key}: {e}")

        if settings.RATE_LIMIT_FAIL_OPEN:
            return True, limit, 0
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Rate limiting service unavailable. Request rejected due to Redis error.",
        )


class RedisTokenBucketRateLimiter(BaseHTTPMiddleware):
    def __init__(self, app, rate_limit: int = 60, window_seconds: int = 60):
        super().__init__(app)
        self.rate_limit = rate_limit
        self.window_seconds = window_seconds

    async def dispatch(self, request: Request, call_next):
        if request.url.path in ["/healthz", "/readyz", "/metrics", "/docs", "/openapi.json"]:
            return await call_next(request)

        # Always rate-limit by client IP so unauthenticated/random X-API-Key floods cannot bypass limits.
        client_ip = request.client.host if request.client else "unknown"
        identifier = f"ip:{client_ip}"

        redis_client = get_redis_client()
        allowed, remaining, retry_after = await evluate_rate_limit(
            redis_client,
            identifier=identifier,
            limit=self.rate_limit,
            window_seconds=self.window_seconds,
        )

        if not allowed:
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={"detail": f"Rate limit exceeded. Try again in {retry_after} seconds."},
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(self.rate_limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(self.rate_limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Retry-After"] = str(retry_after)
        return response
