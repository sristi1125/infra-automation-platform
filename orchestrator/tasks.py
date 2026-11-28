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

import logging
import os
import time

import jobs
import metrics
from device_client import SimulatorDeviceClient, DeviceClientError

log = logging.getLogger(__name__)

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


def _record(outcome, job_id, device_id, attempt, error=None):
    """Log and count how an attempt ended. outcome: succeeded, retrying,
    failed, or None (superseded - a newer attempt owns the job)."""
    outcome = outcome or "superseded"
    metrics.inc("job_attempts_total", {"outcome": outcome})
    level = {"succeeded": logging.INFO, "failed": logging.ERROR}.get(outcome, logging.WARNING)
    fields = {"job_id": job_id, "device_id": device_id, "attempt": attempt, "outcome": outcome}
    if error:
        fields["error"] = error
    log.log(level, f"job attempt {outcome}", extra=fields)


def _finish(job_id, device_id, attempt, status, result=None, error=None):
    done = jobs.finish_job(job_id, attempt, status, result=result, error=error)
    _record(status if done else None, job_id, device_id, attempt, error)


def _retry_or_fail(job_id, device_id, attempt, error):
    _record(jobs.retry_or_fail(job_id, attempt, error), job_id, device_id, attempt, error)


def run_firmware_upgrade_job(job_id, device_id, target_version, attempt=1):
    """Entry point RQ workers call."""
    if not jobs.claim_job(job_id, attempt):
        # Already handled, superseded by a newer attempt, or a stale
        # duplicate delivery from the queue. Nothing to do.
        log.info("job attempt skipped: not claimable", extra={"job_id": job_id, "attempt": attempt})
        return

    log.info(
        "job attempt started",
        extra={"job_id": job_id, "device_id": device_id, "attempt": attempt, "target_version": target_version},
    )
    try:
        _drive_upgrade(job_id, device_id, target_version, attempt)
    except DeviceClientError as e:
        if _is_transient(e):
            _retry_or_fail(job_id, device_id, attempt, str(e))
        else:
            _finish(job_id, device_id, attempt, "failed", error=str(e))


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
            _finish(job_id, device_id, attempt, "succeeded", result=status)
            return

        if fw_status in IN_PROGRESS:
            saw_in_progress = True
        elif fw_status == "failed" and saw_in_progress:
            _retry_or_fail(job_id, device_id, attempt, "device reported upgrade failure")
            return
        else:
            log.info(
                "starting upgrade on device",
                extra={"job_id": job_id, "device_id": device_id, "attempt": attempt, "device_state": fw_status},
            )
            try:
                device_client.upgrade_firmware(device_id, target_version)
            except DeviceClientError as e:
                if e.status_code != 409:  # 409: already upgrading - just watch
                    raise
            saw_in_progress = True

        if time.time() - last_heartbeat >= jobs.HEARTBEAT_SECONDS:
            if not jobs.heartbeat(job_id, attempt):
                # Job moved on to a newer attempt; stop.
                _record(None, job_id, device_id, attempt)
                return
            last_heartbeat = time.time()

        time.sleep(POLL_INTERVAL_SECONDS)

    _retry_or_fail(job_id, device_id, attempt, "timed out waiting for device")
