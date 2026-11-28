"""
RECOVERY

Gets jobs moving again after something went wrong: a retry whose backoff
delay has passed, a worker that crashed mid-job, or a job that never
reached a worker. jobs.sweep() decides which jobs need a new attempt
(atomically, so concurrent sweepers never double-enqueue); this module
puts them on the queue.

Runs inside every worker on a timer, on worker startup, and in the API
for a device just before checking whether it's busy.

If enqueueing fails here, the job stays 'pending' and is picked up by a
later sweep once it's been waiting STALE_PENDING_SECONDS.
"""

import jobs
from tasks import run_firmware_upgrade_job

TASKS = {
    "firmware_upgrade": lambda job: (
        run_firmware_upgrade_job,
        (job["id"], job["device_id"], job["params"]["target_version"], job["attempts"]),
    ),
}


def run_sweep(queue, device_id=None):
    """Enqueue every job that needs a new attempt. Returns their ids."""
    enqueued = []
    for job in jobs.sweep(device_id):
        build = TASKS.get(job["action"])
        if build is None:
            continue
        func, args = build(job)
        queue.enqueue(func, *args)
        enqueued.append(job["id"])
    return enqueued
