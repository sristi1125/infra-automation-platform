"""
FAKE SERVER SIMULATOR (v2 - hardened, multi-device)

This simulates a small fleet of devices (switches and PDUs) so the
orchestrator can be built and tested without real hardware.

Key upgrades from v1:
- Multiple devices, two types (switch, pdu) with different fields
- Input validation on every endpoint
- Firmware upgrades take simulated time and go through real states
  (idle -> updating -> verifying -> done/failed) instead of being instant
- Optional chaos/failure injection so the orchestrator has something
  realistic to handle (timeouts, random failures)
- debug mode is off by default; only turn it on explicitly for local dev
"""

import os
import random
import socket
import threading
import time
import uuid
from flask import Flask, jsonify, request

app = Flask(__name__)

# ---------------------------------------------------------------------------
# In-memory device fleet
# ---------------------------------------------------------------------------
# Each device has a "type" (switch | pdu) which determines which fields
# are meaningful. This is intentionally simple in-memory state - a real
# orchestrator talking to real hardware wouldn't store state here at all,
# but this stands in for "the device's own reported state."

devices = {
    "switch-1": {
        "id": "switch-1",
        "type": "switch",
        "name": "aruba-switch-sim-1",
        "power": "on",
        "firmware_version": "16.10.0012",
        "firmware_status": "idle",   # idle | updating | verifying | done | failed
        "port_count": 48,
        "health": "healthy",         # healthy | degraded | unreachable
    },
    "pdu-1": {
        "id": "pdu-1",
        "type": "pdu",
        "name": "pdu-sim-1",
        "power": "on",
        "firmware_version": "3.2.1",
        "firmware_status": "idle",
        "outlet_count": 24,
        "load_watts": 450,
        "health": "healthy",
    },
}

# Extra simulated devices for load testing, e.g. SIM_SWITCHES=20 SIM_PDUS=20
# gives switch-1..switch-20 and pdu-1..pdu-20. Defaults keep the original
# two-device fleet.
def _add_simulated_devices(switch_count, pdu_count):
    for n in range(2, switch_count + 1):
        devices[f"switch-{n}"] = {**devices["switch-1"], "id": f"switch-{n}", "name": f"aruba-switch-sim-{n}"}
    for n in range(2, pdu_count + 1):
        devices[f"pdu-{n}"] = {**devices["pdu-1"], "id": f"pdu-{n}", "name": f"pdu-sim-{n}"}


_add_simulated_devices(
    int(os.environ.get("SIM_SWITCHES", 1)),
    int(os.environ.get("SIM_PDUS", 1)),
)

devices_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Chaos / failure injection
# ---------------------------------------------------------------------------
# Faults can be set via env vars or the /chaos endpoint. On each device
# request (status, power, reset, firmware), at most one fault is picked:
#
#   fail_rate        503 "device unreachable"            (CHAOS_FAIL_RATE)
#   timeout_rate     hang past the client's timeout       (CHAOS_TIMEOUT_RATE)
#   disconnect_rate  drop the connection, no response     (CHAOS_DISCONNECT_RATE)
#   rate_limit_rate  429 with a Retry-After header        (CHAOS_RATE_LIMIT_RATE)
#
# fail_rate is also the chance a firmware upgrade fails during
# verification. Latency (min/max_latency_ms) is added to every request.
# Devices listed in down_devices fail every request: a full outage, the
# case the circuit breaker exists for.

FAULTS = ("fail_rate", "timeout_rate", "disconnect_rate", "rate_limit_rate")

chaos_state = {
    "fail_rate": float(os.environ.get("CHAOS_FAIL_RATE", 0.0)),
    "timeout_rate": float(os.environ.get("CHAOS_TIMEOUT_RATE", 0.0)),
    "disconnect_rate": float(os.environ.get("CHAOS_DISCONNECT_RATE", 0.0)),
    "rate_limit_rate": float(os.environ.get("CHAOS_RATE_LIMIT_RATE", 0.0)),
    "timeout_hang_ms": int(os.environ.get("CHAOS_TIMEOUT_HANG_MS", 8000)),
    "min_latency_ms": 0,
    "max_latency_ms": 0,
    "down_devices": [],   # these devices fail every request (an outage)
}

