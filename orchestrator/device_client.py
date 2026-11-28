"""
DEVICE ABSTRACTION LAYER

This is the key piece that makes the orchestrator "swappable" - it defines
a standard way to talk to a device (get_status, set_power, reset,
upgrade_firmware) without the rest of the orchestrator needing to know
HOW that device is actually reached.

Right now we only have one implementation: SimulatorDeviceClient, which
talks to fake_server.py over HTTP. Later, we could add a
RealArubaSwitchClient or RealPduClient that talks to actual hardware
using whatever protocol it needs (SSH, SNMP, a vendor API, etc) - and the
orchestrator's logic wouldn't need to change at all, because it only ever
talks to the abstract "DeviceClient" interface.

Every request goes through, in order: a rate limiter (protects against
too many requests too quickly), a circuit breaker (fails fast if a
device has been consistently failing), then the actual HTTP call with
retries. Status reads are also cached briefly in Redis.

Only signs of an unhealthy device - unreachable, timed out, a 5xx, or a
429 asking us to back off (its Retry-After is honored) - are retried and
count toward opening the circuit. A 4xx
means the device answered but rejected the request, so it's raised
immediately and counts as the device being reachable.
"""

from abc import ABC, abstractmethod
import logging
import requests
import time
import metrics
from circuit_breaker import circuit_breaker
from cache import get_cached_status, set_cached_status, invalidate_status
from rate_limiter import allow_request as rate_limiter_allow

log = logging.getLogger(__name__)


class DeviceClient(ABC):
    """Abstract interface every device client must implement."""

    @abstractmethod
    def get_status(self, device_id: str, use_cache: bool = True) -> dict:
        ...

    @abstractmethod
    def set_power(self, device_id: str, power: str) -> dict:
        ...

    @abstractmethod
    def reset(self, device_id: str) -> dict:
        ...

    @abstractmethod
    def upgrade_firmware(self, device_id: str, target_version: str) -> dict:
        ...

    @abstractmethod
    def list_devices(self) -> list:
        ...


class DeviceClientError(Exception):
    """Raised when a device call fails (unreachable, bad response, etc)."""
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class CircuitOpenError(DeviceClientError):
    """Raised when the circuit breaker is open for a device - we're
    deliberately not even attempting the request."""
    def __init__(self, device_id):
        super().__init__(f"circuit open for device '{device_id}' - too many recent failures", status_code=503)


class RateLimitedError(DeviceClientError):
    """Raised when a device's rate limit has been exceeded."""
    def __init__(self, device_id):
        super().__init__(f"rate limit exceeded for device '{device_id}' - slow down", status_code=429)


MAX_RETRY_AFTER_SECONDS = 5.0


