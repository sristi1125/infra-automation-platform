"""
BACKGROUND TASKS

This is the actual work a worker process runs, picked up from the Redis
queue. Moving this out of app.py means the orchestrator API never does
the slow part itself - it just hands this function's name and arguments
to RQ, and a separate worker process calls it whenever it's free.

Each run is one *attempt* at a job. An attempt can be the first try, a
retry after a failure, or a takeover after the previous attempt's worker
crashed - so it never assumes what state the device is in. It looks:

  - upgrade in progress         -> watch it
  - done at the target version  -> succeeded
  - failed while we watched     -> retry (with backoff) or give up
  - anything else (idle, done at another version, a failure left over
    from an earlier attempt)    -> (re)start the upgrade, then watch

Every database write is scoped to this attempt (see jobs.py), so if this
worker is presumed dead and the job moves on to a new attempt, nothing
this worker does afterwards can overwrite it.
"""

import os
import time

import jobs
from device_client import SimulatorDeviceClient, DeviceClientError

device_client = SimulatorDeviceClient(
    base_url=os.environ.get("SIMULATOR_URL", "http://localhost:5001")
)

WATCH_TIMEOUT_SECONDS = 30
POLL_INTERVAL_SECONDS = 1.0
IN_PROGRESS = ("updating", "verifying")


def _is_transient(error):
    """Device unreachable / overloaded / circuit open / rate limited:
    worth retrying later. Other 4xx (unknown device, bad input) won't
    fix themselves."""
    code = error.status_code
    return code is None or code >= 500 or code == 429


def run_firmware_upgrade_job(job_id, device_id, target_version, attempt=1):
    """Entry point RQ workers call."""
    if not jobs.claim_job(job_id, attempt):
        # Already handled, superseded by a newer attempt, or a stale
        # duplicate delivery from the queue. Nothing to do.
        return

    try:
        _drive_upgrade(job_id, device_id, target_version, attempt)
    except DeviceClientError as e:
        if _is_transient(e):
            jobs.retry_or_fail(job_id, attempt, str(e))
        else:
            jobs.finish_job(job_id, attempt, "failed", error=str(e))


def _drive_upgrade(job_id, device_id, target_version, attempt):
    deadline = time.time() + WATCH_TIMEOUT_SECONDS
    last_heartbeat = time.time()
    saw_in_progress = False

    while time.time() < deadline:
        # Read the device directly: a cached status from before the
        # upgrade started could say "done" and end the job early.
        status = device_client.get_status(device_id, use_cache=False)
        fw_status = status.get("firmware_status")

        if fw_status == "done" and status.get("firmware_version") == target_version:
            jobs.finish_job(job_id, attempt, "succeeded", result=status)
            return

        if fw_status in IN_PROGRESS:
            saw_in_progress = True
        elif fw_status == "failed" and saw_in_progress:
            jobs.retry_or_fail(job_id, attempt, "device reported upgrade failure")
            return
        else:
            try:
                device_client.upgrade_firmware(device_id, target_version)
            except DeviceClientError as e:
                if e.status_code != 409:  # 409: already upgrading - just watch
                    raise
            saw_in_progress = True

        if time.time() - last_heartbeat >= jobs.HEARTBEAT_SECONDS:
            if not jobs.heartbeat(job_id, attempt):
                return  # job moved on to a newer attempt; stop
            last_heartbeat = time.time()

        time.sleep(POLL_INTERVAL_SECONDS)

    jobs.retry_or_fail(job_id, attempt, "timed out waiting for device")
