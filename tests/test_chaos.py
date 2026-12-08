"""
Fault injection, end to end.

The simulator can inject four kinds of device failure: 503 errors,
timeouts (hangs past the client's timeout), dropped connections, and
rate limiting (429 + Retry-After). These tests run the real simulator
over real sockets, because a dropped TCP connection or a client-side
timeout can't be faithfully faked, and check that the device client
classifies and retries each one.
"""

import os
import sys
import threading
import time

import pytest
import requests

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "simulator"))
sys.path.insert(0, os.path.join(ROOT, "orchestrator"))

import fake_server  # noqa: E402
import device_client as dc_module  # noqa: E402

PORT = 5097
URL = f"http://127.0.0.1:{PORT}"
DEVICE = "switch-1"


@pytest.fixture(scope="module", autouse=True)
def simulator():
    threading.Thread(
        target=lambda: fake_server.app.run(host="127.0.0.1", port=PORT, use_reloader=False),
        daemon=True,
    ).start()
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            requests.get(f"{URL}/healthz", timeout=0.5)
            return
        except requests.exceptions.ConnectionError:
            time.sleep(0.1)
    pytest.fail("simulator did not start")


@pytest.fixture(autouse=True)
def calm(clean_state):
    """Every test starts with no faults and zeroed fault counts."""
    def reset():
        requests.post(f"{URL}/chaos", json={f: 0 for f in fake_server.FAULTS} | {
            "reset_counts": True, "down_devices": [], "timeout_hang_ms": 8000, "min_latency_ms": 0, "max_latency_ms": 0,
        })
    reset()
    yield
    reset()


def set_chaos(**settings):
    resp = requests.post(f"{URL}/chaos", json=settings)
    assert resp.status_code == 200, resp.text


def fired():
    return requests.get(f"{URL}/chaos").json()["fired"]


@pytest.fixture
def client(monkeypatch):
    # Skip retry backoff, but only in the device client: the simulator
    # runs in this process and must still really hang for timeouts.
    class FastTime:
        sleep = staticmethod(lambda s: None)
    monkeypatch.setattr(dc_module, "time", FastTime)
    return dc_module.SimulatorDeviceClient(base_url=URL, timeout=0.3)


# --- Simulator configuration ------------------------------------------------------


def test_fault_rates_are_validated():
    assert requests.post(f"{URL}/chaos", json={"timeout_rate": 1.5}).status_code == 400
    assert requests.post(f"{URL}/chaos", json={"timeout_rate": True}).status_code == 400
    over = requests.post(f"{URL}/chaos", json={"fail_rate": 0.6, "rate_limit_rate": 0.6})
    assert over.status_code == 400


def test_rate_limit_returns_429_with_retry_after():
    set_chaos(rate_limit_rate=1)
    resp = requests.post(f"{URL}/devices/{DEVICE}/reset")
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "1"


def test_firmware_requests_are_subject_to_faults():
    set_chaos(fail_rate=1)
    resp = requests.post(f"{URL}/devices/{DEVICE}/firmware", json={"target_version": "9.9.9"})
    assert resp.status_code == 503


def test_mixed_faults_fire_at_roughly_configured_rates():
    set_chaos(fail_rate=0.25, rate_limit_rate=0.25)
    with requests.Session() as session:
        for _ in range(400):
            session.get(f"{URL}/devices/{DEVICE}/status")
    counts = fired()
    assert 60 < counts["fail_rate"] < 140
    assert 60 < counts["rate_limit_rate"] < 140
    assert counts["timeout_rate"] == counts["disconnect_rate"] == 0


# --- Device client against each fault ---------------------------------------------


def test_timeouts_are_retried_then_reported(client):
    set_chaos(timeout_rate=1, timeout_hang_ms=1000)
    with pytest.raises(dc_module.DeviceClientError) as exc:
        client.reset(DEVICE)
    assert "timed out" in str(exc.value)
    assert exc.value.status_code is None
    assert fired()["timeout_rate"] == 4          # first try + 3 retries


def test_dropped_connections_are_retried_then_reported(client):
    set_chaos(disconnect_rate=1)
    with pytest.raises(dc_module.DeviceClientError) as exc:
        client.reset(DEVICE)
    assert "could not reach" in str(exc.value)
    assert fired()["disconnect_rate"] == 4


def test_rate_limited_calls_are_retried_then_reported(client):
    set_chaos(rate_limit_rate=1)
    with pytest.raises(dc_module.DeviceClientError) as exc:
        client.reset(DEVICE)
    assert exc.value.status_code == 429
    assert fired()["rate_limit_rate"] == 4


def test_occasional_faults_are_absorbed_by_retries(client, monkeypatch):
    """At a 30% fault rate, nearly every call still succeeds: a call only
    fails if all 4 tries hit a fault (0.3^4, under 1%)."""
    # 60 back-to-back calls would trip our own per-device rate limiter,
    # which isn't what this test is about.
    monkeypatch.setattr(dc_module, "rate_limiter_allow", lambda device_id: True)
    set_chaos(fail_rate=0.1, disconnect_rate=0.1, rate_limit_rate=0.1)
    failures = 0
    for _ in range(60):
        try:
            client.get_status(DEVICE, use_cache=False)
        except dc_module.DeviceClientError:
            failures += 1
    assert failures <= 3
    assert sum(fired().values()) > 0


# --- Device outage: the circuit breaker's case -------------------------------------


def test_down_device_fails_every_request_while_others_work():
    set_chaos(down_devices=["pdu-1"])
    assert requests.get(f"{URL}/devices/pdu-1/status").status_code == 503
    assert requests.get(f"{URL}/devices/switch-1/status").status_code == 200
    assert requests.post(f"{URL}/chaos", json={"down_devices": "pdu-1"}).status_code == 400


def test_breaker_isolates_a_down_device_and_lets_it_back(client, monkeypatch):
    """A dead device trips its breaker so calls fail fast; other devices
    keep working; after the cooldown one probe closes it again."""
    import circuit_breaker as cb_module
    set_chaos(down_devices=["pdu-1"])
    breaker = cb_module.circuit_breaker

    for _ in range(breaker.failure_threshold):
        with pytest.raises(dc_module.DeviceClientError):
            client.get_status("pdu-1", use_cache=False)
    contacted = fired()["down_device"]

    with pytest.raises(dc_module.CircuitOpenError):
        client.get_status("pdu-1", use_cache=False)
    assert fired()["down_device"] == contacted          # failed fast, device untouched
    assert client.get_status("switch-1", use_cache=False)["id"] == "switch-1"

    set_chaos(down_devices=[])
    monkeypatch.setattr(breaker, "cooldown_seconds", 0)
    assert client.get_status("pdu-1", use_cache=False)["id"] == "pdu-1"   # the probe
    assert breaker.get_status("pdu-1")["state"] == "closed"
