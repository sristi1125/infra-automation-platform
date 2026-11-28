"""
LOAD TEST

Hammers a running orchestrator the way a busy fleet would: dashboards
polling status, operators toggling power, and a steady stream of firmware
upgrades for the workers to process. Then it waits for the job queue to
drain and reports both sides:

  client side - throughput, latency percentiles and status codes per
                endpoint, as callers experienced them
  server side - the orchestrator's own /metrics/summary: cache hit rate,
                device latency, retries, job success rate and attempts

409 (device already has a job) and 429 (device rate limited) are expected
under load: they're the system protecting devices, not failures. Only 5xx
and connection errors count as errors.

Usage (with the simulator, API and one or more workers running):
    python scripts/load_test.py --duration 60 --readers 20 --operators 4
    python scripts/load_test.py --json results.json
"""

import argparse
import json
import random
import statistics
import sys
import threading
import time
from collections import defaultdict

import requests


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.latencies = defaultdict(list)            # endpoint -> [seconds]
        self.statuses = defaultdict(lambda: defaultdict(int))

    def record(self, endpoint, status, seconds):
        with self.lock:
            self.latencies[endpoint].append(seconds)
            self.statuses[endpoint][status] += 1


def call(session, recorder, endpoint, method, url, **kwargs):
    start = time.perf_counter()
    try:
        resp = session.request(method, url, timeout=30, **kwargs)
        status = resp.status_code
    except requests.RequestException:
        resp, status = None, "conn_error"
    recorder.record(endpoint, status, time.perf_counter() - start)
    return resp


def reader(api, key, devices, recorder, stop):
    """A dashboard: fleet summary now and then, device status often."""
    session = requests.Session()
    session.headers["X-API-Key"] = key
    while not stop.is_set():
        if random.random() < 0.2:
            call(session, recorder, "GET /devices/summary", "GET", f"{api}/devices/summary")
        else:
            device = random.choice(devices)
            call(session, recorder, "GET /devices/<id>/status", "GET", f"{api}/devices/{device}/status")


def operator(api, key, devices, recorder, stop, upgrade_share):
    """An operator: toggles power, and kicks off firmware upgrades."""
    session = requests.Session()
    session.headers["X-API-Key"] = key
    while not stop.is_set():
        device = random.choice(devices)
        if random.random() < upgrade_share:
            version = f"load-{random.randint(1, 10**6)}"
            call(session, recorder, "POST /devices/<id>/firmware", "POST",
                 f"{api}/devices/{device}/firmware", json={"target_version": version})
        else:
            call(session, recorder, "POST /devices/<id>/power", "POST",
                 f"{api}/devices/{device}/power", json={"power": random.choice(["on", "off"])})
        time.sleep(random.uniform(0.05, 0.2))   # people don't click continuously


def wait_for_jobs(api, key, timeout):
    """After the load stops, give workers time to finish what was queued."""
    deadline = time.time() + timeout
    summary = None
    while time.time() < deadline:
        summary = requests.get(f"{api}/metrics/summary", headers={"X-API-Key": key}, timeout=30).json()
        by_status = summary["jobs"]["by_status"]
        if not by_status.get("pending") and not by_status.get("running"):
            return summary, True
        time.sleep(1)
    return summary, False


def client_report(recorder, duration):
    rows = {}
    total = 0
    for endpoint, latencies in sorted(recorder.latencies.items()):
        statuses = recorder.statuses[endpoint]
        errors = sum(n for s, n in statuses.items() if s == "conn_error" or (isinstance(s, int) and s >= 500))
        total += len(latencies)
        rows[endpoint] = {
            "requests": len(latencies),
            "per_second": round(len(latencies) / duration, 1),
            "p50_ms": round(percentile(latencies, 0.5) * 1000, 1),
            "p95_ms": round(percentile(latencies, 0.95) * 1000, 1),
            "p99_ms": round(percentile(latencies, 0.99) * 1000, 1),
            "mean_ms": round(statistics.mean(latencies) * 1000, 1),
            "errors": errors,
            "statuses": {str(k): v for k, v in sorted(statuses.items(), key=lambda kv: str(kv[0]))},
        }
    return {"duration_s": duration, "requests": total, "per_second": round(total / duration, 1), "endpoints": rows}


