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
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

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
    start_monitor()
    return pool


def close_pool() -> None:
    if pool is not None:
        pool.close()


class DatabaseUnavailable(Exception):
    """Raised instead of waiting when the database is known to be down (circuit open)."""


# Circuit breaker. One background thread per process probes the database every second with a
# direct connection (independent of the pool). After two failed probes in a row the breaker opens:
# the pool is closed, which immediately wakes every request still queued for a connection, and
# all requests fail fast (or are served from the stale cache) instead of each waiting for the
# pool timeout. The same thread keeps probing; when the database answers again a fresh pool is
# swapped in (the old one may be stuck in a long reconnect back-off) and the breaker closes.
# Only an unreachable database opens the circuit: a saturated pool alone never does, so
# overload cannot turn itself into an outage.
PROBE_INTERVAL = 1.0        # seconds between probes
PROBE_RETRY = 0.2           # quick second look after a failed probe
PROBE_FAILURES_TO_TRIP = 2
WAIT_SLICE = 1.0            # longest a queued request goes without re-checking the breaker

_db_down = threading.Event()
_check_now = threading.Event()
_monitor_lock = threading.Lock()
_monitor_started = False


def _probe() -> bool:
    try:
        with psycopg.connect(settings.database_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def _trip() -> None:
    _db_down.set()
    log.error("database unreachable: circuit opened")
    old = pool
    if old is not None:
        # timeout=0: do not wait for the pool's worker threads (they are stuck reconnecting);
        # requests queued for a connection are woken at once with PoolClosed.
        threading.Thread(target=lambda: old.close(timeout=0), daemon=True).start()


def _recover() -> None:
    global pool
    pool = _new_pool()
    pool.open(wait=False)
    _db_down.clear()
    log.warning("database reachable again: circuit closed, connection pool recreated")


def _monitor() -> None:
    failures = 0
    wait = PROBE_INTERVAL
    last_probe = 0.0
    while True:
        _check_now.wait(timeout=wait)
        # Requests may ask for an early probe; never probe more often than every PROBE_RETRY.
        time.sleep(max(0.0, PROBE_RETRY - (time.monotonic() - last_probe)))
        _check_now.clear()
        last_probe = time.monotonic()
        wait = PROBE_INTERVAL
        try:
            if _probe():
                failures = 0
                if _db_down.is_set():
                    _recover()
            else:
                failures += 1
                if not _db_down.is_set():
                    if failures >= PROBE_FAILURES_TO_TRIP:
                        _trip()
                    else:
                        wait = PROBE_RETRY
        except Exception:   # the monitor must never die
            log.exception("database monitor error")


def start_monitor() -> None:
    global _monitor_started
    with _monitor_lock:
        if not _monitor_started:
            _monitor_started = True
            threading.Thread(target=_monitor, name="db-monitor", daemon=True).start()


def mark_down_if_unreachable() -> None:
    """Called when no pooled connection became available, or one broke mid-request.
    Non-blocking: asks the monitor thread to probe right now instead of at its next tick."""
    _check_now.set()


def is_down() -> bool:
    return _db_down.is_set()


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    """Borrow a pooled connection. The wait is done in short slices so that a request queued
    while the database dies is released as soon as the breaker opens, instead of sitting out
    the whole pool timeout."""
    assert pool is not None, "pool not initialised"
    deadline = time.monotonic() + settings.db_pool_timeout
    while True:
        if _db_down.is_set():
            raise DatabaseUnavailable()
        current = pool
        remaining = deadline - time.monotonic()
        try:
            conn = current.getconn(timeout=max(0.05, min(WAIT_SLICE, remaining)))
            break
        except PoolClosed:
            # The breaker opened while this request was queued (or just before it asked).
            raise DatabaseUnavailable() from None
        except PoolTimeout:
            mark_down_if_unreachable()      # saturated or down? have the monitor look right now
            if deadline - time.monotonic() <= 0.05:
                raise
    try:
        yield conn
    finally:
        current.putconn(conn)               # rolls back anything left open; discards broken connections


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
