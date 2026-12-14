"""Atomic Redis fixed-window rate limiter with fail-closed policy."""

import time

from redis.asyncio import Redis
from redis.exceptions import RedisError

from gatex.core.exceptions import RateLimitExceededError, ServiceUnavailableError

# Atomic fixed-window Lua script:
# KEYS[1] = quota key, ARGV[1] = window seconds
# Returns {current_count, ttl_seconds}
_FIXED_WINDOW_LUA = """
local current = redis.call("INCR", KEYS[1])
if current == 1 then
    redis.call("EXPIRE", KEYS[1], tonumber(ARGV[1]))
end
local ttl = redis.call("TTL", KEYS[1])
return {current, ttl}
"""


class RedisFixedWindowLimiter:
    """Enforces per-key, per-route fixed-window quotas atomically in Redis."""

    def __init__(self, redis_client: Redis | None, window_seconds: int = 60) -> None:
        self._redis = redis_client
        self._window_seconds = window_seconds

    def set_client(self, redis_client: Redis | None) -> None:
        self._redis = redis_client

    async def check_and_increment(
        self,
        key_id: str,
        route_id: str,
        limit: int,
    ) -> tuple[int, int]:
        """Increment quota counter and return (remaining, reset_seconds).

        Raises:
            ServiceUnavailableError: If Redis is unavailable (fail-closed policy).
            RateLimitExceededError: If quota is exhausted.
        """
        if self._redis is None:
            raise ServiceUnavailableError("Rate limiter backend unavailable")

        window_bucket = int(time.time() // self._window_seconds)
        redis_key = f"gatex:rl:{route_id}:{key_id}:{window_bucket}"

        try:
            result = await self._redis.eval(
                _FIXED_WINDOW_LUA,
                1,
                redis_key,
                str(self._window_seconds),
            )
            current = int(result[0])
            ttl = max(1, int(result[1]))
        except RedisError as exc:
            raise ServiceUnavailableError(
                "Rate limiter backend unavailable"
            ) from exc

        if current > limit:
            raise RateLimitExceededError(retry_after=ttl)

        remaining = max(0, limit - current)
        return remaining, ttl

