"""
DATABASE CONNECTIONS

A per-process pool of Postgres connections, shared by jobs.py and
audit.py. Opening a connection costs several milliseconds; before the
pool, every query opened its own, and under load the dashboard's fleet
summary spent most of its time just connecting (see docs/load-test.md).

The pool blocks when every connection is in use rather than failing,
because psycopg2's pool raises immediately when exhausted. Size it with
DB_POOL_SIZE (default 10 per process).
"""

import os
import threading
from contextlib import contextmanager

import psycopg2
from psycopg2 import pool

DB_CONFIG = {
    "host": os.environ.get("POSTGRES_HOST", "localhost"),
    "port": os.environ.get("POSTGRES_PORT", "5432"),
    "dbname": os.environ.get("POSTGRES_DB", "infra_automation"),
    "user": os.environ.get("POSTGRES_USER", "infra"),
    "password": os.environ.get("POSTGRES_PASSWORD", "infra_dev_password"),
}
POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", 10))

_lock = threading.Lock()
_pool = None
_pool_pid = None
_slots = threading.BoundedSemaphore(POOL_SIZE)


def _get_pool():
    """Create the pool lazily, and again in a forked child: connections
    must never be shared across processes."""
    global _pool, _pool_pid
    pid = os.getpid()
    if _pool is None or _pool_pid != pid:
        with _lock:
            if _pool is None or _pool_pid != pid:
                _pool = pool.ThreadedConnectionPool(0, POOL_SIZE, **DB_CONFIG)
                _pool_pid = pid
    return _pool


@contextmanager
def get_conn():
    """Borrow a connection; it goes back to the pool afterwards. Anything
    not committed is rolled back, so the next borrower always starts
    with a clean connection."""
    _slots.acquire()
    try:
        p = _get_pool()
        conn = p.getconn()
        broken = False
        try:
            yield conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            broken = True   # e.g. Postgres restarted: don't reuse this one
            raise
        finally:
            if not broken and not conn.closed:
                try:
                    conn.rollback()
                except psycopg2.Error:
                    broken = True
            p.putconn(conn, close=broken or bool(conn.closed))
    finally:
        _slots.release()
