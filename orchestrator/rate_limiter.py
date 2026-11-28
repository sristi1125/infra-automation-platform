"""
RATE LIMITER (token bucket)

Protects against a single device (or the orchestrator itself) being
overwhelmed by too many requests too quickly. Uses a "token bucket":
each device has a bucket that holds a maximum number of tokens, each
request costs 1 token, and the bucket refills gradually over time.

This allows short bursts (up to the bucket size) while still capping
the sustained average rate. Stored in Redis rather than in-memory so
the limit is shared correctly even if multiple orchestrator instances
or workers are running.

The refill-check-consume step runs as one Lua script, which Redis
executes atomically. Done as separate GET and SET calls, two processes
could both read "1 token left" and both be let through. The clock comes
from Redis (TIME), so callers with skewed clocks can't mint tokens.
"""

import os
from redis import Redis

redis_conn = Redis(
    host=os.environ.get("REDIS_HOST", "localhost"),
    port=int(os.environ.get("REDIS_PORT", 6379)),
    db=int(os.environ.get("REDIS_DB", 0)),
)

BUCKET_CAPACITY = 10       # max tokens (max burst size)
REFILL_RATE_PER_SEC = 2.0  # tokens added back per second

# KEYS[1] = bucket hash; ARGV[1] = capacity, ARGV[2] = refill rate/sec
_TAKE_TOKEN = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'last_refill')
local tokens = tonumber(bucket[1]) or capacity
local last_refill = tonumber(bucket[2]) or now

tokens = math.min(capacity, tokens + math.max(0, now - last_refill) * rate)

local allowed = 0
if tokens >= 1 then
    tokens = tokens - 1
    allowed = 1
end

redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'last_refill', tostring(now))
-- An idle bucket refills completely within capacity/rate seconds, after
-- which it's indistinguishable from a missing key, so let it expire.
redis.call('EXPIRE', KEYS[1], math.ceil(capacity / rate) + 1)
return allowed
"""

_take_token = redis_conn.register_script(_TAKE_TOKEN)


def allow_request(device_id):
    """Returns True if this request is allowed (and consumes a token),
    False if the device is being rate limited right now."""
    return bool(_take_token(
        keys=[f"rate_limit_bucket:{device_id}"],
        args=[BUCKET_CAPACITY, REFILL_RATE_PER_SEC],
    ))
