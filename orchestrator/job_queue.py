"""
JOB QUEUE

The one Redis queue that firmware jobs travel through. Shared by the API
(enqueues new jobs), workers (consume them), and the recovery sweep
(re-enqueues retries and abandoned jobs).
"""

import os
from redis import Redis
from rq import Queue

redis_conn = Redis(
    host=os.environ.get("REDIS_HOST", "localhost"),
    port=int(os.environ.get("REDIS_PORT", 6379)),
    db=int(os.environ.get("REDIS_DB", 0)),
)

QUEUE_NAME = "firmware_upgrades"
task_queue = Queue(QUEUE_NAME, connection=redis_conn)
