# Infrastructure Automation Platform

A full-stack platform for automating firmware upgrades, power control, and
resets across a fleet of network devices (switches, PDUs), built like a
real distributed system: a stateless orchestrator API, a Redis-backed job
queue, independently scalable workers, and an Electron desktop dashboard.

It's hardware-free by design. A simulator (`simulator/fake_server.py`)
stands in for real devices, including slow multi-stage firmware upgrades
and injectable failures, so everything can be developed and tested
locally. Swapping in a real device driver means writing a new
`DeviceClient` implementation; the orchestrator doesn't change.

## Demo

![Walkthrough of the dashboard: sign in, live fleet, a firmware upgrade, a device outage isolated by the circuit breaker, recovery, and the audit log](docs/demo/demo.gif)

A real session in the Electron dashboard, against the running API,
workers, and simulator (8 devices, 2 workers). Nothing is mocked.
[Full-quality video (MP4)](docs/demo/demo.mp4).

1. **Sign in** as an operator. Viewers get a read-only dashboard.
2. **Fleet overview, live.** A teammate starts 3 firmware upgrades; workers
   pick them up from the queue and the cards go *updating → succeeded*.
3. **Upgrade a device yourself.** The API queues a job and returns
   immediately; a worker drives the upgrade on the device while the page
   follows along. Then a power toggle, a direct command.
4. **A device goes down.** After 5 consecutive failures its circuit
   breaker opens: the card turns red ("Paused") and calls to it fail fast
   instead of piling up. The rest of the fleet keeps working.
5. **It comes back.** After the cooldown one test request goes through,
   the circuit closes, and the device is back to normal on its own.
6. **Audit log.** Every action, who did it, which device, and the result,
   including the failed calls during the outage.

## Architecture

```
  Dashboard (Electron) ─▶ Orchestrator API (Flask, stateless) ─▶ Redis queue (RQ)
                              :5000                                  │
                                │                                    ▼
                                │                               Worker(s)
                                ▼                                    │
                     Postgres: jobs, audit log                      ▼
                     Redis: queue, sessions,                  DeviceClient
                            status cache,                  (retries, rate limit,
                            rate-limit buckets              circuit breaker)
                                                                    │
                                                                    ▼
                                                     Simulator :5001 → real devices later
```

| Component | Path | What it does |
|---|---|---|
| Orchestrator API | `orchestrator/app.py` | Validates requests, records jobs and audit entries, enqueues long-running work. Never blocks on a firmware upgrade. |
| Worker | `orchestrator/worker.py`, `tasks.py` | Pulls jobs off the queue and drives the upgrade on the device until it finishes. Run as many as you like. |
| Recovery | `orchestrator/recovery.py` | Runs in every worker: re-enqueues due retries and jobs whose worker crashed. |
| Device client | `orchestrator/device_client.py` | The only code that talks to devices. Handles retries, per-device rate limiting (`rate_limiter.py`), circuit breaking (`circuit_breaker.py`), and 5s status caching (`cache.py`). |
| Jobs | `orchestrator/jobs.py` | Job records in Postgres (`pending → running → succeeded / failed`). |
| Auth | `orchestrator/auth.py` | API keys and session tokens, with `viewer` (read-only) and `operator` roles. |
| Audit log | `orchestrator/audit.py` | Who did what, to which device, with what result. |
| Metrics & logs | `orchestrator/metrics.py`, `logging_setup.py` | Counters and latency histograms shared by all processes via Redis; JSON logs with request ids. |
| Database | `orchestrator/db.py` | Per-process Postgres connection pool shared by jobs and the audit log. |
| Dashboard | `dashboard/` | Electron desktop app (React + Vite UI): fleet overview, device detail, audit log, login. |
| Simulator | `simulator/fake_server.py` | Fake switches and PDUs with realistic upgrade timing and chaos injection. |

### How job safety works

- **One active job per device.** A partial unique index in Postgres
  (`jobs_one_active_per_device`) allows only one `pending`/`running` job
  per device. The API claims the device by inserting the job *before*
  touching it, so even simultaneous requests across multiple API instances
  can't both start an upgrade. The loser gets `409`.