def print_report(client, server, drained):
    print(f"\n=== Client side: {client['requests']} requests in {client['duration_s']}s "
          f"({client['per_second']}/s) ===")
    print(f"{'endpoint':<32}{'req':>7}{'req/s':>8}{'p50':>9}{'p95':>9}{'p99':>9}{'errors':>8}  statuses")
    for endpoint, r in client["endpoints"].items():
        statuses = " ".join(f"{s}:{n}" for s, n in r["statuses"].items())
        print(f"{endpoint:<32}{r['requests']:>7}{r['per_second']:>8}{r['p50_ms']:>8}ms{r['p95_ms']:>7}ms"
              f"{r['p99_ms']:>7}ms{r['errors']:>8}  {statuses}")

    api, dev, cache, jobs = server["api"], server["devices"], server["status_cache"], server["jobs"]
    print("\n=== Server side (/metrics/summary) ===")
    print(f"API:      {api['requests']} requests, error rate {api['error_rate']}, "
          f"latency p50 {api['latency_ms']['p50']}ms / p95 {api['latency_ms']['p95']}ms")
    print(f"Devices:  {dev['calls']} calls (ok {dev['ok']}, rejected {dev['rejected']}, errors {dev['errors']}), "
          f"{dev['retries']} retries, blocked {dev['blocked']}, "
          f"latency p50 {dev['latency_ms']['p50']}ms / p95 {dev['latency_ms']['p95']}ms")
    print(f"Cache:    hit rate {cache['hit_rate']} ({cache['hits']} hits, {cache['misses']} misses)")
    print(f"Jobs:     {jobs['by_status']}, success rate {jobs['success_rate']}, "
          f"avg attempts {jobs['avg_attempts']}, duration p50 {jobs['duration_s']['p50']}s / "
          f"p95 {jobs['duration_s']['p95']}s, attempt outcomes {jobs['attempt_outcomes']}")
    open_circuits = {d: s for d, s in dev["circuits"].items() if s != "closed"}
    print(f"Circuits: {open_circuits or 'all closed'}")
    if not drained:
        print("\nWARNING: jobs were still pending/running when the drain timeout expired.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://localhost:5000")
    parser.add_argument("--key", default="dev-operator-key", help="operator API key")
    parser.add_argument("--duration", type=float, default=30, help="seconds of load")
    parser.add_argument("--readers", type=int, default=20, help="concurrent dashboard-like clients")
    parser.add_argument("--operators", type=int, default=4, help="concurrent operator-like clients")
    parser.add_argument("--upgrade-share", type=float, default=0.3,
                        help="fraction of operator actions that are firmware upgrades")
    parser.add_argument("--drain-timeout", type=float, default=120, help="seconds to wait for jobs to finish")
    parser.add_argument("--json", help="also write the full results to this file")
    args = parser.parse_args()

    try:
        devices = [d["id"] for d in requests.get(
            f"{args.api}/devices", headers={"X-API-Key": args.key}, timeout=10).json()]
    except requests.RequestException as e:
        sys.exit(f"could not reach the orchestrator at {args.api}: {e}")
    print(f"Load test: {len(devices)} devices, {args.readers} readers, {args.operators} operators, "
          f"{args.duration}s")

    recorder, stop = Recorder(), threading.Event()
    threads = [threading.Thread(target=reader, args=(args.api, args.key, devices, recorder, stop))
               for _ in range(args.readers)]
    threads += [threading.Thread(target=operator,
                                 args=(args.api, args.key, devices, recorder, stop, args.upgrade_share))
                for _ in range(args.operators)]
    for t in threads:
        t.start()
    time.sleep(args.duration)
    stop.set()
    for t in threads:
        t.join()

    print("Load finished; waiting for queued jobs to complete...")
    server, drained = wait_for_jobs(args.api, args.key, args.drain_timeout)
    client = client_report(recorder, args.duration)
    print_report(client, server, drained)

    if args.json:
        with open(args.json, "w") as f:
            json.dump({"config": vars(args), "devices": len(devices), "client": client,
                       "server": server, "jobs_drained": drained}, f, indent=2)
        print(f"\nFull results written to {args.json}")


if __name__ == "__main__":
    main()
