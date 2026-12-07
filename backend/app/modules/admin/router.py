"""IT administrators: runtime health of this instance and its dependencies."""
import time
from typing import Any

from fastapi import APIRouter, Depends
from psycopg import Connection

from ... import cache, db
from ...config import settings
from ...db import get_conn
from ...security import require_roles

router = APIRouter(prefix="/api/admin", tags=["admin"])
STARTED = time.time()


@router.get("/system")
def system(_: dict = Depends(require_roles("admin")), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    counts = conn.execute(
        """SELECT (SELECT count(*) FROM users) AS users,
                  (SELECT count(*) FROM sections WHERE status = 'open') AS open_sections,
                  (SELECT count(*) FROM enrollments WHERE status = 'enrolled') AS active_enrollments,
                  (SELECT count(*) FROM waitlist_entries WHERE status = 'waiting') AS waiting,
                  (SELECT count(*) FROM sections WHERE enrolled_count > capacity) AS over_enrolled_sections,
                  (SELECT pg_size_pretty(pg_database_size(current_database()))) AS database_size"""
    ).fetchone()
    stats = db.pool.get_stats() if db.pool else {}
    return {
        "instance": settings.instance_id,
        "uptime_seconds": int(time.time() - STARTED),
        "cache": cache.status(),
        "db_pool": {k: stats.get(k) for k in ("pool_min", "pool_max", "pool_size", "pool_available", "requests_waiting", "requests_num", "requests_errors", "connections_lost")},
        "data": counts,
    }