def _retry_after_seconds(resp):
    """Seconds from a Retry-After header (numeric form), capped so a
    misbehaving device can't stall a worker. None if absent or invalid."""
    try:
        return min(max(float(resp.headers.get("Retry-After", "")), 0.0), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return None


def _error_detail(resp):
    try:
        return resp.json().get("error", resp.text)
    except ValueError:
        return resp.text


class SimulatorDeviceClient(DeviceClient):
    """Talks to fake_server.py over HTTP. This stands in for a real
    device driver until real hardware is available."""

    def __init__(self, base_url: str = "http://localhost:5001", timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, device_id: str = None, max_retries: int = 3, **kwargs) -> dict:
        # Fleet-wide calls (list_devices) aren't tied to one device.
        label = device_id or "_fleet"

        if device_id and not rate_limiter_allow(device_id):
            metrics.inc("device_calls_blocked_total", {"device": label, "reason": "rate_limited"})
            log.warning("device call rate limited", extra={"device_id": device_id, "path": path})
            raise RateLimitedError(device_id)

        # If this call is tied to a specific device, check the circuit
        # breaker before even attempting anything.
        if device_id and not circuit_breaker.allow_request(device_id):
            metrics.inc("device_calls_blocked_total", {"device": label, "reason": "circuit_open"})
            log.warning("device call refused: circuit open", extra={"device_id": device_id, "path": path})
            raise CircuitOpenError(device_id)

        url = f"{self.base_url}{path}"
        last_error = None

        for attempt in range(max_retries + 1):
            resp = None
            with metrics.timer() as t:
                try:
                    resp = requests.request(method, url, timeout=self.timeout, **kwargs)
                except requests.exceptions.ConnectionError as e:
                    last_error = DeviceClientError(f"could not reach device simulator at {url}: {e}")
                except requests.exceptions.Timeout:
                    last_error = DeviceClientError(f"device simulator timed out: {url}")

            # A 404 means there's no such device; don't create a metric
            # series for every mistyped id.
            series = "_unknown" if resp is not None and resp.status_code == 404 else label
            metrics.observe("device_request_duration_seconds", t.seconds, {"device": series})

            retry_after, throttled = None, False
            if resp is not None:
                if resp.status_code == 429:
                    # The device is up but asking us to back off. Retry,
                    # waiting as long as it asks (within reason). If it
                    # keeps refusing, that counts against its health like
                    # any other failure, so the breaker gives it room.
                    last_error = DeviceClientError(_error_detail(resp), status_code=429)
                    retry_after, throttled = _retry_after_seconds(resp), True
                    metrics.inc("device_requests_total", {"device": series, "outcome": "throttled"})
                elif resp.status_code >= 500:
                    # The device is struggling: worth retrying, and it
                    # counts against the device's health.
                    last_error = DeviceClientError(_error_detail(resp), status_code=resp.status_code)
                elif resp.status_code >= 400:
                    # The device answered and rejected the request (bad
                    # input, unknown device, upgrade already running).
                    # That's a problem with the request, not the device:
                    # retrying won't help, and it mustn't trip the
                    # breaker, or a few bad requests would mark a healthy
                    # device as down. It does prove the device is
                    # reachable, so it counts as a success.
                    metrics.inc("device_requests_total", {"device": series, "outcome": "rejected"})
                    if device_id:
                        circuit_breaker.record_success(device_id)
                    raise DeviceClientError(_error_detail(resp), status_code=resp.status_code)
                else:
                    metrics.inc("device_requests_total", {"device": series, "outcome": "ok"})
                    if device_id:
                        circuit_breaker.record_success(device_id)
                    return resp.json()

            if not throttled:
                metrics.inc("device_requests_total", {"device": series, "outcome": "error"})
            if attempt < max_retries:
                wait_time = retry_after if retry_after is not None else 0.5 * (2 ** attempt)
                metrics.inc("device_retries_total", {"device": label})
                log.warning(
                    "device call failed; retrying",
                    extra={"device_id": device_id, "path": path, "attempt": attempt + 1,
                           "retry_in_s": wait_time, "error": str(last_error)},
                )
                time.sleep(wait_time)

        log.error(
            "device call failed after retries",
            extra={"device_id": device_id, "path": path, "attempts": max_retries + 1, "error": str(last_error)},
        )
        if device_id and circuit_breaker.record_failure(device_id):
            metrics.inc("circuit_opened_total", {"device": label})
            log.error("circuit opened: pausing calls to device", extra={"device_id": device_id})
        raise last_error

    def list_devices(self) -> list:
        return self._request("GET", "/devices")

    def get_status(self, device_id: str, use_cache: bool = True) -> dict:
        """use_cache=False reads the device directly (still refreshing the
        cache) - for callers that must see the latest state, like a job
        deciding whether an upgrade has finished."""
        if use_cache:
            cached = get_cached_status(device_id)
            metrics.inc("status_cache_requests_total", {"result": "hit" if cached is not None else "miss"})
            if cached is not None:
                return cached

        result = self._request("GET", f"/devices/{device_id}/status", device_id=device_id)
        set_cached_status(device_id, result)
        return result

    def _action(self, device_id, path, **kwargs):
        """A state-changing call. The cached status is now out of date
        (e.g. still says power "on"), so drop it - even if the call
        failed, since we can't be sure the device didn't act on it."""
        try:
            return self._request("POST", path, device_id=device_id, **kwargs)
        finally:
            invalidate_status(device_id)

    def set_power(self, device_id: str, power: str) -> dict:
        return self._action(device_id, f"/devices/{device_id}/power", json={"power": power})

    def reset(self, device_id: str) -> dict:
        return self._action(device_id, f"/devices/{device_id}/reset")

    def upgrade_firmware(self, device_id: str, target_version: str) -> dict:
        return self._action(
            device_id, f"/devices/{device_id}/firmware", json={"target_version": target_version}
        )