- **Jobs retry, and survive worker crashes.** Each job gets up to 3
  attempts (`JOB_MAX_ATTEMPTS`). A failed attempt (device reported failure,
  device unreachable, circuit open, timed out) is retried after a backoff
  of 5s, then 10s. A running attempt sends a heartbeat every few seconds;
  if a worker dies, its job is handed to a new attempt once the heartbeat
  is `STALE_RUNNING_SECONDS` (default 30) old. A job that never reached a
  worker is re-enqueued after `STALE_PENDING_SECONDS` (default 600). Out of
  attempts, the job is marked `failed` with the reason. Every worker runs
  this recovery sweep on a timer, so it keeps working as long as one
  worker is alive.
- **Retries pick up where things left off.** An attempt never assumes the
  device's state: if an upgrade is in progress it watches it, if the
  device is already at the target version it records success, otherwise
  it (re)starts the upgrade. Jobs read the device directly, not the status
  cache, so an old "done" can't end a new upgrade early.
- **A presumed-dead worker can't corrupt a job.** Every write a worker
  makes is conditioned on its attempt number (a fencing token). If a slow
  worker is presumed dead and its job moves to attempt 2, anything the
  old worker writes afterwards is ignored, and its next heartbeat tells
  it to stop. Concurrent sweeps use `UPDATE ... RETURNING`, so each job is
  re-enqueued exactly once.
- **No orphaned jobs.** If the device rejects the command, the claim is
  released. If the queue is unreachable, the job is marked `failed` and
  the API returns `503`.

### How device failures are handled

- **Retries with backoff.** Device calls that fail because the device is
  unreachable, times out, or returns a 5xx error are retried up to 3 times
  (0.5s, 1s, 2s). A 429 is retried after the device's `Retry-After`
  (capped at 5s). Any other 4xx means the device answered and rejected
  the request, so it's returned immediately and never retried.
- **Shared circuit breaker.** After 5 consecutive device failures the
  circuit opens and calls to that device fail fast with `503` instead of
  waiting on timeouts. After a 30s cooldown, exactly one probe request is
  let through: success closes the circuit, failure re-opens it. Breaker
  state lives in Redis, so the API and every worker agree on which
  devices are down. `/devices/summary` reports it, and the dashboard
  shows a "Paused" badge on affected devices.
- **Shared rate limit.** Each device gets a token bucket in Redis (bursts
  of 10, refilling at 2 requests/second) across all processes.
- **Atomic under concurrency.** Breaker and rate-limit updates each run as
  a single Lua script in Redis, so simultaneous callers can't lose
  failure counts, both claim the probe, or overspend tokens. Scripts use
  Redis's clock, so hosts with skewed clocks still agree on timing.

### Observability

- **Metrics shared across processes.** The API and every worker record
  counters and latency histograms into Redis, so one endpoint shows the
  whole system. `GET /metrics` serves them in Prometheus format (plus live
  gauges: queue depth, jobs by status, circuit states). `GET
  /metrics/summary` gives the same numbers digested for people: latency
  percentiles, error rates, cache hit rate, job success rate and attempts.
  Recording a metric never breaks the operation being measured: if Redis
  is down, it's skipped and logged.
- **Structured logs.** Every process logs one JSON object per line with
  fields like `job_id`, `device_id`, `attempt`, `duration_ms`. Each API
  request gets an id, returned in the `X-Request-ID` header and attached
  to its log lines; callers can pass their own.
- **Resilience tested.** `scripts/resilience_test.py` runs 250 firmware
  jobs under injected 503s, timeouts, dropped connections and rate
  limits, kills a worker mid-run, and takes one device down for 40s. In
  two runs, all 500 jobs succeeded, the breaker isolated only the dead
  device, and every guarantee held (no job lost or stuck, no device
  running two jobs at once). Details in
  [`docs/resilience-test.md`](docs/resilience-test.md).
- **Load tested.** `scripts/load_test.py` found the fleet summary endpoint
  taking 1.1s under load (an N+1 query plus a new database connection per
  query). After fixing that and running the API as 4 processes in Docker:
  82 → 529 requests/second, summary p50 1129ms → 95ms, zero errors.
  Full results in [`docs/load-test.md`](docs/load-test.md).

## Running locally

### Prerequisites
- Docker Desktop
- Node.js 20+ (for the dashboard)
- Python 3.11+ (only to run services outside Docker, or the test scripts)

### Option A: everything in Docker (recommended)

```bash
docker compose up --build
```