# How often each fault actually fired, so a test run can report it.
chaos_counts = {fault: 0 for fault in FAULTS + ("down_device",)}
chaos_counts_lock = threading.Lock()


def _pick_fault():
    roll = random.random()
    threshold = 0.0
    for fault in FAULTS:
        threshold += chaos_state[fault]
        if roll < threshold:
            with chaos_counts_lock:
                chaos_counts[fault] += 1
            return fault
    return None


def _drop_connection():
    """Close the client's socket without sending a response, like a device
    that crashed or a network path that died mid-request."""
    sock = request.environ.get("werkzeug.socket")
    if sock is None:
        return False  # not running under a real server (e.g. test client)
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
    return True


def maybe_inject_chaos(device_id):
    """Call at the top of device endpoints. Adds latency, then may inject
    a fault. Returns a response to send instead of the real one, or None.
    A device in down_devices fails every request, like a dead device."""
    if device_id in chaos_state["down_devices"]:
        with chaos_counts_lock:
            chaos_counts["down_device"] += 1
        return jsonify({"error": "device unreachable (simulated outage)"}), 503

    lo = chaos_state["min_latency_ms"]
    hi = chaos_state["max_latency_ms"]
    if hi > 0:
        time.sleep(random.uniform(lo, hi) / 1000.0)

    fault = _pick_fault()
    if fault == "timeout_rate":
        time.sleep(chaos_state["timeout_hang_ms"] / 1000.0)
        return jsonify({"error": "device timed out (simulated)"}), 504
    if fault == "disconnect_rate" and _drop_connection():
        return "", 500  # never reaches the client: the socket is closed
    if fault == "rate_limit_rate":
        resp = jsonify({"error": "device busy, retry later (simulated rate limit)"})
        resp.headers["Retry-After"] = "1"
        return resp, 429
    if fault in ("fail_rate", "disconnect_rate"):
        return jsonify({"error": "device unreachable (simulated failure)"}), 503
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_device_or_404(device_id):
    with devices_lock:
        device = devices.get(device_id)
        return dict(device) if device else None


def run_firmware_upgrade(device_id, target_version):
    """Background thread: simulates a real upgrade taking time and going
    through multiple states, instead of flipping instantly."""
    steps = [
        ("updating", random.uniform(1.5, 3.0)),
        ("verifying", random.uniform(1.0, 2.0)),
    ]
    for status, duration in steps:
        with devices_lock:
            if device_id not in devices:
                return
            devices[device_id]["firmware_status"] = status
        time.sleep(duration)

    with devices_lock:
        if device_id not in devices:
            return
        # Small chance the upgrade itself fails during verification -
        # gives the orchestrator something real to detect and retry.
        if random.random() < chaos_state["fail_rate"]:
            devices[device_id]["firmware_status"] = "failed"
            devices[device_id]["health"] = "degraded"
        else:
            devices[device_id]["firmware_version"] = target_version
            devices[device_id]["firmware_status"] = "done"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/devices", methods=["GET"])
def list_devices():
    with devices_lock:
        return jsonify(list(devices.values()))


@app.route("/devices/<device_id>/status", methods=["GET"])
def get_status(device_id):
    device = get_device_or_404(device_id)
    if device is None:
        return jsonify({"error": f"unknown device '{device_id}'"}), 404

    fault = maybe_inject_chaos(device_id)
    if fault:
        return fault

    return jsonify(device)


@app.route("/devices/<device_id>/power", methods=["POST"])
def set_power(device_id):
    if get_device_or_404(device_id) is None:
        return jsonify({"error": f"unknown device '{device_id}'"}), 404

    payload = request.get_json(silent=True)
    if not payload or "power" not in payload:
        return jsonify({"error": "request body must include 'power'"}), 400

    new_power = payload.get("power")
    if new_power not in ("on", "off"):
        return jsonify({"error": "power must be 'on' or 'off'"}), 400

    fault = maybe_inject_chaos(device_id)
    if fault:
        return fault

    with devices_lock:
        devices[device_id]["power"] = new_power
    return jsonify(get_device_or_404(device_id))


