"""
WORKER PROCESS

This is a separate program from the orchestrator API. It watches the
Redis queue and, whenever a job is enqueued, picks it up and actually
runs it.

Running this as its own process (separate from app.py) is the whole
point: you can run MULTIPLE workers at once, all pulling from the same
shared queue, to process jobs in parallel - something a single
background thread inside the API process could never do safely.

Uses SimpleWorker instead of RQ's default Worker class because the
default relies on os.fork(), which doesn't exist on Windows. SimpleWorker
runs jobs directly in this process instead of forking a subprocess per
job.

Alongside the queue, each worker runs a recovery sweep on a background
thread (see recovery.py): it enqueues retries whose backoff delay has
passed, and takes over jobs whose worker crashed. Every worker sweeps,
so recovery keeps working as long as any one worker is alive.

Run with: python worker.py
"""

import logging
import threading
import time

from rq import SimpleWorker

import jobs
import recovery
from job_queue import QUEUE_NAME, redis_conn, task_queue
from logging_setup import configure_logging

log = logging.getLogger("worker")


def sweep_forever():
    while True:
        try:
            recovery.run_sweep(task_queue)  # logs each job it enqueues
        except Exception:  # keep sweeping through DB/Redis blips
            log.exception("recovery sweep failed; will retry")
        time.sleep(jobs.SWEEP_INTERVAL_SECONDS)


if __name__ == "__main__":
    configure_logging("worker")
    jobs.init_db()
    threading.Thread(target=sweep_forever, daemon=True, name="recovery-sweep").start()

    worker = SimpleWorker([task_queue], connection=redis_conn)
    log.info("worker started", extra={"queue": QUEUE_NAME})
    worker.work()
