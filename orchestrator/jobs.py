"""
JOB MODEL (Postgres version)

Tracks orchestrator actions (like firmware upgrades) as jobs with an ID,
so we can check "is this done yet?" instead of just firing a request and
hoping for the best.

This now talks to Postgres (running in Docker) instead of SQLite - the
same logic as before, just backed by a real database that can safely
handle multiple processes reading/writing at once, which we'll need
once we introduce a real job queue with multiple workers.
"""

import os
import uuid
import json
import psycopg2
import psycopg2.errors
import psycopg2.extras
from datetime import datetime, timedelta, timezone
from db import get_conn


# --- Retry and recovery settings -------------------------------------------
#
# Each job gets up to JOB_MAX_ATTEMPTS attempts. A failed attempt is
# retried after JOB_RETRY_BASE_SECONDS * 2^(attempt-1) (5s, 10s, ...).
#
# A running attempt touches updated_at every HEARTBEAT_SECONDS. If a job
# has been 'running' without a heartbeat for STALE_RUNNING_SECONDS, its
# worker is presumed dead and the job is handed to a new attempt. A job
# 'pending' (and not waiting on a retry delay) for STALE_PENDING_SECONDS
# never reached a worker, so it's re-enqueued too.
#
# Workers sweep for due retries and stale jobs every SWEEP_INTERVAL_SECONDS.
JOB_MAX_ATTEMPTS = int(os.environ.get("JOB_MAX_ATTEMPTS", 3))
JOB_RETRY_BASE_SECONDS = float(os.environ.get("JOB_RETRY_BASE_SECONDS", 5))
STALE_RUNNING_SECONDS = float(os.environ.get("STALE_RUNNING_SECONDS", 30))
STALE_PENDING_SECONDS = float(os.environ.get("STALE_PENDING_SECONDS", 600))
HEARTBEAT_SECONDS = STALE_RUNNING_SECONDS / 6
SWEEP_INTERVAL_SECONDS = max(0.5, min(STALE_RUNNING_SECONDS / 3, 10))


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    params JSONB,
                    result JSONB,
                    error TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
            """)
            # Retry bookkeeping, added after the table first shipped, so
            # existing databases gain the columns on startup.
            #   attempts     - which attempt currently owns the job. Every
            #                  write from a worker is conditioned on it, so
            #                  a worker presumed dead can't clobber a newer
            #                  attempt if it turns out to be alive.
            #   run_after    - set while a retry is waiting out its delay.
            cur.execute("""
                ALTER TABLE jobs
                    ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 1,
                    ADD COLUMN IF NOT EXISTS max_attempts INT NOT NULL DEFAULT 3,
                    ADD COLUMN IF NOT EXISTS run_after TIMESTAMPTZ
            """)
            # Older databases may already hold several active jobs for one
            # device (from before this guard existed). Keep the newest and
            # fail the rest, or the unique index below can't be built.
            cur.execute("""
                UPDATE jobs SET status = 'failed',
                       error = 'superseded: another active job existed for this device',
                       updated_at = NOW()
                WHERE status IN ('pending', 'running')
                  AND id NOT IN (
                      SELECT DISTINCT ON (device_id) id FROM jobs
                      WHERE status IN ('pending', 'running')
                      ORDER BY device_id, created_at DESC
                  )
            """)
            # The real concurrency guard: Postgres itself refuses a second
            # pending/running job for the same device, so two simultaneous
            # requests can't both get through the "already in progress"
            # check, even across multiple API instances.
            # Serves "latest job per device" (fleet summary) and per-device
            # history without scanning the whole table.
            cur.execute("""
                CREATE INDEX IF NOT EXISTS jobs_device_created
                ON jobs (device_id, created_at DESC)
            """)
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_active_per_device
                ON jobs (device_id) WHERE status IN ('pending', 'running')
            """)
        conn.commit()


class ActiveJobExists(Exception):
    """Raised by create_job when the device already has an active job."""


def _now():
    return datetime.now(timezone.utc)


