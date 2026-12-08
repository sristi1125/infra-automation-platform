"""
Integration tests for the orchestrator.

These spin up the REAL simulator (fake_server.py) on a background thread
on a test port, then exercise the orchestrator's Flask test client
against it. This proves the orchestrator correctly talks to a real
running device over HTTP - not just against mocks.

Run with: pytest tests/test_orchestrator.py -v
"""

import sys
import os
import threading
import time
import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "simulator"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "orchestrator"))

import fake_server  # noqa: E402

SIMULATOR_TEST_PORT = 5099
SIMULATOR_TEST_URL = f"http://localhost:{SIMULATOR_TEST_PORT}"


@pytest.fixture(scope="module", autouse=True)
def run_simulator():
    """Start the real simulator Flask app on a background thread for the
    duration of these tests."""
    thread = threading.Thread(
        target=lambda: fake_server.app.run(
            host="127.0.0.1", port=SIMULATOR_TEST_PORT, debug=False, use_reloader=False
        ),
        daemon=True,
    )
    thread.start()

    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            requests.get(f"{SIMULATOR_TEST_URL}/healthz", timeout=0.5)
            break
        except requests.exceptions.ConnectionError:
            time.sleep(0.1)
    else:
        pytest.fail("simulator did not start in time")

    yield


class AuthedClient:
    """Thin wrapper around Flask's test client that automatically
    includes a valid operator API key on every request, so existing
    tests don't need to be rewritten one by one to add auth headers.
    Operator key works for both viewer and operator endpoints."""

    def __init__(self, client, api_key="dev-operator-key"):
        self._client = client
        self._headers = {"X-API-Key": api_key}

    def get(self, *args, **kwargs):
        headers = {**self._headers, **kwargs.pop("headers", {})}
        return self._client.get(*args, headers=headers, **kwargs)

    def post(self, *args, **kwargs):
        headers = {**self._headers, **kwargs.pop("headers", {})}
        return self._client.post(*args, headers=headers, **kwargs)


@pytest.fixture
def orchestrator_client(run_simulator, clean_state):
    """Flask test client for the orchestrator, pointed at the test simulator.
    clean_state (conftest.py) gives each test empty tables and Redis."""
    os.environ["SIMULATOR_URL"] = SIMULATOR_TEST_URL

    import app as orchestrator_app
    orchestrator_app.device_client.base_url = SIMULATOR_TEST_URL
    orchestrator_app.app.config["TESTING"] = True

    with orchestrator_app.app.test_client() as client:
        yield AuthedClient(client)


def test_health(orchestrator_client):
    resp = orchestrator_client.get("/health")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_list_devices_proxies_simulator(orchestrator_client):
    resp = orchestrator_client.get("/devices")
    assert resp.status_code == 200
    ids = {d["id"] for d in resp.get_json()}
    assert "switch-1" in ids
    assert "pdu-1" in ids


def test_get_device_status(orchestrator_client):
    resp = orchestrator_client.get("/devices/switch-1/status")
    assert resp.status_code == 200
    assert resp.get_json()["id"] == "switch-1"


def test_get_unknown_device_status_returns_404(orchestrator_client):
    resp = orchestrator_client.get("/devices/nonexistent/status")
    assert resp.status_code == 404


def test_missing_api_key_rejected(orchestrator_client):
    """A request with no API key at all should be rejected with 401,
    regardless of which endpoint is being called."""
    resp = orchestrator_client._client.get("/devices")
    assert resp.status_code == 401


def test_viewer_key_cannot_perform_actions(orchestrator_client):
    """A viewer-role key should be able to read, but not act."""
    resp = orchestrator_client._client.post(
        "/devices/switch-1/power",
        json={"power": "off"},
        headers={"X-API-Key": "dev-viewer-key"},
    )
    assert resp.status_code == 403


def test_set_power_through_orchestrator(orchestrator_client):
    resp = orchestrator_client.post("/devices/pdu-1/power", json={"power": "off"})
    assert resp.status_code == 200
    assert resp.get_json()["power"] == "off"

    orchestrator_client.post("/devices/pdu-1/power", json={"power": "on"})


def test_set_power_invalid_value_rejected(orchestrator_client):
    resp = orchestrator_client.post("/devices/pdu-1/power", json={"power": "invalid"})
    assert resp.status_code == 400


def test_reset_through_orchestrator(orchestrator_client):
    resp = orchestrator_client.post("/devices/switch-1/reset")
    assert resp.status_code == 200
    assert resp.get_json()["state"]["power"] == "on"