That starts Postgres, Redis, the simulator (:5001), the API (:5000,
gunicorn with 4 processes) and 2 workers, each waiting for what it depends
on to be healthy. More workers: `docker compose up --build --scale worker=4`.
A bigger simulated fleet: set `SIM_SWITCHES=10` and `SIM_PDUS=10` in the
environment first. Stop with `docker compose down` (add `-v` to also wipe
the database).

Then open the dashboard (a desktop app, so it runs outside Docker):

```bash
cd dashboard && npm install && npm run app
```

### Option B: run the Python services yourself

Useful while changing the backend code. Start only Postgres and Redis in
Docker:

```bash
docker compose up -d postgres redis
```

Install dependencies:

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux
pip install -r orchestrator/requirements.txt
```

Start each service in its own terminal:

```bash
cd simulator && python fake_server.py      # devices on :5001
cd orchestrator && python app.py           # API on :5000 (Flask dev server)
cd orchestrator && python worker.py        # start a second one to see jobs spread out
cd dashboard && npm install && npm run app # dashboard (Electron desktop app)
```

On Windows, `start-all.ps1` does this for the backend in separate windows
(edit `$root` at the top to point at your checkout first).

### Dashboard development

`npm run app` builds the dashboard and opens it in Electron. While working
on the UI, run `npm run dev` in one terminal and `npm run app:dev` in
another: Electron then loads the Vite dev server, so changes appear
instantly. The same UI also works in a browser at http://localhost:5173
while `npm run dev` is running.

The dashboard signs in with a username and password and uses the
session's role: operators can power-cycle, reset, and upgrade devices;
viewers can only look. It never holds an API key. Pages refresh every
2-3 seconds, so upgrades and outages show up as they happen.

It talks to `http://localhost:5000` by default. To point it at an API
elsewhere (e.g. a deployed one), build with
`VITE_API_URL=https://your-api.example.com npm run app`.

### Logs

Logs are JSON lines, which suit log tooling but are hard to read in a
terminal. For readable output set `LOG_FORMAT=text` (PowerShell:
`$env:LOG_FORMAT="text"`) before starting the API and workers, or before
`docker compose up`. In Docker, follow them with
`docker compose logs -f api worker`.

### 4. Try it

Log in to the dashboard with `operator` /
`operator123` (can act) or `viewer` / `viewer123` (read-only). Open a
device to upgrade its firmware and watch the job run.

Or call the API directly with a dev API key:

```bash
curl -H "X-API-Key: dev-operator-key" http://localhost:5000/devices/summary
curl -X POST -H "X-API-Key: dev-operator-key" -H "Content-Type: application/json" -d "{\"target_version\": \"16.11.0001\"}" http://localhost:5000/devices/switch-1/firmware
curl -H "X-API-Key: dev-operator-key" http://localhost:5000/jobs/<job_id>
```

Make devices misbehave to watch retries and the circuit breaker kick in.
The simulator can inject 503 errors, timeouts, dropped connections, and
429 rate limiting, or take a device down entirely:

```bash
curl -X POST -H "Content-Type: application/json" -d "{\"fail_rate\": 0.1, \"timeout_rate\": 0.05, \"disconnect_rate\": 0.05, \"rate_limit_rate\": 0.1}" http://localhost:5001/chaos
curl -X POST -H "Content-Type: application/json" -d "{\"down_devices\": [\"pdu-1\"]}" http://localhost:5001/chaos
curl http://localhost:5001/chaos
```

The last command shows the current settings and how often each fault has
fired. Set the rates back to 0 and `down_devices` to `[]` to stop.

To see crash recovery, run two workers, start a firmware upgrade, and
close the window of the worker that picked it up while the job is
`running`. Within about 30 seconds the other worker takes the job over
as attempt 2 and finishes it.

These are development credentials. Override them with `OPERATOR_API_KEY`,
`VIEWER_API_KEY`, `OPERATOR_PASSWORD`, and `VIEWER_PASSWORD`.

## API

All endpoints except `/health` and `/login` need an `X-API-Key` header or
an `X-Session-Token` header holding a token from `/login`.

