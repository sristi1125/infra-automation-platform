"""
Tests for job retries and crash recovery.

Three layers:
  1. The recovery sweep and attempt-scoped ("fenced") job updates,
     against the real test database.
  2. The worker task's decisions, against a scripted fake device so each
     scenario is deterministic.
  3. The roadmap milestone end to end: a real worker process is killed
     mid-job with SIGKILL, a second worker takes over, and the job
     finishes on its second attempt.
"""

import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest
import requests

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "orchestrator"))
sys.path.insert(0, os.path.join(ROOT, "simulator"))

import jobs  # noqa: E402
import tasks  # noqa: E402
from device_client import DeviceClientError  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(clean_state):
    yield


def new_job(device_id="switch-1", target="2.0.0"):
    return jobs.create_job(device_id, "firmware_upgrade", {"target_version": target})["id"]


def set_fields(job_id, **fields):
    """Directly set columns, e.g. to backdate updated_at (seconds ago)."""
    sets, params = [], []
    for name, value in fields.items():
        if name == "age_seconds":
            sets.append("updated_at = NOW() - make_interval(secs => %s)")
        elif name == "run_after_in":
            sets.append("run_after = NOW() + make_interval(secs => %s)")
        else:
            sets.append(f"{name} = %s")
        params.append(value)
    with jobs.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = %s", (*params, job_id))
        conn.commit()


def crash(job_id, attempt=1):
    """A worker claimed this attempt, then stopped heartbeating."""
    assert jobs.claim_job(job_id, attempt)
    set_fields(job_id, age_seconds=jobs.STALE_RUNNING_SECONDS + 5)


# --- Recovery sweep -------------------------------------------------------------


def test_sweep_hands_crashed_job_to_next_attempt():
    job_id = new_job()
    crash(job_id)

    [handed_out] = jobs.sweep()

    assert (handed_out["id"], handed_out["attempts"]) == (job_id, 2)
    job = jobs.get_job(job_id)
    assert (job["status"], job["attempts"]) == ("pending", 2)
    assert "attempt 1 abandoned" in job["error"] and "crashed" in job["error"]


def test_sweep_requeues_job_that_never_reached_a_worker():
    job_id = new_job()
    set_fields(job_id, age_seconds=jobs.STALE_PENDING_SECONDS + 5)
    assert [j["id"] for j in jobs.sweep()] == [job_id]
    assert "never picked up" in jobs.get_job(job_id)["error"]


def test_sweep_leaves_healthy_jobs_alone():
    running = new_job("switch-1")
    assert jobs.claim_job(running, 1)                 # heartbeat is fresh
    queued = new_job("pdu-1")
    # Pending longer than the running threshold is fine: it may just be
    # waiting in the queue behind other jobs.
    set_fields(queued, age_seconds=jobs.STALE_RUNNING_SECONDS + 5)

    assert jobs.sweep() == []
    assert jobs.get_job(running)["status"] == "running"
    assert jobs.get_job(queued)["status"] == "pending"


def test_sweep_fails_crashed_job_out_of_attempts():
    job_id = new_job()
    set_fields(job_id, attempts=jobs.JOB_MAX_ATTEMPTS)
    crash(job_id, attempt=jobs.JOB_MAX_ATTEMPTS)

    assert jobs.sweep() == []
    job = jobs.get_job(job_id)
    assert job["status"] == "failed"
    assert "out of attempts" in job["error"]


def test_sweep_releases_retries_only_when_due():
    job_id = new_job()
    assert jobs.claim_job(job_id, 1)
    assert jobs.retry_or_fail(job_id, 1, "boom") == "retrying"

    assert jobs.sweep() == []                         # still in backoff
    set_fields(job_id, run_after_in=-1)               # backoff elapsed
    [due] = jobs.sweep()
    assert (due["id"], due["attempts"]) == (job_id, 2)
    assert jobs.get_job(job_id)["run_after"] is None
    assert jobs.sweep() == []                         # handed out once


def test_sweep_can_be_limited_to_one_device():
    other = new_job("pdu-1")
    crash(other)
    assert jobs.sweep("switch-1") == []
    assert jobs.get_job(other)["status"] == "running"