def test_firmware_upgrade_through_orchestrator(orchestrator_client):
    resp = orchestrator_client.post(
        "/devices/switch-1/firmware", json={"target_version": "99.0.0"}
    )
    assert resp.status_code == 202
    job = resp.get_json()
    assert job["params"]["target_version"] == "99.0.0"
    assert job["device_id"] == "switch-1"
    assert job["action"] == "firmware_upgrade"


def test_firmware_upgrade_missing_field_rejected(orchestrator_client):
    resp = orchestrator_client.post("/devices/switch-1/firmware", json={})
    assert resp.status_code == 400


def test_batch_power_all_succeed(orchestrator_client):
    resp = orchestrator_client.post(
        "/devices/batch/power",
        json={"device_ids": ["switch-1", "pdu-1"], "power": "off"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["total"] == 2
    assert data["succeeded"] == 2
    assert data["failed"] == 0

    orchestrator_client.post(
        "/devices/batch/power",
        json={"device_ids": ["switch-1", "pdu-1"], "power": "on"},
    )


def test_batch_power_partial_failure(orchestrator_client):
    resp = orchestrator_client.post(
        "/devices/batch/power",
        json={"device_ids": ["switch-1", "fake-device-99"], "power": "off"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["total"] == 2
    assert data["succeeded"] == 1
    assert data["failed"] == 1

    results_by_device = {r["device_id"]: r for r in data["results"]}
    assert results_by_device["switch-1"]["success"] is True
    assert results_by_device["fake-device-99"]["success"] is False

    orchestrator_client.post(
        "/devices/batch/power", json={"device_ids": ["switch-1"], "power": "on"}
    )


def test_batch_power_missing_fields_rejected(orchestrator_client):
    resp = orchestrator_client.post("/devices/batch/power", json={"power": "on"})
    assert resp.status_code == 400

    resp2 = orchestrator_client.post(
        "/devices/batch/power", json={"device_ids": ["switch-1"]}
    )
    assert resp2.status_code == 400


def test_batch_power_empty_list_rejected(orchestrator_client):
    resp = orchestrator_client.post(
        "/devices/batch/power", json={"device_ids": [], "power": "on"}
    )
    assert resp.status_code == 400


def test_devices_summary_includes_all_devices(orchestrator_client):
    resp = orchestrator_client.get("/devices/summary")
    assert resp.status_code == 200
    data = resp.get_json()
    ids = {entry["device"]["id"] for entry in data}
    assert "switch-1" in ids
    assert "pdu-1" in ids


def test_devices_summary_includes_latest_job(orchestrator_client):
    resp1 = orchestrator_client.post(
        "/devices/pdu-1/firmware", json={"target_version": "50.0.0"}
    )
    assert resp1.status_code == 202

    resp = orchestrator_client.get("/devices/summary")
    data = resp.get_json()
    pdu_entry = next(e for e in data if e["device"]["id"] == "pdu-1")
    assert pdu_entry["latest_job"] is not None
    assert pdu_entry["latest_job"]["params"]["target_version"] == "50.0.0"


def test_devices_summary_latest_job_field_is_present(orchestrator_client):
    """latest_job should always be a key in the response - either a real
    job dict, or None if the device has no history. We don't assume
    which, since the shared database may carry real history between
    test runs and manual testing sessions."""
    resp = orchestrator_client.get("/devices/summary")
    data = resp.get_json()
    for entry in data:
        assert "latest_job" in entry
        assert entry["latest_job"] is None or isinstance(entry["latest_job"], dict)


def test_audit_log_records_actions(orchestrator_client):
    orchestrator_client.post("/devices/pdu-1/reset")

    resp = orchestrator_client.get("/audit-log?device_id=pdu-1")
    assert resp.status_code == 200
    entries = resp.get_json()
    assert any(e["action"] == "reset" and e["device_id"] == "pdu-1" for e in entries)

# --- Abandoned job recovery -------------------------------------------------
# A worker that crashes mid-job (or a job that never reaches a worker)
# used to leave the device rejecting every new job with 409 forever.


def _wait_until_simulator_idle(device_id, timeout=15):
    """Simulator state is shared across tests, and an earlier test may
    have left this device mid-upgrade (the simulator itself returns 409
    then). Wait it out so we only exercise the orchestrator's own checks."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = requests.get(f"{SIMULATOR_TEST_URL}/devices/{device_id}/status", timeout=2).json()
        if status["firmware_status"] not in ("updating", "verifying"):
            return
        time.sleep(0.2)
    pytest.fail(f"simulator device {device_id} stayed mid-upgrade")


def _insert_job(device_id, status, age_seconds):
    """Insert a job directly with a backdated updated_at, simulating a
    job whose worker has gone away."""
    import jobs
    job = jobs.create_job(device_id, "firmware_upgrade", {"target_version": "1.0.0"})
    with jobs.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET status = %s, updated_at = NOW() - make_interval(secs => %s) WHERE id = %s",
                (status, age_seconds, job["id"]),
            )
        conn.commit()
    return job["id"]


def test_duplicate_firmware_job_rejected(orchestrator_client):
    _wait_until_simulator_idle("switch-1")
    resp1 = orchestrator_client.post("/devices/switch-1/firmware", json={"target_version": "2.0.0"})
    assert resp1.status_code == 202
    resp2 = orchestrator_client.post("/devices/switch-1/firmware", json={"target_version": "2.0.0"})
    assert resp2.status_code == 409
    assert "already in progress for this device" in resp2.get_json()["error"]


def test_fresh_running_job_still_blocks(orchestrator_client):
    import jobs
    job_id = _insert_job("switch-1", "running", age_seconds=5)
    assert jobs.has_active_job_for_device("switch-1")
    assert jobs.get_job(job_id)["status"] == "running"


def _set_attempts(job_id, attempts):
    import jobs
    with jobs.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE jobs SET attempts = %s WHERE id = %s", (attempts, job_id))
        conn.commit()


def test_abandoned_job_is_retried_and_device_stays_busy(orchestrator_client, monkeypatch):
    """A job whose worker crashed is handed to a new attempt when someone
    next tries to use the device. The job is still in flight, so the new
    request is turned away."""
    import app as orchestrator_app
    import jobs
    enqueued = []
    monkeypatch.setattr(orchestrator_app.task_queue, "enqueue", lambda f, *a, **k: enqueued.append(a))

    job_id = _insert_job("switch-1", "running", age_seconds=jobs.STALE_RUNNING_SECONDS + 10)
    resp = orchestrator_client.post("/devices/switch-1/firmware", json={"target_version": "3.0.0"})

    assert resp.status_code == 409
    job = jobs.get_job(job_id)
    assert (job["status"], job["attempts"]) == ("pending", 2)
    assert "crashed" in job["error"]
    assert enqueued == [(job_id, "switch-1", "1.0.0", 2)]


def test_abandoned_job_out_of_attempts_fails_and_unblocks_device(orchestrator_client):
    import jobs
    _wait_until_simulator_idle("switch-1")
    job_id = _insert_job("switch-1", "running", age_seconds=jobs.STALE_RUNNING_SECONDS + 10)
    _set_attempts(job_id, jobs.JOB_MAX_ATTEMPTS)

    resp = orchestrator_client.post("/devices/switch-1/firmware", json={"target_version": "3.0.0"})

    assert resp.status_code == 202
    stale = jobs.get_job(job_id)
    assert stale["status"] == "failed"
    assert "out of attempts" in stale["error"]


# --- One active job per device, enforced by the database --------------------


def test_concurrent_job_creation_only_one_wins(orchestrator_client):
    """Many threads try to start a job on the same device at the same
    instant. The unique index must let exactly one through."""
    import jobs
    barrier = threading.Barrier(10)
    results = []

    def attempt():
        barrier.wait()
        try:
            jobs.create_job("switch-1", "firmware_upgrade", {"target_version": "4.0.0"})
            results.append("ok")
        except jobs.ActiveJobExists:
            results.append("conflict")

    threads = [threading.Thread(target=attempt) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("ok") == 1
    assert results.count("conflict") == 9


def test_finished_job_does_not_block_next_one(orchestrator_client):
    import jobs
    first = jobs.create_job("pdu-1", "firmware_upgrade", {})
    jobs.update_job(first["id"], status="succeeded")
    jobs.create_job("pdu-1", "firmware_upgrade", {})  # must not raise


def test_rejected_upgrade_releases_device_claim(orchestrator_client):
    """If the device refuses the upgrade, the claimed job row is removed,
    so it neither blocks the device nor shows up as job history."""
    import jobs
    resp = orchestrator_client.post("/devices/nonexistent/firmware", json={"target_version": "1.0.0"})
    assert resp.status_code == 404
    assert jobs.list_jobs("nonexistent") == []


def test_enqueue_failure_marks_job_failed(orchestrator_client, monkeypatch):
    import app as orchestrator_app
    import jobs
    _wait_until_simulator_idle("pdu-1")

    def broken_enqueue(*args, **kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(orchestrator_app.task_queue, "enqueue", broken_enqueue)
    resp = orchestrator_client.post("/devices/pdu-1/firmware", json={"target_version": "5.0.0"})
    assert resp.status_code == 503

    [job] = jobs.list_jobs("pdu-1")
    assert job["status"] == "failed"
    assert "could not enqueue" in job["error"]
    assert not jobs.has_active_job_for_device("pdu-1")


def test_init_db_resolves_preexisting_duplicate_active_jobs(orchestrator_client):
    """Databases from before the unique index can hold several active jobs
    for one device; init_db must clean them up rather than crash."""
    import jobs
    with jobs.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DROP INDEX jobs_one_active_per_device")
            cur.execute("""
                INSERT INTO jobs VALUES
                ('old', 'switch-1', 'firmware_upgrade', 'pending', '{}', NULL, NULL, NOW() - interval '1 min', NOW()),
                ('new', 'switch-1', 'firmware_upgrade', 'pending', '{}', NULL, NULL, NOW(), NOW())
            """)
        conn.commit()

    jobs.init_db()

    assert jobs.get_job("new")["status"] == "pending"
    assert jobs.get_job("old")["status"] == "failed"
    assert "superseded" in jobs.get_job("old")["error"]


def test_devices_summary_reports_circuit_state(orchestrator_client):
    """The summary exposes each device's breaker state, so the dashboard
    can show which devices the system is currently refusing to contact."""
    from circuit_breaker import circuit_breaker
    for _ in range(circuit_breaker.failure_threshold):
        circuit_breaker.record_failure("pdu-1")

    data = orchestrator_client.get("/devices/summary").get_json()
    circuits = {e["device"]["id"]: e["circuit"] for e in data}
    assert circuits["pdu-1"] == "open"
    assert circuits["switch-1"] == "closed"


# --- Observability: request ids, request metrics, /metrics ----------------------


def test_every_response_has_a_request_id(orchestrator_client):
    resp = orchestrator_client.get("/health")
    assert len(resp.headers["X-Request-ID"]) == 32


def test_valid_incoming_request_id_is_reused(orchestrator_client):
    resp = orchestrator_client.get("/health", headers={"X-Request-ID": "trace-42.a_b"})
    assert resp.headers["X-Request-ID"] == "trace-42.a_b"


def test_junk_request_id_is_replaced(orchestrator_client):
    """Arbitrary text in the header must not flow into logs."""
    resp = orchestrator_client.get("/health", headers={"X-Request-ID": 'x" injected=1 {}'})
    assert resp.headers["X-Request-ID"] != 'x" injected=1 {}'
    assert len(resp.headers["X-Request-ID"]) == 32


def test_requests_are_counted_by_route_template(orchestrator_client):
    """Labeling by raw path would create a series per device id."""
    import metrics
    orchestrator_client.get("/devices/switch-1/status")
    orchestrator_client.get("/devices/pdu-1/status")
    orchestrator_client.get("/no-such-page")

    counts = {
        (lb["route"], lb["status"]): v
        for lb, v in ((metrics.labels_of(k), v) for k, v in metrics.read_counter("http_requests_total").items())
    }
    assert counts[("/devices/<device_id>/status", "200")] == 2
    assert counts[("unmatched", "404")] == 1


def test_metrics_endpoints_require_auth(orchestrator_client):
    assert orchestrator_client._client.get("/metrics").status_code == 401
    assert orchestrator_client._client.get("/metrics/summary").status_code == 401


def test_prometheus_endpoint_includes_live_gauges(orchestrator_client):
    from circuit_breaker import circuit_breaker
    for _ in range(circuit_breaker.failure_threshold):
        circuit_breaker.record_failure("pdu-1")
    _insert_job("switch-1", "pending", age_seconds=0)

    resp = orchestrator_client.get("/metrics")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    lines = resp.get_data(as_text=True).splitlines()
    assert 'jobs{status="pending"} 1' in lines
    assert 'device_circuit_state{device="pdu-1"} 2' in lines
    assert "job_queue_depth 0" in lines


def test_metrics_summary_reports_cache_hit_rate_and_latency(orchestrator_client):
    orchestrator_client.get("/devices/switch-1/status")   # miss
    orchestrator_client.get("/devices/switch-1/status")   # hit
    summary = orchestrator_client.get("/metrics/summary").get_json()

    assert summary["status_cache"] == {"hits": 1, "misses": 1, "hit_rate": 0.5}
    assert summary["devices"]["ok"] >= 1
    assert summary["api"]["latency_ms"]["p50"] is not None
    assert "GET /devices/<device_id>/status" in summary["api"]["by_route"]
    assert set(summary["jobs"]) >= {"by_status", "queue_depth", "success_rate", "duration_s"}


def test_power_change_is_visible_immediately(orchestrator_client):
    """Status reads are cached for 5s; an action must drop the cached copy
    or the next read reports the old state."""
    assert orchestrator_client.get("/devices/pdu-1/status").get_json()["power"] == "on"   # now cached
    orchestrator_client.post("/devices/pdu-1/power", json={"power": "off"})
    try:
        assert orchestrator_client.get("/devices/pdu-1/status").get_json()["power"] == "off"
    finally:
        orchestrator_client.post("/devices/pdu-1/power", json={"power": "on"})


@pytest.mark.parametrize("origin", ["http://localhost:5173", "app://dashboard"])
def test_cors_allows_dashboard_origins(orchestrator_client, origin):
    """The browser dev server and the Electron app may both call the API."""
    resp = orchestrator_client.get("/health", headers={"Origin": origin})
    assert resp.headers.get("Access-Control-Allow-Origin") == origin


def test_cors_rejects_other_origins(orchestrator_client):
    resp = orchestrator_client.get("/health", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in resp.headers


# --- Device errors map to meaningful HTTP statuses ------------------------------


def test_rate_limited_device_call_returns_429_not_502(orchestrator_client, monkeypatch):
    import device_client as dc
    monkeypatch.setattr(dc, "rate_limiter_allow", lambda device_id: False)
    resp = orchestrator_client.get("/devices/switch-1/status")
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "1"


def test_open_circuit_returns_503_with_retry_after(orchestrator_client):
    from circuit_breaker import circuit_breaker
    for _ in range(circuit_breaker.failure_threshold):
        circuit_breaker.record_failure("pdu-1")
    resp = orchestrator_client.post("/devices/pdu-1/reset")
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == str(int(circuit_breaker.cooldown_seconds))


def test_failing_device_returns_502(orchestrator_client, monkeypatch):
    import app as orchestrator_app
    from device_client import DeviceClientError

    def unreachable(*a, **k):
        raise DeviceClientError("could not reach device")
    monkeypatch.setattr(orchestrator_app.device_client, "reset", unreachable)
    assert orchestrator_client.post("/devices/pdu-1/reset").status_code == 502


# --- Dashboard support: login sessions, logout, device job history ---------------


def _login(client, username="operator", password="operator123"):
    return client._client.post("/login", json={"username": username, "password": password})


def test_session_token_from_login_authorizes_requests(orchestrator_client):
    token = _login(orchestrator_client).get_json()["token"]
    resp = orchestrator_client._client.get("/devices", headers={"X-Session-Token": token})
    assert resp.status_code == 200


def test_wrong_password_rejected(orchestrator_client):
    assert _login(orchestrator_client, password="nope").status_code == 401


def test_viewer_session_cannot_act(orchestrator_client):
    token = _login(orchestrator_client, "viewer", "viewer123").get_json()["token"]
    resp = orchestrator_client._client.post(
        "/devices/pdu-1/reset", headers={"X-Session-Token": token}
    )
    assert resp.status_code == 403


def test_logout_ends_the_session(orchestrator_client):
    token = _login(orchestrator_client).get_json()["token"]
    headers = {"X-Session-Token": token}
    assert orchestrator_client._client.post("/logout", headers=headers).status_code == 200
    assert orchestrator_client._client.get("/devices", headers=headers).status_code == 401


def test_device_jobs_returns_newest_first_with_limit(orchestrator_client):
    import jobs
    first = jobs.create_job("pdu-1", "firmware_upgrade", {"target_version": "1"})
    jobs.update_job(first["id"], "succeeded")
    second = jobs.create_job("pdu-1", "firmware_upgrade", {"target_version": "2"})
    jobs.create_job("switch-1", "firmware_upgrade", {"target_version": "3"})

    data = orchestrator_client.get("/devices/pdu-1/jobs").get_json()
    assert [j["id"] for j in data] == [second["id"], first["id"]]
    assert len(orchestrator_client.get("/devices/pdu-1/jobs?limit=1").get_json()) == 1
    assert orchestrator_client.get("/devices/pdu-1/jobs?limit=x").status_code == 400