def create_job(device_id, action, params=None):
    job_id = str(uuid.uuid4())
    now = _now()
    with get_conn() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """INSERT INTO jobs (id, device_id, action, status, params, result, error,
                                        created_at, updated_at, attempts, max_attempts)
                       VALUES (%s, %s, %s, 'pending', %s, NULL, NULL, %s, %s, 1, %s)""",
                    (job_id, device_id, action, json.dumps(params or {}), now, now, JOB_MAX_ATTEMPTS),
                )
            except psycopg2.errors.UniqueViolation:
                conn.rollback()
                raise ActiveJobExists(device_id)
        conn.commit()
    return get_job(job_id)


def delete_job(job_id):
    """Release a claim for a job that never actually started (e.g. the
    device rejected the command), so it doesn't clutter job history."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM jobs WHERE id = %s", (job_id,))
        conn.commit()


def update_job(job_id, status, result=None, error=None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE jobs SET status = %s, result = %s, error = %s, updated_at = %s
                   WHERE id = %s""",
                (status, json.dumps(result) if result is not None else None, error, _now(), job_id),
            )
        conn.commit()
    return get_job(job_id)


def get_job(job_id):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM jobs WHERE id = %s", (job_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return _row_to_dict(row)


def list_jobs(device_id=None, limit=None):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if device_id:
                cur.execute(
                    "SELECT * FROM jobs WHERE device_id = %s ORDER BY created_at DESC LIMIT %s",
                    (device_id, limit),
                )
            else:
                cur.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT %s", (limit,))
            rows = cur.fetchall()
            return [_row_to_dict(r) for r in rows]


def latest_jobs(device_ids):
    """{device_id: most recent job} for many devices in one query, rather
    than one query (and full job history) per device."""
    if not device_ids:
        return {}
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """SELECT DISTINCT ON (device_id) * FROM jobs
                   WHERE device_id = ANY(%s)
                   ORDER BY device_id, created_at DESC""",
                (list(device_ids),),
            )
            return {row["device_id"]: _row_to_dict(row) for row in cur.fetchall()}


