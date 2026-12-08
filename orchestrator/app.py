"""
ORCHESTRATOR API

This is the "brain" - the API that manages infrastructure. It lists
devices and checks/changes their state by going through the DeviceClient
abstraction, which currently points at the simulator.

Nothing in this file talks to fake_server.py directly - it always goes
through device_client.py. That's the whole point: when real hardware is
ready, we swap in a new DeviceClient implementation and this file barely
changes.

Firmware upgrades are handled via a Redis-backed job queue (RQ) instead
of a background thread - the orchestrator only ever enqueues work here.
A separate worker process (worker.py) is what actually picks jobs up and
runs them, which is what lets us scale workers independently of the API.

Every request requires a valid API key OR session token (viewer or
operator role - see auth.py). The /login endpoint issues session tokens
after checking a username/password, so the dashboard never has to store
permanent API keys. Actions that change state are also recorded in the
audit log (see audit.py) - who did what, on which device, and the result.

CORS is enabled only for the dashboard's origins (the Vite dev server and
the Electron app), so the React app can call this API even though it's
served from a different origin.
"""

import hmac
import logging
import os
import re
import time
import uuid
from flask import Flask, Response, g, jsonify, request
from flask_cors import CORS
from device_client import SimulatorDeviceClient, DeviceClientError, CircuitOpenError, RateLimitedError
from circuit_breaker import circuit_breaker
import jobs
import audit
import metrics
import recovery
from job_queue import redis_conn, task_queue
from auth import require_role
from logging_setup import configure_logging
from tasks import run_firmware_upgrade_job

configure_logging("api")
log = logging.getLogger("api")

app = Flask(__name__)
# The dashboard calls this API from the Vite dev server in a browser, or
# from the Electron app's own app://dashboard origin.
DASHBOARD_ORIGINS = os.environ.get(
    "DASHBOARD_ORIGINS", "http://localhost:5173,app://dashboard"
).split(",")
CORS(app, resources={r"/*": {"origins": DASHBOARD_ORIGINS}}, expose_headers=["X-Request-ID"])
jobs.init_db()
audit.init_db()

# A caller-supplied request id is reused (so one id can follow a request
# across services) only if it looks like an id, not arbitrary text that
# would end up in our logs.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@app.before_request
def start_request():
    g.start_time = time.perf_counter()
    incoming = request.headers.get("X-Request-ID", "")
    g.request_id = incoming if _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex


@app.after_request
def finish_request(response):
    """Time, count, and log every request, and return its id."""
    duration = time.perf_counter() - g.get("start_time", time.perf_counter())
    # Label by route template (/devices/<device_id>/status), never the
    # raw path, so metrics don't get a new series per device id.
    route = request.url_rule.rule if request.url_rule else "unmatched"
    metrics.inc("http_requests_total", {"method": request.method, "route": route, "status": response.status_code})
    metrics.observe("http_request_duration_seconds", duration, {"method": request.method, "route": route})

    response.headers["X-Request-ID"] = g.get("request_id", "")
    level = logging.ERROR if response.status_code >= 500 else logging.INFO
    log.log(level, "request", extra={
        "method": request.method,
        "path": request.path,
        "route": route,
        "status": response.status_code,
        "duration_ms": round(duration * 1000, 2),
        "actor": getattr(request, "actor", None),
    })
    return response

# In Phase 2 this becomes a proper device registry (Postgres). For now,
# one client pointed at the simulator is enough to prove the pattern.
device_client = SimulatorDeviceClient(
    base_url=os.environ.get("SIMULATOR_URL", "http://localhost:5001")
)



def device_error_response(e):
    """Turn a device failure into the right HTTP response. Being throttled
    or having the circuit open is the system protecting a device, not a
    server error, so callers get 429/503 with a Retry-After hint instead
    of 502, and dashboards and retry logic can tell them apart."""
    resp = jsonify({"error": str(e)})
    if isinstance(e, RateLimitedError) or e.status_code == 429:
        resp.status_code = 429
        resp.headers["Retry-After"] = "1"
    elif isinstance(e, CircuitOpenError):
        resp.status_code = 503
        resp.headers["Retry-After"] = str(int(circuit_breaker.cooldown_seconds))
    elif e.status_code in (400, 404, 409):
        resp.status_code = e.status_code   # the device rejected the request itself
    else:
        resp.status_code = 502             # the device failed, even after retries
    return resp


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "orchestrator"})


