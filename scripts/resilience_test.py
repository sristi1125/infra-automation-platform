"""
RESILIENCE TEST

Runs hundreds of firmware jobs through the real system while the
simulator injects every kind of device fault at once, and kills a worker
mid-run. Then checks that the system kept its guarantees:

  1. Every accepted job finished (succeeded or failed with a reason):
     nothing stuck in pending/running, nothing lost.
  2. No device ever ran two jobs at the same time.
  3. No job used more attempts than allowed.
  4. Each device ends on the firmware version of its last successful job.

Halfway through, one device goes down completely for a while (an
outage). That checks the circuit breaker's job: isolate the dead device
so its failures don't spread, then let it back in once it recovers:

  5. Jobs failed only on the device that went down.
  6. Its circuit opened, and calls to it were refused without waiting on it.
  7. Once it came back, its circuit closed again.

Faults injected (rates are per device request; see --help to change):
  503 errors, timeouts (hang past the client's 5s timeout), dropped
  connections, 429 rate limiting, and firmware upgrades that fail
  during verification.

Prerequisites: Postgres, Redis, the simulator, and the API running, with
no other workers (this script starts and kills its own). Use a bigger
fleet for throughput: SIM_SWITCHES=10 SIM_PDUS=10 python fake_server.py

    python scripts/resilience_test.py --jobs 250 --workers 8 --json results.json

Exit code is 0 only if every guarantee held.
"""

import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime

import requests

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
TERMINAL = ("succeeded", "failed")


class Api:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["X-API-Key"] = key

    def get(self, path):
        resp = self.session.get(f"{self.url}{path}", timeout=30)
        resp.raise_for_status()
        return resp.json()

    def post(self, path, body):
        return self.session.post(f"{self.url}{path}", json=body, timeout=60)


