# Load test results

`scripts/load_test.py` drives a running system the way a busy fleet would:
dashboards polling device status and the fleet summary, operators toggling
power, and a stream of firmware upgrades for the workers. It then waits for
every queued job to finish and reports latency as callers saw it alongside
the orchestrator's own numbers from `/metrics/summary`.

## Setup

| | |
|---|---|
| Fleet | 20 simulated devices (`SIM_SWITCHES=10 SIM_PDUS=10`) |
| Injected faults | 5% of device calls fail (`CHAOS_FAIL_RATE=0.05`) |
| Orchestrator | 1 API process (Flask dev server, threaded), 3 workers |
| Load | 20 reader clients + 4 operator clients for 60s (30% of operator actions are firmware upgrades) |
| Machine | 4 vCPU Linux container, Python 3.13, Postgres 16, Redis 7, everything on one host |

```bash
python scripts/load_test.py --duration 60 --readers 20 --operators 4 --json results.json
```

## The bottleneck it found

The first run showed `/devices/summary`, the dashboard's main endpoint,
taking **1.1 seconds at the median** while everything else was under 200ms.

The cause was an N+1 query pattern. For each of the 20 devices it ran a
separate query fetching that device's *entire* job history, plus a separate
Redis read for its circuit state, and every query opened a brand-new
Postgres connection (about 7.5ms each, before doing any work). With 20
clients polling, those connection openings queued up.

Fixes:
1. **Connection pool** (`orchestrator/db.py`): connections are reused per
   process instead of opened per query. The pool blocks when exhausted
   rather than failing, and rolls back anything uncommitted before a
   connection is reused.
2. **One query for the latest job of every device** (`DISTINCT ON`), backed
   by a new `(device_id, created_at DESC)` index.
3. **One pipelined Redis round trip** for every device's circuit state.

## Before and after

Same setup, same load, fresh database and Redis each run.

| Client side | Before | After |
|---|---|---|
| Throughput | 82.5 req/s | **312.6 req/s** (3.8×) |
| `GET /devices/summary` p50 / p95 / p99 | 1129 / 1387 / 1496 ms | **207 / 292 / 366 ms** |
| `GET /devices/<id>/status` p50 / p95 / p99 | 58.5 / 145 / 608 ms | **26.1 / 61.0 / 81.9 ms** |
| `POST /devices/<id>/power` p50 / p95 / p99 | 161 / 664 / 771 ms | 210 / 342 / 752 ms |
| `POST /devices/<id>/firmware` p50 / p95 / p99 | 314 / 473 / 531 ms | 524 / 951 / 1031 ms |
| Errors (5xx or connection) | 0 | 0 |

| Server side (`/metrics/summary`) | Before | After |
|---|---|---|
| Status cache hit rate | 82.3% | 95.4% |
| Device call latency p50 / p95 | 16.1 / 47.9 ms | 7.4 / 22.3 ms |
| Device calls (5% fail by design) | 2463, 89 retried | 5134, 71 retried |
| Firmware jobs | 118 succeeded, 0 failed | 94 succeeded, 0 failed |
| Job attempts that needed a retry | 4 | 3 |
| Circuits opened | 0 | 0 |

### Reading the results

- **Every firmware job succeeded** despite the injected 5% device failure
  rate. Transient errors were absorbed by device-call retries; the
  handful of upgrades that failed on the device succeeded on a second
  attempt.
- **409s on firmware requests are the system working**: a device can only
  run one job at a time, so with 4 operators picking from 20 devices, about
  40% of upgrade requests hit a device that was already upgrading.
- **No circuits opened.** 5% random failures never produce 5 consecutive
  failures on one device often enough to matter, which is the intent: the
  breaker is for devices that are down, not flaky.
- **Write latency rose after the fix.** The single API process now handles
  3.8× more requests at once. Firmware requests make several database
  round trips each, and they wait their turn behind the much larger volume
  of reads. The cause is a single Python process serving everything.

## Next scaling step

The API is stateless (all state is in Postgres and Redis), so the next step
is to run several API processes behind a load balancer, e.g.
`gunicorn -w 4 app:app`, instead of the single-process dev server. Workers
already scale the same way: run more of them.