@app.route("/login", methods=["POST"])
def login():
    """Validates username/password and issues a short-lived session
    token. This is what the dashboard uses instead of exposing the
    permanent API keys to the browser."""
    payload = request.get_json(silent=True)
    if not payload or "username" not in payload or "password" not in payload:
        return jsonify({"error": "request body must include 'username' and 'password'"}), 400

    username = payload["username"]
    password = payload["password"]

    from auth import USERS, create_session
    user = USERS.get(username)
    # compare_digest takes the same time whether the first or last
    # character differs, so response timing doesn't leak the password.
    if user is None or not hmac.compare_digest(str(user["password"]), str(password)):
        return jsonify({"error": "invalid username or password"}), 401

    token = create_session(redis_conn, username, user["role"])
    return jsonify({"token": token, "role": user["role"], "username": username})


@app.route("/logout", methods=["POST"])
def logout():
    """Ends the caller's session immediately, rather than leaving the
    token valid until it expires."""
    token = request.headers.get("X-Session-Token")
    if token:
        redis_conn.delete(f"session:{token}")
    return jsonify({"status": "logged out"})


@app.route("/devices", methods=["GET"])
@require_role("viewer")
def list_devices():
    try:
        devices = device_client.list_devices()
    except DeviceClientError as e:
        return device_error_response(e)
    return jsonify(devices)


@app.route("/devices/<device_id>/status", methods=["GET"])
@require_role("viewer")
def get_device_status(device_id):
    try:
        status = device_client.get_status(device_id)
    except DeviceClientError as e:
        return device_error_response(e)
    return jsonify(status)


@app.route("/devices/<device_id>/power", methods=["POST"])
@require_role("operator")
def set_device_power(device_id):
    payload = request.get_json(silent=True)
    if not payload or "power" not in payload:
        return jsonify({"error": "request body must include 'power'"}), 400

    power = payload["power"]
    if power not in ("on", "off"):
        return jsonify({"error": "power must be 'on' or 'off'"}), 400

    try:
        result = device_client.set_power(device_id, power)
    except DeviceClientError as e:
        audit.log_action(request.actor, "set_power", device_id, {"power": power}, result="failed")
        return device_error_response(e)

    audit.log_action(request.actor, "set_power", device_id, {"power": power}, result="success")
    return jsonify(result)


@app.route("/devices/batch/power", methods=["POST"])
@require_role("operator")
def batch_set_power():
    """Set power on multiple devices at once. Each device is tried
    independently - one device failing doesn't stop the others, and
    we report a clear per-device result instead of one big pass/fail."""
    payload = request.get_json(silent=True)
    if not payload or "device_ids" not in payload or "power" not in payload:
        return jsonify({"error": "request body must include 'device_ids' (list) and 'power'"}), 400

    device_ids = payload["device_ids"]
    power = payload["power"]

    if not isinstance(device_ids, list) or not device_ids:
        return jsonify({"error": "device_ids must be a non-empty list"}), 400
    if power not in ("on", "off"):
        return jsonify({"error": "power must be 'on' or 'off'"}), 400

    results = []
    for device_id in device_ids:
        try:
            result = device_client.set_power(device_id, power)
            results.append({"device_id": device_id, "success": True, "result": result})
            audit.log_action(request.actor, "set_power", device_id, {"power": power}, result="success")
        except DeviceClientError as e:
            results.append({"device_id": device_id, "success": False, "error": str(e)})
            audit.log_action(request.actor, "set_power", device_id, {"power": power}, result="failed")

    succeeded = sum(1 for r in results if r["success"])
    return jsonify({
        "total": len(device_ids),
        "succeeded": succeeded,
        "failed": len(device_ids) - succeeded,
        "results": results,
    })


@app.route("/devices/<device_id>/reset", methods=["POST"])
@require_role("operator")
def reset_device(device_id):
    try:
        result = device_client.reset(device_id)
    except DeviceClientError as e:
        audit.log_action(request.actor, "reset", device_id, result="failed")
        return device_error_response(e)

    audit.log_action(request.actor, "reset", device_id, result="success")
    return jsonify(result)