| Method | Endpoint | Role | Description |
|---|---|---|---|
| GET | `/health` | none | Liveness check |
| POST | `/login` | none | Exchange username/password for a session token |
| POST | `/logout` | none | End the session in `X-Session-Token` |
| GET | `/devices` | viewer | List devices |
| GET | `/devices/summary` | viewer | Every device's status, latest job, and circuit state (`closed` / `open` / `half_open`) |
| GET | `/devices/<id>/status` | viewer | One device's status (cached 5s) |
| POST | `/devices/<id>/power` | operator | `{"power": "on" \| "off"}` |
| POST | `/devices/batch/power` | operator | `{"device_ids": [...], "power": ...}`, reports per-device results |
| POST | `/devices/<id>/reset` | operator | Reset a device |
| POST | `/devices/<id>/firmware` | operator | `{"target_version": ...}`, returns `202` with a job |
| GET | `/devices/<id>/jobs` | viewer | A device's recent jobs, newest first (`?limit=`, default 10) |
| GET | `/jobs/<job_id>` | viewer | Job status |
| GET | `/audit-log` | viewer | Audit trail, filter with `?device_id=` |
| GET | `/metrics` | viewer | Prometheus metrics |
| GET | `/metrics/summary` | viewer | Key numbers as JSON: latency percentiles, error and cache hit rates, job stats |

To scrape `/metrics` from Prometheus, send the key as a header in the
scrape config (`http_headers`, Prometheus 2.54+).

## Resilience testing

With Postgres, Redis, the simulator (ideally `SIM_SWITCHES=10 SIM_PDUS=10`)
and the API running, and no workers (the script starts its own so it can
kill one):

```bash
python scripts/resilience_test.py --jobs 250 --workers 8
```

It prints what was injected, how the system responded, and PASS/FAIL for
each guarantee, and exits non-zero if any failed. Fault rates, outage
length and worker count are flags (`--help`).

## Load testing

With the simulator, API and workers running (a bigger fleet makes it more
interesting: start the simulator with `SIM_SWITCHES=10 SIM_PDUS=10`):

```bash
python scripts/load_test.py --duration 60 --readers 20 --operators 4
```

It reports per-endpoint throughput and p50/p95/p99 latency as callers
experienced them, waits for queued jobs to finish, then prints the
server's own numbers. See [`docs/load-test.md`](docs/load-test.md) for
results.

## Tests

Postgres and Redis must be running (`docker compose up -d postgres redis`, or the full stack).

```bash
pytest tests/ -v
```

Tests never touch your dev data. They use a separate database,
`infra_automation_test` (created automatically), and Redis DB 15, both
wiped before each test. The orchestrator tests run against the real
simulator over HTTP, not mocks.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_HOST` / `POSTGRES_PORT` | `localhost` / `5432` | Postgres connection |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `infra_automation` / `infra` / `infra_dev_password` | Matches `docker-compose.yml` |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` | `localhost` / `6379` / `0` | Redis connection |
| `SIMULATOR_URL` | `http://localhost:5001` | Where the device client sends requests |
| `JOB_MAX_ATTEMPTS` | `3` | Attempts per job before it's marked failed |
| `JOB_RETRY_BASE_SECONDS` | `5` | Retry delay, doubling each attempt (5s, 10s, ...) |
| `STALE_RUNNING_SECONDS` | `30` | How long without a heartbeat before a running job's worker is presumed dead |
| `STALE_PENDING_SECONDS` | `600` | How long a job can wait to reach a worker before it's re-enqueued |
| `CIRCUIT_FAILURE_THRESHOLD` | `5` | Consecutive device failures before the circuit opens |
| `CIRCUIT_COOLDOWN_SECONDS` | `30` | How long an open circuit waits before probing the device |
| `DB_POOL_SIZE` | `10` | Postgres connections per process |
| `LOG_FORMAT` | `json` | `json`, or `text` for readable local output |
| `LOG_LEVEL` | `INFO` | Minimum log level |
| `SIM_SWITCHES` / `SIM_PDUS` | `1` / `1` | Simulator fleet size |
| `CHAOS_FAIL_RATE`, `CHAOS_TIMEOUT_RATE`, `CHAOS_DISCONNECT_RATE`, `CHAOS_RATE_LIMIT_RATE` | `0` | Simulator fault rates at startup (also settable via `/chaos`) |
| `DASHBOARD_ORIGINS` | `http://localhost:5173,app://dashboard` | Origins allowed to call the API (browser dev server, Electron app) |

## Roadmap

See `roadmap.md` for the phased plan and the system-design questions this
project is built to answer.
