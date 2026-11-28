"""
Tests for the shared resilience layer: the Redis-backed circuit breaker,
the token-bucket rate limiter, and how the device client classifies
failures.

These run against the real test Redis (DB 15, wiped before each test by
the clean_state fixture in conftest.py), because atomicity across
processes is exactly what's being tested, and a fake Redis wouldn't
prove it.
"""

import os
import sys
import threading
import time

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "orchestrator"))

import circuit_breaker as cb_module  # noqa: E402
import device_client as dc_module  # noqa: E402
import rate_limiter  # noqa: E402
from circuit_breaker import CircuitBreaker, CLOSED, OPEN, HALF_OPEN  # noqa: E402

DEVICE = "switch-1"


@pytest.fixture(autouse=True)
def _clean(clean_state):
    yield


def make_breaker(**overrides):
    settings = {"failure_threshold": 3, "cooldown_seconds": 0.3, "probe_timeout_seconds": 5}
    settings.update(overrides)
    return CircuitBreaker(cb_module.redis_conn, **settings)


def run_concurrently(fn, n):
    """Call fn from n threads released at the same instant."""
    barrier = threading.Barrier(n)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        r = fn()
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


# --- Circuit breaker ---------------------------------------------------------


def test_breaker_opens_after_consecutive_failures():
    breaker = make_breaker()
    for _ in range(2):
        breaker.record_failure(DEVICE)
    assert breaker.allow_request(DEVICE)
    breaker.record_failure(DEVICE)
    assert breaker.get_status(DEVICE)["state"] == OPEN
    assert not breaker.allow_request(DEVICE)


def test_success_resets_failure_count():
    breaker = make_breaker()
    breaker.record_failure(DEVICE)
    breaker.record_failure(DEVICE)
    breaker.record_success(DEVICE)
    breaker.record_failure(DEVICE)
    breaker.record_failure(DEVICE)
    assert breaker.get_status(DEVICE)["state"] == CLOSED


def test_state_is_shared_between_processes():
    """Two breaker objects stand in for the API and a worker: what one
    learns about a device, the other sees immediately."""
    api_view, worker_view = make_breaker(), make_breaker()
    for _ in range(3):
        worker_view.record_failure(DEVICE)
    assert not api_view.allow_request(DEVICE)


def test_concurrent_failures_are_not_lost():
    """Without atomic updates, simultaneous failures overwrite each
    other's counts and the circuit never opens."""
    breaker = make_breaker(failure_threshold=1000)
    run_concurrently(lambda: breaker.record_failure(DEVICE), 50)
    assert breaker.get_status(DEVICE)["failure_count"] == 50


def test_half_open_lets_exactly_one_probe_through():
    breaker = make_breaker()
    for _ in range(3):
        breaker.record_failure(DEVICE)
    time.sleep(0.35)

    results = run_concurrently(lambda: breaker.allow_request(DEVICE), 20)

    assert results.count(True) == 1
    assert breaker.get_status(DEVICE)["state"] == HALF_OPEN


def test_successful_probe_closes_circuit():
    breaker = make_breaker()
    for _ in range(3):
        breaker.record_failure(DEVICE)
    time.sleep(0.35)
    assert breaker.allow_request(DEVICE)
    breaker.record_success(DEVICE)
    assert breaker.get_status(DEVICE) == {"state": CLOSED, "failure_count": 0, "opened_at": None}
    assert breaker.allow_request(DEVICE)


def test_failed_probe_reopens_with_fresh_cooldown():
    breaker = make_breaker()
    for _ in range(3):
        breaker.record_failure(DEVICE)
    first_opened = breaker.get_status(DEVICE)["opened_at"]
    time.sleep(0.35)
    assert breaker.allow_request(DEVICE)

    breaker.record_failure(DEVICE)

    status = breaker.get_status(DEVICE)
    assert status["state"] == OPEN
    assert status["opened_at"] > first_opened
    assert not breaker.allow_request(DEVICE)


def test_abandoned_probe_expires():
    """If the process holding the probe dies, another caller gets to
    probe once the lock expires, rather than the breaker wedging."""
    breaker = make_breaker(probe_timeout_seconds=1)
    for _ in range(3):
        breaker.record_failure(DEVICE)
    time.sleep(0.35)
    assert breaker.allow_request(DEVICE)       # probe taken, then "crashes"
    assert not breaker.allow_request(DEVICE)
    time.sleep(1.1)
    assert breaker.allow_request(DEVICE)