@app.route("/devices/<device_id>/firmware", methods=["POST"])
@require_role("operator")
def upgrade_firmware(device_id):
    payload = request.get_json(silent=True)
    if not payload or "target_version" not in payload:
        return jsonify({"error": "request body must include 'target_version'"}), 400

    target_version = payload["target_version"]

    busy = jsonify({"error": "a job is already in progress for this device"}), 409

    # Hand any abandoned job for this device to a new attempt (or fail it
    # if it's out of attempts) before deciding whether the device is busy.
    recovery.run_sweep(task_queue, device_id)
    if jobs.has_active_job_for_device(device_id):
        return busy

    # Claim the device by writing the job row BEFORE touching the device.
    # A unique index allows only one active job per device, so if two
    # requests race past the check above, exactly one insert wins.
    try:
        job = jobs.create_job(device_id, "firmware_upgrade", {"target_version": target_version})
    except jobs.ActiveJobExists:
        return busy

    try:
        device_client.upgrade_firmware(device_id, target_version)
    except DeviceClientError as e:
        jobs.delete_job(job["id"])  # never started - release the claim
        audit.log_action(request.actor, "firmware_upgrade", device_id, {"target_version": target_version}, result="failed")
        return device_error_response(e)

    # Instead of starting our own thread, hand this off to the Redis
    # queue - a separate worker process will pick it up and run it.
    try:
        task_queue.enqueue(run_firmware_upgrade_job, job["id"], device_id, target_version, 1)
    except Exception as e:
        # The device is upgrading but nothing will track it; record that
        # rather than leaving a 'pending' job no worker will ever see.
        jobs.update_job(job["id"], status="failed", error=f"could not enqueue job: {e}")
        audit.log_action(request.actor, "firmware_upgrade", device_id, {"target_version": target_version, "job_id": job["id"]}, result="failed")
        return jsonify({"error": "job queue unavailable"}), 503

    audit.log_action(request.actor, "firmware_upgrade", device_id, {"target_version": target_version, "job_id": job["id"]}, result="started")
    return jsonify(job), 202


@app.route("/devices/<device_id>/jobs", methods=["GET"])
@require_role("viewer")
def device_jobs(device_id):
    """A device's most recent jobs, newest first (?limit=, default 10, max 100)."""
    try:
        limit = min(max(int(request.args.get("limit", 10)), 1), 100)
    except ValueError:
        return jsonify({"error": "limit must be a number"}), 400
    return jsonify(jobs.list_jobs(device_id=device_id, limit=limit))


@app.route("/jobs/<job_id>", methods=["GET"])
@require_role("viewer")
def get_job_status(job_id):
    job = jobs.get_job(job_id)
    if job is None:
        return jsonify({"error": f"unknown job '{job_id}'"}), 404
    return jsonify(job)


@app.route("/devices/summary", methods=["GET"])
@require_role("viewer")
def devices_summary():
    """One-call fleet overview: every device's current status plus its
    most recent job, if any. This is the kind of endpoint a dashboard
    would call to render an at-a-glance view of the whole fleet."""
    try:
        devices = device_client.list_devices()
    except DeviceClientError as e:
        return device_error_response(e)

    # One query and one Redis round trip for the whole fleet, not one of
    # each per device (this endpoint was the slowest under load).
    device_ids = [d["id"] for d in devices]
    latest = jobs.latest_jobs(device_ids)
    circuits = circuit_breaker.get_states(device_ids)

    summary = [
        {
            "device": device,
            "latest_job": latest.get(device["id"]),
            # closed / open / half_open, shared by the API and all workers
            "circuit": circuits[device["id"]],
        }
        for device in devices
    ]

    return jsonify(summary)


# --- Metrics ---------------------------------------------------------------------

_CIRCUIT_VALUES = {"closed": 0, "half_open": 1, "open": 2}


@app.route("/metrics", methods=["GET"])
@require_role("viewer")
def prometheus_metrics():
    """Prometheus text format. Counters and histograms come from Redis
    (written by the API and every worker); gauges are read live."""
    job_stats = jobs.stats()
    live = [
        ("job_queue_depth", "Jobs waiting in the Redis queue for a worker.",
         [({}, len(task_queue))]),
        ("jobs", "Jobs in Postgres by status.",
         [({"status": s}, n) for s, n in sorted(job_stats["by_status"].items())]),
        ("jobs_waiting_retry", "Jobs waiting out a retry backoff delay.",
         [({}, job_stats["waiting_retry"])]),
        ("device_circuit_state", "Circuit breaker state: 0 closed, 1 half-open, 2 open.",
         [({"device": d}, _CIRCUIT_VALUES[st]) for d, st in sorted(circuit_breaker.all_states().items())]),
    ]
    return Response(metrics.render_prometheus(live), mimetype="text/plain; version=0.0.4")


