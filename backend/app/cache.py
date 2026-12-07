"""Redis cache-aside layer for read-heavy course catalogue queries.

Design rules (see report, "Relational Database and Caching"):
  * Only catalogue reads are cached, with a short TTL. Seat counts shown from cache
    may be a few seconds stale; the enrollment transaction always re-checks seats
    in PostgreSQL under a row lock, so a stale cache can never cause over-enrollment.
  * Redis is optional. If it is unreachable, a circuit breaker skips it for a few
    seconds and requests are served directly from PostgreSQL (degraded, not down).
"""
import hashlib
import json
import logging
import threading
import time
from typing import Any

import redis

from .config import settings

log = logging.getLogger("cache")

_client: redis.Redis | None = None
_open_until = 0.0            # circuit breaker: skip Redis until this monotonic time
_lock = threading.Lock()
BREAKER_SECONDS = 10.0
VERSION_KEY = "catalog:version"


def init_cache() -> None:
    global _client
    if settings.redis_url:
        _client = redis.Redis.from_url(
            settings.redis_url, socket_timeout=0.25, socket_connect_timeout=0.25, decode_responses=True
        )


def _available() -> bool:
    return _client is not None and time.monotonic() >= _open_until


def _trip(exc: Exception) -> None:
    global _open_until
    with _lock:
        if time.monotonic() >= _open_until:
            log.warning("Redis unavailable (%s); bypassing cache for %ss", exc.__class__.__name__, BREAKER_SECONDS)
        _open_until = time.monotonic() + BREAKER_SECONDS


def status() -> str:
    if _client is None:
        return "disabled"
    if not _available():
        return "bypassed (circuit open)"
    try:
        _client.ping()
        return "ok"
    except redis.RedisError as exc:
        _trip(exc)
        return "unreachable"


def make_key(prefix: str, params: dict[str, Any]) -> str:
    digest = hashlib.sha1(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return f"{prefix}:{digest}"


def get_json(key: str) -> tuple[Any | None, str]:
    """Return (value, cache_status) where cache_status is HIT, MISS or BYPASS."""
    if not _available():
        return None, "BYPASS"
    try:
        version = _client.get(VERSION_KEY) or "0"
        raw = _client.get(f"v{version}:{key}")
        return (json.loads(raw), "HIT") if raw is not None else (None, "MISS")
    except redis.RedisError as exc:
        _trip(exc)
        return None, "BYPASS"


STALE_TTL_SECONDS = 600


def set_json(key: str, value: Any, ttl: int | None = None) -> None:
    """Store the fresh copy (short TTL) plus a long-lived 'stale' copy used only if the DB is down."""
    if not _available():
        return
    try:
        version = _client.get(VERSION_KEY) or "0"
        payload = json.dumps(value, default=str)
        pipe = _client.pipeline(transaction=False)
        pipe.set(f"v{version}:{key}", payload, ex=ttl or settings.cache_ttl_seconds)
        pipe.set(f"stale:{key}", payload, ex=STALE_TTL_SECONDS)
        pipe.execute()
    except redis.RedisError as exc:
        _trip(exc)


def get_stale(key: str) -> Any | None:
    """Stale-if-error: last known copy of a catalogue page, served read-only during a DB outage."""
    if not _available():
        return None
    try:
        raw = _client.get(f"stale:{key}")
        return json.loads(raw) if raw is not None else None
    except redis.RedisError as exc:
        _trip(exc)
        return None


def invalidate_catalog() -> None:
    """Called after registrar changes: bumping the version orphans every cached entry."""
    if not _available():
        return
    try:
        _client.incr(VERSION_KEY)
    except redis.RedisError as exc:
        _trip(exc)
