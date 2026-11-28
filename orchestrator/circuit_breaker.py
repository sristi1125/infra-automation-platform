"""
CIRCUIT BREAKER (shared across processes, stored in Redis)

Protects against wasting time/resources hammering a device that's
completely down, instead of just flaky. Has three states:

  CLOSED    - normal operation, requests go through
  OPEN      - too many consecutive failures; fail fast without even trying
  HALF_OPEN - cooldown has passed; let exactly ONE probe request through.
              If it succeeds the circuit closes, if it fails it re-opens.

State lives in Redis, not process memory, so the API and every worker
share one view of which devices are down. If a worker learns a device
is dead, the API stops sending it commands too.

Each operation is a single Lua script, which Redis runs atomically:
two processes can't both read "4 failures", both write "5", and lose a
count, and two processes can't both claim the half-open probe. Scripts
read the clock from Redis (TIME) rather than the caller, so machines
with skewed clocks still agree on when a cooldown has ended.
"""

import os
from redis import Redis

redis_conn = Redis(
    host=os.environ.get("REDIS_HOST", "localhost"),
    port=int(os.environ.get("REDIS_PORT", 6379)),
    db=int(os.environ.get("REDIS_DB", 0)),
)

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"

# Breaker records are housekeeping, not history: expire them so devices
# that disappear don't leave keys behind forever.
STATE_TTL_SECONDS = 24 * 60 * 60

# KEYS[1] = state hash, KEYS[2] = probe lock
# ARGV[1] = cooldown seconds, ARGV[2] = probe lock TTL seconds
_ALLOW = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'

if state == 'closed' then
    return 1
end

if state == 'open' then
    local opened_at = tonumber(redis.call('HGET', KEYS[1], 'opened_at'))
    if now - opened_at < tonumber(ARGV[1]) then
        return 0
    end
    redis.call('HSET', KEYS[1], 'state', 'half_open')
end

-- half_open: only whoever claims the probe lock gets through. The lock
-- expires, so a probe whose process died doesn't wedge the breaker.
if redis.call('SET', KEYS[2], '1', 'NX', 'EX', tonumber(ARGV[2])) then
    return 1
end
return 0
"""

# KEYS[1] = state hash, KEYS[2] = probe lock
# ARGV[1] = failure threshold, ARGV[2] = state TTL seconds
_RECORD_FAILURE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
local failures = redis.call('HINCRBY', KEYS[1], 'failure_count', 1)

-- Only a transition INTO open starts the cooldown clock. A slow request
-- that began before the circuit opened and fails afterwards must not
-- keep pushing the cooldown back.
local opened = 0
if state == 'half_open' or (state == 'closed' and failures >= tonumber(ARGV[1])) then
    redis.call('HSET', KEYS[1], 'state', 'open', 'opened_at', tostring(now))
    redis.call('DEL', KEYS[2])
    opened = 1
end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
return opened
"""


class CircuitBreaker:
    def __init__(self, redis_client, failure_threshold=5, cooldown_seconds=30, probe_timeout_seconds=30):
        self.redis = redis_client
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        # How long a half-open probe may take before another caller is
        # allowed to try. Should exceed one full request with retries.
        self.probe_timeout_seconds = probe_timeout_seconds
        self._allow = redis_client.register_script(_ALLOW)
        self._record_failure = redis_client.register_script(_RECORD_FAILURE)

    @staticmethod
    def _keys(device_id):
        return [f"circuit:{device_id}", f"circuit:{device_id}:probe"]

    def allow_request(self, device_id):
        """Call before making a request. Returns True if the request
        should proceed, False if the circuit is open (or another caller
        already holds the half-open probe) and we should fail fast."""
        return bool(self._allow(
            keys=self._keys(device_id),
            args=[self.cooldown_seconds, self.probe_timeout_seconds],
        ))

    def record_success(self, device_id):
        """The device answered: it's reachable, so reset to CLOSED."""
        self.redis.delete(*self._keys(device_id))

    def record_failure(self, device_id):
        """The device was unreachable, timed out, or returned a server
        error. Opens the circuit after enough consecutive failures, or
        immediately if this was the half-open probe. Returns True if this
        failure is what opened the circuit."""
        return bool(self._record_failure(
            keys=self._keys(device_id),
            args=[self.failure_threshold, STATE_TTL_SECONDS],
        ))

    def get_status(self, device_id):
        raw = self.redis.hgetall(self._keys(device_id)[0])
        opened_at = raw.get(b"opened_at")
        return {
            "state": raw.get(b"state", CLOSED.encode()).decode(),
            "failure_count": int(raw.get(b"failure_count", 0)),
            "opened_at": float(opened_at) if opened_at else None,
        }


    def get_states(self, device_ids):
        """{device_id: state} for many devices in one Redis round trip."""
        pipe = self.redis.pipeline(transaction=False)
        for device_id in device_ids:
            pipe.hget(self._keys(device_id)[0], "state")
        return {
            device_id: (state.decode() if state else CLOSED)
            for device_id, state in zip(device_ids, pipe.execute())
        }

    def all_states(self):
        """{device_id: state} for every device with breaker state recorded.
        Devices never seen failing have no record and are closed."""
        states = {}
        for key in self.redis.scan_iter(match="circuit:*", count=500):
            key = key.decode()
            if key.endswith(":probe"):
                continue
            device_id = key[len("circuit:"):]
            states[device_id] = self.get_status(device_id)["state"]
        return states


# One shared instance, used across the orchestrator. Settings come from
# the environment so they can be tuned per deployment.
circuit_breaker = CircuitBreaker(
    redis_conn,
    failure_threshold=int(os.environ.get("CIRCUIT_FAILURE_THRESHOLD", 5)),
    cooldown_seconds=float(os.environ.get("CIRCUIT_COOLDOWN_SECONDS", 30)),
)