def _ms(seconds):
    return round(seconds * 1000, 1) if seconds is not None else None


def _latency(hist):
    return {f"p{int(q * 100)}": _ms(metrics.quantile(q, hist)) for q in (0.5, 0.95, 0.99)}


def _ratio(part, whole):
    return round(part / whole, 4) if whole else None


@app.route("/metrics/summary", methods=["GET"])
@require_role("viewer")
def metrics_summary():
    """The same numbers, digested for people: rates and percentiles."""
    labels = metrics.labels_of

    http_counts = metrics.read_counter("http_requests_total")
    http_total = sum(http_counts.values())
    http_5xx = sum(v for k, v in http_counts.items() if labels(k)["status"].startswith("5"))
    http_hists = metrics.read_histogram("http_request_duration_seconds")
    by_route = {}
    for k, hist in http_hists.items():
        lb = labels(k)
        by_route[f"{lb['method']} {lb['route']}"] = {"requests": int(hist["count"]), **_latency(hist)}

    device_counts = metrics.read_counter("device_requests_total")
    outcomes = {"ok": 0, "rejected": 0, "throttled": 0, "error": 0}
    for k, v in device_counts.items():
        outcome = labels(k)["outcome"]
        outcomes[outcome] = outcomes.get(outcome, 0) + v
    device_calls = sum(outcomes.values())
    blocked = {"rate_limited": 0, "circuit_open": 0}
    for k, v in metrics.read_counter("device_calls_blocked_total").items():
        blocked[labels(k)["reason"]] += v

    cache = {"hit": 0, "miss": 0}
    for k, v in metrics.read_counter("status_cache_requests_total").items():
        cache[labels(k)["result"]] += v

    attempts = {labels(k)["outcome"]: int(v) for k, v in metrics.read_counter("job_attempts_total").items()}
    job_stats = jobs.stats()
    finished = job_stats["by_status"].get("succeeded", 0) + job_stats["by_status"].get("failed", 0)

    return jsonify({
        "api": {
            "requests": int(http_total),
            "server_errors": int(http_5xx),
            "error_rate": _ratio(http_5xx, http_total),
            "latency_ms": _latency(metrics.merge_histograms(http_hists.values())),
            "by_route": by_route,
        },
        "devices": {
            "calls": int(device_calls),
            "ok": int(outcomes["ok"]),
            "rejected": int(outcomes["rejected"]),
            "throttled": int(outcomes["throttled"]),
            "errors": int(outcomes["error"]),
            "error_rate": _ratio(outcomes["error"], device_calls),
            "retries": int(sum(metrics.read_counter("device_retries_total").values())),
            "blocked": {k: int(v) for k, v in blocked.items()},
            "latency_ms": _latency(
                metrics.merge_histograms(metrics.read_histogram("device_request_duration_seconds").values())
            ),
            "circuits": circuit_breaker.all_states(),
            "circuits_opened": int(sum(metrics.read_counter("circuit_opened_total").values())),
        },
        "status_cache": {
            "hits": int(cache["hit"]),
            "misses": int(cache["miss"]),
            "hit_rate": _ratio(cache["hit"], cache["hit"] + cache["miss"]),
        },
        "jobs": {
            "by_status": job_stats["by_status"],
            "queue_depth": len(task_queue),
            "waiting_retry": job_stats["waiting_retry"],
            "success_rate": _ratio(job_stats["by_status"].get("succeeded", 0), finished),
            "avg_attempts": round(job_stats["avg_attempts"], 2) if job_stats["avg_attempts"] else None,
            "duration_s": {k: round(v, 2) if v is not None else None
                           for k, v in job_stats["duration_seconds"].items()},
            "attempt_outcomes": attempts,
            "recovered": int(sum(metrics.read_counter("job_recoveries_total").values())),
        },
    })


@app.route("/audit-log", methods=["GET"])
@require_role("viewer")
def get_audit_log():
    device_id = request.args.get("device_id")
    return jsonify(audit.list_entries(device_id=device_id))


if __name__ == "__main__":
    log.info("orchestrator API starting", extra={"port": 5000, "simulator_url": device_client.base_url})
    app.run(host="0.0.0.0", port=5000, debug=False)