def test_late_failure_does_not_extend_cooldown():
    """A slow request that started before the circuit opened, and fails
    after, must not restart the cooldown clock."""
    breaker = make_breaker()
    for _ in range(3):
        breaker.record_failure(DEVICE)
    opened_at = breaker.get_status(DEVICE)["opened_at"]
    time.sleep(0.05)
    breaker.record_failure(DEVICE)
    assert breaker.get_status(DEVICE)["opened_at"] == opened_at


def test_breakers_are_per_device():
    breaker = make_breaker()
    for _ in range(3):
        breaker.record_failure(DEVICE)
    assert breaker.allow_request("pdu-1")


# --- Rate limiter ------------------------------------------------------------


@pytest.fixture
def no_refill(monkeypatch):
    """Near-zero refill so tests can count tokens exactly."""
    monkeypatch.setattr(rate_limiter, "REFILL_RATE_PER_SEC", 0.001)


def test_rate_limiter_allows_burst_then_blocks(no_refill):
    allowed = [rate_limiter.allow_request(DEVICE) for _ in range(rate_limiter.BUCKET_CAPACITY + 5)]
    assert allowed.count(True) == rate_limiter.BUCKET_CAPACITY
    assert allowed[-1] is False


def test_rate_limiter_is_atomic_under_concurrency(no_refill):
    """50 simultaneous requests against a 10-token bucket: exactly 10 get
    through. With a separate read and write, several would read the same
    token count and over-admit."""
    results = run_concurrently(lambda: rate_limiter.allow_request(DEVICE), 50)
    assert results.count(True) == rate_limiter.BUCKET_CAPACITY


def test_rate_limiter_refills_over_time():
    for _ in range(rate_limiter.BUCKET_CAPACITY):
        assert rate_limiter.allow_request(DEVICE)
    assert not rate_limiter.allow_request(DEVICE)
    time.sleep(1.0 / rate_limiter.REFILL_RATE_PER_SEC + 0.05)
    assert rate_limiter.allow_request(DEVICE)


def test_rate_limits_are_per_device(no_refill):
    for _ in range(rate_limiter.BUCKET_CAPACITY):
        rate_limiter.allow_request(DEVICE)
    assert rate_limiter.allow_request("pdu-1")


# --- Device client failure classification ------------------------------------