def has_active_job_for_device(device_id):
    """True if the device has a pending (including waiting to retry) or
    running job. Run recovery.run_sweep first so dead jobs don't count."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM jobs WHERE device_id = %s AND status IN ('pending', 'running') LIMIT 1",
                (device_id,),
            )
            return cur.fetchone() is not None


# --- Attempt-scoped updates, used by workers ---------------------------------
#
# Each of these only takes effect if `attempt` is still the job's current
# attempt. If a worker stalls long enough to be presumed dead and its job
# is handed to a new attempt, the old worker's writes become no-ops
# instead of overwriting the new attempt's progress (a "fencing token").


def _fenced_update(sql, params):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            updated = cur.rowcount == 1
        conn.commit()
    return updated


def claim_job(job_id, attempt):
    """pending -> running for this attempt. False if the job was already
    claimed, finished, superseded, or is still waiting out a retry delay."""
    return _fenced_update(
        """UPDATE jobs SET status = 'running', updated_at = %s
           WHERE id = %s AND attempts = %s AND status = 'pending' AND run_after IS NULL""",
        (_now(), job_id, attempt),
    )


def heartbeat(job_id, attempt):
    """Tell the sweeper this attempt's worker is alive. False means the
    attempt no longer owns the job and the worker should stop."""
    return _fenced_update(
        "UPDATE jobs SET updated_at = %s WHERE id = %s AND attempts = %s AND status = 'running'",
        (_now(), job_id, attempt),
    )


def finish_job(job_id, attempt, status, result=None, error=None):
    """running -> succeeded/failed for this attempt."""
    return _fenced_update(
        """UPDATE jobs SET status = %s, result = %s, error = %s, run_after = NULL, updated_at = %s
           WHERE id = %s AND attempts = %s AND status = 'running'""",
        (status, json.dumps(result) if result is not None else None, error, _now(), job_id, attempt),
    )


def retry_or_fail(job_id, attempt, error):
    """End this attempt unsuccessfully: schedule the next attempt after a
    backoff delay, or fail the job if it's out of attempts. Returns
    'retrying', 'failed', or None if this attempt no longer owns the job."""
    delay = JOB_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
    now = _now()
    if _fenced_update(
        """UPDATE jobs SET status = 'pending', attempts = attempts + 1, run_after = %s,
                           error = %s, updated_at = %s
           WHERE id = %s AND attempts = %s AND status = 'running' AND attempts < max_attempts""",
        (now + timedelta(seconds=delay), f"attempt {attempt} failed: {error}", now, job_id, attempt),
    ):
        return "retrying"
    if finish_job(job_id, attempt, "failed", error=f"{error} (gave up after {attempt} attempts)"):
        return "failed"
    return None


# --- Recovery sweep -----------------------------------------------------------


def sweep(device_id=None):
    """Find jobs that need a worker and hand each to a new attempt.
    Returns the jobs the caller must enqueue (see recovery.run_sweep).

    - Retries whose delay has passed.
    - Jobs 'running' with no heartbeat for STALE_RUNNING_SECONDS: the
      worker died. Bumping the attempt fences the old worker out.
    - Jobs 'pending' for STALE_PENDING_SECONDS: never reached a worker.
    Abandoned jobs that are out of attempts are failed instead.

    Each step is a single UPDATE ... RETURNING, so if several workers
    sweep at once, Postgres's row locks ensure each job is handed out
    by exactly one of them.
    """
    now = _now()
    stale = """(
        (status = 'running' AND updated_at < %(running_cutoff)s)
        OR (status = 'pending' AND run_after IS NULL AND updated_at < %(pending_cutoff)s)
    )"""
    params = {
        "now": now,
        "running_cutoff": now - timedelta(seconds=STALE_RUNNING_SECONDS),
        "pending_cutoff": now - timedelta(seconds=STALE_PENDING_SECONDS),
        "device_id": device_id,
    }
    device_filter = "AND device_id = %(device_id)s" if device_id is not None else ""
    returning = "RETURNING id, device_id, action, params, attempts"

    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"""
                UPDATE jobs SET status = 'failed', run_after = NULL, updated_at = %(now)s,
                    error = CASE status
                        WHEN 'running' THEN 'abandoned: worker stopped responding (likely crashed); out of attempts'
                        ELSE 'abandoned: never picked up by a worker; out of attempts'
                    END
                WHERE {stale} AND attempts >= max_attempts {device_filter}
            """, params)

            cur.execute(f"""
                UPDATE jobs SET status = 'pending', attempts = attempts + 1, run_after = NULL,
                    updated_at = %(now)s,
                    error = 'attempt ' || attempts || CASE status
                        WHEN 'running' THEN ' abandoned: worker stopped responding (likely crashed)'
                        ELSE ' abandoned: never picked up by a worker'
                    END
                WHERE {stale} AND attempts < max_attempts {device_filter}
                {returning}
            """, params)
            to_enqueue = cur.fetchall()

            cur.execute(f"""
                UPDATE jobs SET run_after = NULL, updated_at = %(now)s
                WHERE status = 'pending' AND run_after <= %(now)s {device_filter}
                {returning}
            """, params)
            to_enqueue += cur.fetchall()
        conn.commit()
    return [dict(r) for r in to_enqueue]


def _row_to_dict(row):
    d = dict(row)
    d["created_at"] = d["created_at"].isoformat() if d["created_at"] else None
    d["updated_at"] = d["updated_at"].isoformat() if d["updated_at"] else None
    if d.get("run_after"):
        d["run_after"] = d["run_after"].isoformat()
    return d

# --- Stats for /metrics ---------------------------------------------------------


def stats():
    """Current job numbers, straight from the source of truth."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, count(*) FROM jobs GROUP BY status")
            by_status = {status: count for status, count in cur.fetchall()}
            cur.execute("SELECT count(*) FROM jobs WHERE status = 'pending' AND run_after IS NOT NULL")
            waiting_retry = cur.fetchone()[0]
            cur.execute("""
                SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM updated_at - created_at)),
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM updated_at - created_at)),
                       avg(attempts)
                FROM jobs WHERE status IN ('succeeded', 'failed')
            """)
            p50, p95, avg_attempts = cur.fetchone()
    return {
        "by_status": by_status,
        "waiting_retry": waiting_retry,
        "duration_seconds": {
            "p50": float(p50) if p50 is not None else None,
            "p95": float(p95) if p95 is not None else None,
        },
        "avg_attempts": float(avg_attempts) if avg_attempts is not None else None,
    }