@app.route("/devices/<device_id>/reset", methods=["POST"])
def reset_device(device_id):
    if get_device_or_404(device_id) is None:
        return jsonify({"error": f"unknown device '{device_id}'"}), 404

    fault = maybe_inject_chaos(device_id)
    if fault:
        return fault

    with devices_lock:
        devices[device_id]["power"] = "off"
    time.sleep(0.3)  # brief simulated downtime
    with devices_lock:
        devices[device_id]["power"] = "on"
        devices[device_id]["health"] = "healthy"

    return jsonify({"message": "device reset complete", "state": get_device_or_404(device_id)})


@app.route("/devices/<device_id>/firmware", methods=["POST"])
def upgrade_firmware(device_id):
    device = get_device_or_404(device_id)
    if device is None:
        return jsonify({"error": f"unknown device '{device_id}'"}), 404

    payload = request.get_json(silent=True)
    if not payload or "target_version" not in payload:
        return jsonify({"error": "request body must include 'target_version'"}), 400

    target_version = payload["target_version"]
    if not isinstance(target_version, str) or not target_version.strip():
        return jsonify({"error": "target_version must be a non-empty string"}), 400

    fault = maybe_inject_chaos(device_id)
    if fault:
        return fault

    with devices_lock:
        if devices[device_id]["firmware_status"] in ("updating", "verifying"):
            return jsonify({"error": "an upgrade is already in progress"}), 409
        devices[device_id]["firmware_status"] = "updating"

    thread = threading.Thread(
        target=run_firmware_upgrade, args=(device_id, target_version), daemon=True
    )
    thread.start()

    return jsonify({
        "message": "firmware upgrade started",
        "device_id": device_id,
        "target_version": target_version,
    }), 202


@app.route("/chaos", methods=["GET", "POST"])
def configure_chaos():
    """Dev/test-only endpoint to tune failure injection at runtime, e.g.
    {"fail_rate": 0.05, "timeout_rate": 0.02, "disconnect_rate": 0.02,
     "rate_limit_rate": 0.05, "timeout_hang_ms": 8000,
     "min_latency_ms": 10, "max_latency_ms": 50, "down_devices": ["pdu-3"]}
    GET returns the settings plus how often each fault has fired;
    {"reset_counts": true} zeroes those counts."""
    if request.method == "GET":
        with chaos_counts_lock:
            return jsonify({**chaos_state, "fired": dict(chaos_counts)})

    payload = request.get_json(silent=True) or {}

    rates = {f: payload.get(f, chaos_state[f]) for f in FAULTS}
    for fault, rate in rates.items():
        if not isinstance(rate, (int, float)) or isinstance(rate, bool) or not (0 <= rate <= 1):
            return jsonify({"error": f"{fault} must be a number between 0 and 1"}), 400
    if sum(rates.values()) > 1:
        return jsonify({"error": "fault rates must add up to at most 1"}), 400
    for fault, rate in rates.items():
        chaos_state[fault] = float(rate)

    for key in ("timeout_hang_ms", "min_latency_ms", "max_latency_ms"):
        if key in payload:
            chaos_state[key] = max(0, int(payload[key]))

    if "down_devices" in payload:
        down = payload["down_devices"]
        if not isinstance(down, list) or not all(isinstance(d, str) for d in down):
            return jsonify({"error": "down_devices must be a list of device ids"}), 400
        chaos_state["down_devices"] = down

    if payload.get("reset_counts"):
        with chaos_counts_lock:
            for fault in chaos_counts:
                chaos_counts[fault] = 0

    return jsonify(chaos_state)


@app.route("/healthz", methods=["GET"])
def healthz():
    """Simple liveness check - useful once this runs in Docker too."""
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    debug_mode = os.environ.get("SIMULATOR_DEBUG", "false").lower() == "true"
    print("Fake server simulator (v2) running on http://localhost:5001")
    print(f"Devices: {list(devices.keys())}")
    print(f"Debug mode: {debug_mode}")
    app.run(host="0.0.0.0", port=5001, debug=debug_mode)