def test_concurrent_sweeps_hand_out_each_job_once():
    """Every worker sweeps on a timer, so sweeps overlap. Each abandoned
    job must be re-enqueued by exactly one of them."""
    job_id = new_job()
    crash(job_id)

    barrier = threading.Barrier(10)
    handed_out = []
    lock = threading.Lock()

    def sweeper():
        barrier.wait()
        found = jobs.sweep()
        with lock:
            handed_out.extend(found)

    threads = [threading.Thread(target=sweeper) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert [j["id"] for j in handed_out] == [job_id]


# --- Attempt-scoped updates -----------------------------------------------------


def test_job_can_only_be_claimed_once_per_attempt():
    job_id = new_job()
    assert not jobs.claim_job(job_id, 2)              # wrong attempt
    assert jobs.claim_job(job_id, 1)
    assert not jobs.claim_job(job_id, 1)              # duplicate delivery


def test_retry_cannot_be_claimed_before_its_delay():
    job_id = new_job()
    jobs.claim_job(job_id, 1)
    jobs.retry_or_fail(job_id, 1, "boom")
    assert not jobs.claim_job(job_id, 2)


def test_presumed_dead_worker_cannot_overwrite_new_attempt():
    """Worker 1 stalls, gets presumed dead, and attempt 2 takes over. When
    worker 1 wakes up, none of its writes may land."""
    job_id = new_job()
    crash(job_id)
    jobs.sweep()
    assert jobs.claim_job(job_id, 2)

    assert not jobs.heartbeat(job_id, 1)
    assert not jobs.finish_job(job_id, 1, "succeeded")
    assert jobs.retry_or_fail(job_id, 1, "late failure") is None

    job = jobs.get_job(job_id)
    assert (job["status"], job["attempts"]) == ("running", 2)


def test_retry_backoff_doubles():
    job_id = new_job()
    for attempt in (1, 2):
        jobs.claim_job(job_id, attempt)
        before = datetime.now(timezone.utc)
        assert jobs.retry_or_fail(job_id, attempt, "boom") == "retrying"
        run_after = datetime.fromisoformat(jobs.get_job(job_id)["run_after"])
        expected = jobs.JOB_RETRY_BASE_SECONDS * 2 ** (attempt - 1)
        assert abs((run_after - before).total_seconds() - expected) < 1
        set_fields(job_id, run_after=None)


def test_last_attempt_failure_fails_the_job():
    job_id = new_job()
    set_fields(job_id, attempts=jobs.JOB_MAX_ATTEMPTS)
    jobs.claim_job(job_id, jobs.JOB_MAX_ATTEMPTS)
    assert jobs.retry_or_fail(job_id, jobs.JOB_MAX_ATTEMPTS, "boom") == "failed"
    job = jobs.get_job(job_id)
    assert job["status"] == "failed"
    assert f"gave up after {jobs.JOB_MAX_ATTEMPTS} attempts" in job["error"]


def test_existing_jobs_table_gains_retry_columns():
    """Databases created before retries existed get the new columns."""
    with jobs.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE jobs DROP COLUMN attempts, DROP COLUMN max_attempts, DROP COLUMN run_after")
        conn.commit()
    jobs.init_db()
    job = jobs.get_job(new_job())
    assert (job["attempts"], job["max_attempts"], job["run_after"]) == (1, jobs.JOB_MAX_ATTEMPTS, None)


# --- Worker task decisions (scripted device) ------------------------------------


class FakeDevice:
    """Replays a script of firmware statuses, one per poll. upgrade_firmware
    calls are recorded and can switch to a new script, like a real device
    starting an upgrade."""

    def __init__(self, script, on_upgrade=None, version="1.0.0"):
        self.script = list(script)
        self.on_upgrade = on_upgrade
        self.version = version
        self.upgrades = []

    def get_status(self, device_id, use_cache=True):
        assert use_cache is False, "jobs must read the device, not the cache"
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        fw_status, version = step if isinstance(step, tuple) else (step, self.version)
        return {"id": device_id, "firmware_status": fw_status, "firmware_version": version}

    def upgrade_firmware(self, device_id, target_version):
        self.upgrades.append(target_version)
        if self.on_upgrade is not None:
            self.script = list(self.on_upgrade)


@pytest.fixture
def device(monkeypatch):
    monkeypatch.setattr(tasks.time, "sleep", lambda s: None)
    holder = {}

    def use(*args, **kwargs):
        holder["device"] = FakeDevice(*args, **kwargs)
        monkeypatch.setattr(tasks, "device_client", holder["device"])
        return holder["device"]

    return use


def run_task(job_id, attempt=1, target="2.0.0"):
    tasks.run_firmware_upgrade_job(job_id, "switch-1", target, attempt)
    return jobs.get_job(job_id)


def test_watches_upgrade_to_success(device):
    fake = device(["updating", "verifying", ("done", "2.0.0")])
    job = run_task(new_job())
    assert job["status"] == "succeeded"
    assert fake.upgrades == []                         # API already started it


def test_done_at_old_version_is_not_success(device):
    """'done' left over from a previous upgrade must not count: the task
    (re)starts the upgrade and waits for the target version."""
    fake = device([("done", "1.0.0")], on_upgrade=["updating", ("done", "2.0.0")])
    job = run_task(new_job())
    assert job["status"] == "succeeded"
    assert fake.upgrades == ["2.0.0"]


def test_resumed_attempt_finds_upgrade_already_finished(device):
    """Worker crashed after the device finished: the next attempt just
    records the success without touching the device."""
    fake = device([("done", "2.0.0")])
    job_id = new_job()
    crash(job_id)
    jobs.sweep()
    job = run_task(job_id, attempt=2)
    assert (job["status"], job["attempts"]) == ("succeeded", 2)
    assert fake.upgrades == []


def test_upgrade_failure_seen_by_this_attempt_is_retried(device):
    device(["updating", "failed"])
    job = run_task(new_job())
    assert (job["status"], job["attempts"]) == ("pending", 2)
    assert job["run_after"] is not None
    assert "device reported upgrade failure" in job["error"]


def test_failure_left_by_earlier_attempt_restarts_upgrade(device):
    fake = device(["failed"], on_upgrade=["updating", ("done", "2.0.0")])
    job_id = new_job()
    set_fields(job_id, attempts=2)
    job = run_task(job_id, attempt=2)
    assert job["status"] == "succeeded"
    assert fake.upgrades == ["2.0.0"]


@pytest.mark.parametrize("error", [
    DeviceClientError("unreachable"),
    DeviceClientError("device unavailable", status_code=503),
    DeviceClientError("circuit open", status_code=503),
    DeviceClientError("rate limited", status_code=429),
])
def test_transient_device_errors_are_retried(device, error):
    device([error])
    job = run_task(new_job())
    assert (job["status"], job["attempts"]) == ("pending", 2)


def test_permanent_device_errors_fail_immediately(device):
    device([DeviceClientError("unknown device", status_code=404)])
    job = run_task(new_job())
    assert (job["status"], job["attempts"]) == ("failed", 1)


def test_watch_timeout_is_retried(device, monkeypatch):
    monkeypatch.setattr(tasks, "WATCH_TIMEOUT_SECONDS", 0.05)
    device(["updating"])
    job = run_task(new_job())
    assert "timed out" in job["error"]
    assert job["attempts"] == 2


def test_worker_stops_when_job_moves_to_new_attempt(device, monkeypatch):
    """Heartbeat discovers this worker was presumed dead and its job given
    to attempt 2: it stops instead of continuing to drive the device."""
    monkeypatch.setattr(jobs, "HEARTBEAT_SECONDS", 0)
    job_id = new_job()
    polls = []

    def superseded_mid_watch(device_id, use_cache=True):
        polls.append(1)
        if len(polls) == 2:
            set_fields(job_id, age_seconds=jobs.STALE_RUNNING_SECONDS + 5)
            jobs.sweep()
        return {"firmware_status": "updating", "firmware_version": "1.0.0"}

    fake = device(["updating"])
    fake.get_status = superseded_mid_watch
    job = run_task(job_id)

    assert len(polls) == 2
    assert (job["status"], job["attempts"]) == ("pending", 2)


def test_already_claimed_job_is_skipped(device):
    fake = device(["updating"])
    job_id = new_job()
    jobs.claim_job(job_id, 1)
    run_task(job_id)                                   # duplicate delivery
    assert fake.upgrades == []
    assert jobs.get_job(job_id)["status"] == "running"


# --- End to end: kill a worker mid-job -------------------------------------------


SIM_PORT = 5098
SIM_URL = f"http://127.0.0.1:{SIM_PORT}"


@pytest.fixture(scope="module")
def simulator():
    import fake_server
    threading.Thread(
        target=lambda: fake_server.app.run(host="127.0.0.1", port=SIM_PORT, use_reloader=False),
        daemon=True,
    ).start()
    for _ in range(50):
        try:
            requests.get(f"{SIM_URL}/healthz", timeout=0.5)
            return SIM_URL
        except requests.exceptions.ConnectionError:
            time.sleep(0.1)
    pytest.fail("simulator did not start")


def start_worker():
    env = {
        **os.environ,
        "SIMULATOR_URL": SIM_URL,
        "STALE_RUNNING_SECONDS": "2",
        "PYTHONUNBUFFERED": "1",
    }
    return subprocess.Popen(
        [sys.executable, "worker.py"],
        cwd=os.path.join(ROOT, "orchestrator"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def wait_for(predicate, timeout, what):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {what}")


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
def test_killed_worker_job_is_finished_by_another_worker(simulator):
    """Roadmap Phase 3 milestone: kill a worker mid-job, start another,
    and the job completes on a new attempt instead of hanging."""
    from job_queue import task_queue

    device_id = "pdu-1"
    wait_for(
        lambda: requests.get(f"{SIM_URL}/devices/{device_id}/status").json()["firmware_status"]
        not in ("updating", "verifying"),
        15, "simulator to be idle",
    )
    target = f"crash-test-{uuid.uuid4().hex[:8]}"
    job_id = jobs.create_job(device_id, "firmware_upgrade", {"target_version": target})["id"]
    task_queue.enqueue(tasks.run_firmware_upgrade_job, job_id, device_id, target, 1)

    first = start_worker()
    second = None
    try:
        wait_for(lambda: jobs.get_job(job_id)["status"] == "running", 15, "worker 1 to start the job")
        first.send_signal(signal.SIGKILL)
        first.wait(timeout=5)
        assert jobs.get_job(job_id)["status"] == "running"     # orphaned

        second = start_worker()
        job = wait_for(
            lambda: (j := jobs.get_job(job_id))["status"] in ("succeeded", "failed") and j,
            30, "the job to finish on another worker",
        )
    finally:
        for proc in (first, second):
            if proc and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    assert job["status"] == "succeeded"
    assert job["attempts"] == 2
    device = requests.get(f"{SIM_URL}/devices/{device_id}/status").json()
    assert device["firmware_version"] == target


def test_attempt_outcomes_are_counted(device):
    import metrics
    device(["updating", ("done", "2.0.0")])
    run_task(new_job("switch-1"))
    device(["updating", "failed"])
    run_task(new_job("pdu-1"))
    assert metrics.read_counter("job_attempts_total") == {
        'outcome="succeeded"': 1.0,
        'outcome="retrying"': 1.0,
    }


# --- Fleet-wide queries and the connection pool ----------------------------------


def test_latest_jobs_returns_newest_per_device_in_one_query():
    older = new_job("switch-1")
    jobs.update_job(older, "succeeded")
    newer = new_job("switch-1")
    pdu_job = new_job("pdu-1")

    latest = jobs.latest_jobs(["switch-1", "pdu-1", "switch-9"])

    assert latest["switch-1"]["id"] == newer
    assert latest["pdu-1"]["id"] == pdu_job
    assert "switch-9" not in latest            # no jobs yet
    assert jobs.latest_jobs([]) == {}


def test_pool_hands_back_clean_connections():
    """An uncommitted change must not leak to the next borrower."""
    job_id = new_job()
    with jobs.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE jobs SET status = 'failed' WHERE id = %s", (job_id,))
        # no commit
    assert jobs.get_job(job_id)["status"] == "pending"


def test_pool_blocks_instead_of_failing_when_exhausted(monkeypatch):
    """psycopg2's pool raises when empty; ours makes callers wait."""
    import db
    monkeypatch.setattr(db, "_slots", threading.BoundedSemaphore(2))
    held = threading.Event()
    release = threading.Event()

    def hold():
        with db.get_conn():
            held.set()
            release.wait(5)

    holders = [threading.Thread(target=hold) for _ in range(2)]
    for t in holders:
        t.start()
    held.wait(5)

    finished = []
    waiter = threading.Thread(target=lambda: finished.append(jobs.get_job("nope")))
    waiter.start()
    time.sleep(0.3)
    assert not finished                        # waiting, not erroring
    release.set()
    waiter.join(5)
    assert finished == [None]
    for t in holders:
        t.join(5)