def start_worker(env):
    return subprocess.Popen(
        [sys.executable, "worker.py"],
        cwd=os.path.join(ROOT, "orchestrator"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def submit_jobs(api, devices, count, on_progress):
    """Keep starting firmware upgrades until `count` are accepted. A device
    that's busy (409) or failing (5xx from the initial device call) is
    skipped for now; the system protecting itself isn't a test failure."""
    accepted, rejections = [], Counter()
    while len(accepted) < count:
        device = random.choice(devices)
        version = f"res-{len(accepted)}-{random.randint(1000, 9999)}"
        resp = api.post(f"/devices/{device}/firmware", {"target_version": version})
        if resp.status_code == 202:
            accepted.append(resp.json()["id"])
            on_progress(len(accepted))
        else:
            rejections[resp.status_code] += 1
            time.sleep(0.05)
    return accepted, rejections


def wait_until_done(api, job_ids, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        by_status = api.get("/metrics/summary")["jobs"]["by_status"]
        if not by_status.get("pending") and not by_status.get("running"):
            break
        time.sleep(2)
    return [api.get(f"/jobs/{job_id}") for job_id in job_ids]


def check_guarantees(jobs, devices_now, outage=None):
    checks = {}

    unfinished = [j["id"] for j in jobs if j["status"] not in TERMINAL]
    checks["every job finished"] = (not unfinished, f"{len(unfinished)} not finished")

    overlaps = []
    by_device = defaultdict(list)
    for j in jobs:
        by_device[j["device_id"]].append(j)
    for device, device_jobs in by_device.items():
        device_jobs.sort(key=lambda j: j["created_at"])
        for a, b in zip(device_jobs, device_jobs[1:]):
            if datetime.fromisoformat(b["created_at"]) < datetime.fromisoformat(a["updated_at"]):
                overlaps.append((device, a["id"], b["id"]))
    checks["no device ran two jobs at once"] = (not overlaps, f"{len(overlaps)} overlapping pairs")

    over = [j["id"] for j in jobs if j["attempts"] > j["max_attempts"]]
    checks["attempts never exceeded the limit"] = (not over, f"{len(over)} over the limit")

    wrong = []
    for device, device_jobs in by_device.items():
        last = device_jobs[-1]
        if last["status"] == "succeeded":
            actual = devices_now[device]["firmware_version"]
            if actual != last["params"]["target_version"]:
                wrong.append((device, actual, last["params"]["target_version"]))
    checks["devices end on their last successful version"] = (not wrong, f"{len(wrong)} mismatched")

    if outage:
        stray = [j["device_id"] for j in jobs if j["status"] == "failed" and j["device_id"] != outage["device"]]
        checks["failures confined to the device that went down"] = (not stray, f"failures on {sorted(set(stray))}")
        checks["circuit opened and refused calls during the outage"] = (
            outage["circuits_opened"] >= 1 and outage["calls_refused"] >= 1,
            f"opened {outage['circuits_opened']}, refused {outage['calls_refused']}",
        )
        checks["circuit closed again after the device recovered"] = (
            outage["final_circuit"] == "closed", f"circuit is {outage['final_circuit']}",
        )
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://localhost:5000")
    parser.add_argument("--simulator", default="http://localhost:5001")
    parser.add_argument("--key", default="dev-operator-key")
    parser.add_argument("--jobs", type=int, default=250)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--fail-rate", type=float, default=0.05, help="503s, and upgrades failing verification")
    parser.add_argument("--timeout-rate", type=float, default=0.02)
    parser.add_argument("--disconnect-rate", type=float, default=0.03)
    parser.add_argument("--rate-limit-rate", type=float, default=0.05)
    parser.add_argument("--no-kill", action="store_true", help="don't kill a worker mid-run")
    parser.add_argument("--outage-seconds", type=float, default=40,
                        help="how long one device is down mid-run (0 to skip)")
    parser.add_argument("--stale-seconds", type=float, default=10,
                        help="worker heartbeat timeout for this run (default 10s, so recovery is quick)")
    parser.add_argument("--drain-timeout", type=float, default=900)
    parser.add_argument("--json", help="write full results here")
    args = parser.parse_args()

    api = Api(args.api, args.key)
    devices = [d["id"] for d in api.get("/devices")]
    chaos = {
        "fail_rate": args.fail_rate,
        "timeout_rate": args.timeout_rate,
        "disconnect_rate": args.disconnect_rate,
        "rate_limit_rate": args.rate_limit_rate,
        "timeout_hang_ms": 6000,   # past the device client's 5s timeout
        "reset_counts": True,
    }
    resp = requests.post(f"{args.simulator}/chaos", json=chaos, timeout=10)
    resp.raise_for_status()
    print(f"Resilience test: {args.jobs} jobs, {len(devices)} devices, {args.workers} workers")
    print(f"Faults per device request: {json.dumps({k: v for k, v in chaos.items() if k.endswith('_rate')})}")

    env = {**os.environ, "STALE_RUNNING_SECONDS": str(args.stale_seconds)}
    workers = [start_worker(env) for _ in range(args.workers)]
    kill_at = None if args.no_kill else args.jobs // 3
    outage_at = args.jobs // 2 if args.outage_seconds > 0 else None
    outage_device = random.choice(devices)
    outage_over = threading.Event()
    events = []

    def run_outage():
        requests.post(f"{args.simulator}/chaos", json={"down_devices": [outage_device]}, timeout=10)
        events.append(f"{outage_device} went down for {args.outage_seconds:.0f}s")
        print(f"  ! {events[-1]}")
        time.sleep(args.outage_seconds)
        requests.post(f"{args.simulator}/chaos", json={"down_devices": []}, timeout=10)
        events.append(f"{outage_device} came back")
        print(f"  ! {events[-1]}")
        outage_over.set()

    def on_progress(n):
        if n == kill_at:
            victim = random.randrange(len(workers))
            workers[victim].kill()   # SIGKILL on Unix, TerminateProcess on Windows
            events.append(f"killed worker {victim} after {n} jobs were accepted")
            print(f"  ! {events[-1]}")

            def replace():
                time.sleep(5)
                workers[victim] = start_worker(env)
                events.append(f"started a replacement for worker {victim}")
                print(f"  ! {events[-1]}")
            threading.Thread(target=replace, daemon=True).start()
        if n == outage_at:
            threading.Thread(target=run_outage, daemon=True).start()
        if n % 50 == 0:
            print(f"  {n} jobs accepted")

    started = time.time()
    try:
        job_ids, rejections = submit_jobs(api, devices, args.jobs, on_progress)
        print("All jobs submitted; waiting for them to finish...")
        jobs = wait_until_done(api, job_ids, args.drain_timeout)
        final_circuit = None
        if outage_at is not None:
            # Make sure the outage is over, then nudge the device: after
            # the cooldown, one probe call is let through and should close
            # the circuit.
            outage_over.wait(args.outage_seconds + 60)
            deadline = time.time() + 90
            while time.time() < deadline:
                api.session.get(f"{api.url}/devices/{outage_device}/status", timeout=30)
                final_circuit = api.get("/metrics/summary")["devices"]["circuits"].get(outage_device, "closed")
                if final_circuit == "closed":
                    break
                time.sleep(2)
    finally:
        requests.post(f"{args.simulator}/chaos",
                      json={**{k: 0 for k in chaos if k.endswith("_rate")}, "down_devices": []}, timeout=10)
        for w in workers:
            if w.poll() is None:
                w.kill()
    elapsed = time.time() - started

    devices_now = {d["id"]: d for d in requests.get(f"{args.simulator}/devices", timeout=10).json()}
    summary = api.get("/metrics/summary")
    faults_fired = requests.get(f"{args.simulator}/chaos", timeout=10).json()["fired"]
    outage = None
    if outage_at is not None:
        outage = {
            "device": outage_device,
            "circuits_opened": summary["devices"]["circuits_opened"],
            "calls_refused": summary["devices"]["blocked"]["circuit_open"],
            "final_circuit": final_circuit,
        }
    checks = check_guarantees(jobs, devices_now, outage)

    statuses = Counter(j["status"] for j in jobs)
    attempts = Counter(j["attempts"] for j in jobs)
    failure_reasons = Counter(
        (j["error"] or "").split(" (gave up")[0] for j in jobs if j["status"] == "failed"
    )
    dev = summary["devices"]

    print(f"\n=== Results ({elapsed:.0f}s) ===")
    print(f"Jobs:        {len(jobs)} accepted, {statuses['succeeded']} succeeded, {statuses['failed']} failed "
          f"({statuses['succeeded'] / len(jobs):.1%} success)")
    print(f"Attempts:    {dict(sorted(attempts.items()))}  (attempts used -> number of jobs)")
    if failure_reasons:
        print(f"Failures:    {dict(failure_reasons)}")
    print(f"Faults:      {faults_fired}  (fired by the simulator)")
    print(f"Device calls: {dev['calls']} total, {dev['retries']} retried, {dev['throttled']} throttled, "
          f"{dev['errors']} errors; circuits opened {dev['circuits_opened']}, "
          f"calls blocked {dev['blocked']}")
    print(f"Recovery:    {summary['jobs']['recovered']} job hand-offs by the recovery sweep")
    print(f"Submissions turned away (device busy or failing): {dict(rejections)}")
    for event in events:
        print(f"Event:       {event}")
    print("\nGuarantees:")
    for name, (ok, detail) in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f" - {detail}"))

    if args.json:
        with open(args.json, "w") as f:
            json.dump({
                "config": vars(args), "devices": len(devices), "elapsed_s": round(elapsed, 1),
                "statuses": statuses, "attempts": attempts, "failure_reasons": failure_reasons,
                "faults_fired": faults_fired, "summary": summary, "rejections": rejections,
                "events": events, "checks": {k: ok for k, (ok, _) in checks.items()},
            }, f, indent=2, default=dict)
        print(f"\nFull results written to {args.json}")

    sys.exit(0 if all(ok for ok, _ in checks.values()) else 1)


if __name__ == "__main__":
    main()
