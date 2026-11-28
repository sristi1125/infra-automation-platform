# Resilience test results

`scripts/resilience_test.py` runs hundreds of firmware jobs through the
real system (API, Redis queue, worker processes, Postgres, simulator)
while the simulator injects every kind of device fault at once. Partway
through, it kills a worker with no warning and takes one device down
completely. Afterwards it checks the system's guarantees against the job
records in Postgres and the devices' final state.

## Setup

| | |
|---|---|
| Fleet | 20 simulated devices (`SIM_SWITCHES=10 SIM_PDUS=10`) |
| Workers | 8 worker processes, started and managed by the script |
| Jobs | 250 firmware upgrades per run |
| Faults, per device request | 5% 503 error, 2% timeout (hangs 6s, past the client's 5s timeout), 3% dropped connection, 5% rate limited (429 + `Retry-After`) |
| Upgrade failures | 5% of upgrades fail during verification on the device |
| Worker crash | After 83 jobs are accepted, one worker is killed (SIGKILL) and replaced 5s later |
| Device outage | At 125 jobs, one random device fails every request for 40s, then recovers |
| Machine | 4 vCPU Linux container, Python 3.13, Postgres 16, Redis 7 |

```bash
python scripts/resilience_test.py --jobs 250 --workers 8 --json results.json
```

## Results

Two runs, 500 jobs in total.

| | Run 1 | Run 2 |
|---|---|---|
| Jobs succeeded | **250 / 250** | **250 / 250** |
| Faults injected | 244 | 215 |
| &nbsp;&nbsp;503 errors | 74 | 58 |
| &nbsp;&nbsp;rate limited (429) | 73 | 60 |
| &nbsp;&nbsp;dropped connections | 41 | 49 |
| &nbsp;&nbsp;timeouts | 37 | 28 |
| &nbsp;&nbsp;requests to the downed device | 19 | 20 |
| Device calls / retried | 1381 / 238 | 1378 / 210 |
| Jobs that needed a 2nd / 3rd attempt | 10 / 1 | 10 / 1 |
| Circuit breakers opened | 1 (`switch-3`, the downed device) | 1 (`pdu-7`, the downed device) |
| Calls refused instantly by the open circuit | 10 | 16 |
| Job hand-offs by the recovery sweep (retries + crashed worker's job) | 12 | 12 |
| Job duration p50 / p95 | 4.6s / 12.9s | 4.6s / 11.2s |
| Total time | 166s | 149s |

### Guarantees checked (all passed in both runs)

| Guarantee | How it's checked |
|---|---|
| Every accepted job finished | No job left `pending` or `running`; every accepted id is found |
| No device ran two jobs at once | Per device, each job starts after the previous one finished |
| Attempts never exceeded the limit | `attempts <= max_attempts` for every job |
| Devices end on their last successful version | Each device's firmware matches its last successful job's target |
| Failures confined to the device that went down | Any failed job must be on the downed device |
| Circuit opened and refused calls during the outage | Circuit-opened count ≥ 1 and calls refused by the open circuit ≥ 1 |
| Circuit closed again after the device recovered | After the outage, the device's circuit returns to `closed` |

## Reading the results

- **Faults were absorbed in layers.** Most were absorbed by device
  call retries (238 and 210 retried calls). A 429's `Retry-After` was
  honored rather than retrying immediately. When a whole attempt failed
  (e.g. the upgrade failed on the device), the job was retried with
  backoff: 11 jobs per run needed it, 1 needed all three attempts.
- **The killed worker lost nothing.** Its in-flight job stopped
  heartbeating, the recovery sweep in another worker handed it to a new
  attempt, and it completed.
- **The circuit breaker isolated the dead device.** Random faults spread
  across 20 devices never tripped a breaker (that needs 5 consecutive
  failures on one device), which is intended: flaky isn't down. The
  device that really went down tripped its breaker, and further calls
  were refused instantly instead of each waiting through retries. Other
  devices were unaffected, and after the outage a single probe request
  closed the circuit again.
- **409s are expected.** The submitter picks devices at random; a device
  already running a job turns new upgrades away. The 502s are submissions
  whose initial device call failed even after retries (mostly the downed
  device); no job was created for those.
- **p95 job duration (11 to 13s) vs. p50 (4.6s)** is the cost of
  recovery: retried calls, `Retry-After` waits, and jobs that needed a
  second attempt after a backoff.