class FakeResponse:
    def __init__(self, status_code, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = str(self._body)
        self.headers = headers or {}

    def json(self):
        return self._body


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(dc_module.time, "sleep", lambda s: None)  # skip retry backoff
    return dc_module.SimulatorDeviceClient(base_url="http://device.invalid")


def respond_with(monkeypatch, *responses):
    """Make the device answer with these responses (or raise these
    exceptions) in order, recording how many calls were made."""
    calls = []
    queue = list(responses)

    def fake_request(*args, **kwargs):
        calls.append(1)
        r = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(dc_module.requests, "request", fake_request)
    return calls


def test_client_errors_do_not_trip_breaker(client, monkeypatch):
    """Bad requests are the caller's fault; a healthy device must not be
    marked down because someone sent it invalid input."""
    calls = respond_with(monkeypatch, FakeResponse(400, {"error": "power must be 'on' or 'off'"}))
    threshold = cb_module.circuit_breaker.failure_threshold
    for _ in range(threshold + 2):
        with pytest.raises(dc_module.DeviceClientError) as exc:
            client.set_power(DEVICE, "sideways")
        assert exc.value.status_code == 400
    assert len(calls) == threshold + 2  # not retried
    assert cb_module.circuit_breaker.get_status(DEVICE)["state"] == CLOSED


def test_client_error_counts_as_device_reachable(client, monkeypatch):
    for _ in range(cb_module.circuit_breaker.failure_threshold - 1):
        cb_module.circuit_breaker.record_failure(DEVICE)
    respond_with(monkeypatch, FakeResponse(409, {"error": "an upgrade is already in progress"}))
    with pytest.raises(dc_module.DeviceClientError):
        client.upgrade_firmware(DEVICE, "1.0.0")
    assert cb_module.circuit_breaker.get_status(DEVICE)["failure_count"] == 0


@pytest.mark.parametrize("failure", [
    FakeResponse(500, {"error": "internal error"}),
    FakeResponse(503, {"error": "device unavailable"}),
    requests.exceptions.ConnectionError("refused"),
    requests.exceptions.Timeout(),
])
def test_device_failures_retry_then_trip_breaker(client, monkeypatch, failure):
    calls = respond_with(monkeypatch, failure)
    threshold = cb_module.circuit_breaker.failure_threshold

    for _ in range(threshold):
        with pytest.raises(dc_module.DeviceClientError):
            client.reset(DEVICE)
    assert len(calls) == threshold * 4  # 1 attempt + 3 retries each

    with pytest.raises(dc_module.CircuitOpenError):
        client.reset(DEVICE)
    assert len(calls) == threshold * 4  # failed fast, device not contacted


def test_retry_recovers_from_transient_failure(client, monkeypatch):
    calls = respond_with(
        monkeypatch,
        FakeResponse(503, {"error": "device unavailable"}),
        FakeResponse(200, {"id": DEVICE, "state": {"power": "on"}}),
    )
    assert client.reset(DEVICE)["id"] == DEVICE
    assert len(calls) == 2
    assert cb_module.circuit_breaker.get_status(DEVICE)["failure_count"] == 0


def test_circuit_opening_and_blocked_calls_are_counted(client, monkeypatch):
    import metrics
    respond_with(monkeypatch, requests.exceptions.ConnectionError("refused"))
    threshold = cb_module.circuit_breaker.failure_threshold
    for _ in range(threshold):
        with pytest.raises(dc_module.DeviceClientError):
            client.reset(DEVICE)
    with pytest.raises(dc_module.CircuitOpenError):
        client.reset(DEVICE)

    assert metrics.read_counter("circuit_opened_total") == {f'device="{DEVICE}"': 1.0}
    assert metrics.read_counter("device_calls_blocked_total") == {
        f'device="{DEVICE}",reason="circuit_open"': 1.0
    }
    assert metrics.read_counter("device_retries_total") == {f'device="{DEVICE}"': threshold * 3.0}
    errors = metrics.read_counter("device_requests_total")
    assert errors == {f'device="{DEVICE}",outcome="error"': threshold * 4.0}


def test_get_states_reads_many_devices_at_once():
    breaker = make_breaker()
    for _ in range(3):
        breaker.record_failure("pdu-1")
    assert breaker.get_states(["pdu-1", DEVICE]) == {"pdu-1": OPEN, DEVICE: CLOSED}


# --- Device-side rate limiting (429) -------------------------------------------


@pytest.fixture
def sleeps(monkeypatch):
    """Record retry waits instead of sleeping."""
    waits = []
    monkeypatch.setattr(dc_module.time, "sleep", waits.append)
    return waits


def test_device_429_is_retried_honoring_retry_after(monkeypatch, sleeps):
    client = dc_module.SimulatorDeviceClient(base_url="http://device.invalid")
    respond_with(
        monkeypatch,
        FakeResponse(429, {"error": "busy"}, {"Retry-After": "2"}),
        FakeResponse(200, {"id": DEVICE}),
    )
    assert client.reset(DEVICE) == {"id": DEVICE}
    assert sleeps == [2.0]


@pytest.mark.parametrize("header, expected_wait", [
    ("120", dc_module.MAX_RETRY_AFTER_SECONDS),   # capped: can't stall a worker
    ("soon", 0.5),                                 # unparseable: normal backoff
    (None, 0.5),
])
def test_retry_after_is_capped_or_falls_back(monkeypatch, sleeps, header, expected_wait):
    client = dc_module.SimulatorDeviceClient(base_url="http://device.invalid")
    headers = {"Retry-After": header} if header else {}
    respond_with(monkeypatch, FakeResponse(429, {"error": "busy"}, headers), FakeResponse(200, {}))
    client.reset(DEVICE)
    assert sleeps == [expected_wait]


def test_persistent_429_fails_and_counts_against_device(monkeypatch, sleeps):
    import metrics
    client = dc_module.SimulatorDeviceClient(base_url="http://device.invalid")
    calls = respond_with(monkeypatch, FakeResponse(429, {"error": "busy"}, {"Retry-After": "1"}))
    with pytest.raises(dc_module.DeviceClientError) as exc:
        client.reset(DEVICE)
    assert exc.value.status_code == 429
    assert len(calls) == 4
    assert cb_module.circuit_breaker.get_status(DEVICE)["failure_count"] == 1
    # Counted once per call as throttled, never also as an error.
    assert metrics.read_counter("device_requests_total") == {f'device="{DEVICE}",outcome="throttled"': 4.0}
