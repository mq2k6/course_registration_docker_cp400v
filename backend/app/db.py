"""PostgreSQL connection pool and transaction helpers.

Connections run in autocommit mode so that every `with conn.transaction():`
block is a real BEGIN/COMMIT (not a savepoint). Locks are therefore held only
for the duration of each short transaction.
"""
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

import psycopg
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from .config import settings

T = TypeVar("T")
log = logging.getLogger("db")

pool: ConnectionPool | None = None


def _new_pool() -> ConnectionPool:
    options = (
        f"-c statement_timeout={settings.db_statement_timeout_ms} "
        f"-c lock_timeout={settings.db_lock_timeout_ms} "
        f"-c application_name=registration-api"
    )
    return ConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        kwargs={"autocommit": True, "row_factory": dict_row, "options": options},
        timeout=settings.db_pool_timeout,           # max wait for a free connection
        check=ConnectionPool.check_connection,      # drop dead connections after a DB failover
        open=False,
        name="registration",
    )


def init_pool() -> ConnectionPool:
    global pool
    pool = _new_pool()
    # Don't block startup if the database is down: readiness probe reports it instead.
    pool.open(wait=False)
    return pool


def close_pool() -> None:
    if pool is not None:
        pool.close()


class DatabaseUnavailable(Exception):
    """Raised instead of waiting when the database is known to be down (circuit open)."""


# Circuit breaker. Once the database is found to be unreachable, requests fail immediately
# (or are served from the stale cache) instead of each waiting for the pool timeout. A single
# background thread probes the database every second; when it answers, a fresh connection
# pool is swapped in (the old pool may be stuck in a long reconnect back-off) and the
# breaker closes.
_db_down = threading.Event()
_monitor_lock = threading.Lock()


def _recovery_monitor() -> None:
    global pool
    while True:
        time.sleep(1)
        if not _probe():
            continue
        old, pool = pool, _new_pool()
        pool.open(wait=False)
        _db_down.clear()
        log.warning("database reachable again: circuit closed, connection pool recreated")
        threading.Thread(target=lambda: old.close(timeout=10), daemon=True).start()
        return


def _trip() -> None:
    with _monitor_lock:
        if _db_down.is_set():
            return
        _db_down.set()
        log.error("database unreachable: circuit opened")
        threading.Thread(target=_recovery_monitor, name="db-recovery", daemon=True).start()


_probe_lock = threading.Lock()


def _probe() -> bool:
    try:
        with psycopg.connect(settings.database_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def mark_down_if_unreachable() -> None:
    """Called when no pooled connection became available, or one broke mid-request.
    Distinguish 'database down' from 'this instance is saturated' with one direct probe:
    only an unreachable database opens the circuit (overload must not cause an outage)."""
    if _db_down.is_set() or not _probe_lock.acquire(blocking=False):
        return  # already open, or another request is probing right now
    try:
        if not _probe():
            _trip()
    finally:
        _probe_lock.release()


def is_down() -> bool:
    return _db_down.is_set()


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    assert pool is not None, "pool not initialised"
    if _db_down.is_set():
        raise DatabaseUnavailable()
    try:
        with pool.connection() as conn:
            yield conn
    except PoolTimeout:
        mark_down_if_unreachable()
        raise


def get_conn() -> Iterator[psycopg.Connection]:
    """FastAPI dependency: borrow a pooled connection for one request."""
    with connection() as conn:
        yield conn


def run_in_tx(conn: psycopg.Connection, fn: Callable[..., T], *args: Any, retries: int = 3) -> T:
    """Run fn(conn, *args) inside a transaction, retrying on deadlock/serialization failure."""
    for attempt in range(retries):
        try:
            with conn.transaction():
                return fn(conn, *args)
        except (pgerr.DeadlockDetected, pgerr.SerializationFailure):
            if attempt == retries - 1:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise RuntimeError("unreachable")


def ping() -> bool:
    """Readiness check: not ready while the circuit is open, otherwise a real query."""
    if pool is None or _db_down.is_set():
        return False
    try:
        with pool.connection(timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False
