"""Course catalogue: search and detail. Read-heavy, so served through the Redis cache."""
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg_pool import PoolTimeout

from fastapi import APIRouter, Depends, Query, Response
from psycopg import Connection

from ... import cache, db
from ...db import get_conn
from ...errors import not_found
from ...security import current_user

router = APIRouter(prefix="/api", tags=["courses"])

SECTION_COLUMNS = """
    s.id AS section_id, c.code AS course, c.title, c.department, c.credits::float8 AS credits,
    s.section_code AS section, s.days, to_char(s.start_time, 'HH24:MI') AS start_time,
    to_char(s.end_time, 'HH24:MI') AS end_time, s.location, u.full_name AS instructor,
    s.capacity, s.enrolled_count, GREATEST(s.capacity - s.enrolled_count, 0) AS seats_available,
    (SELECT count(*) FROM waitlist_entries w WHERE w.section_id = s.id AND w.status = 'waiting') AS waitlist_length,
    s.status, t.code AS term
"""


def _fresh_or_stale(key: str, query: Callable[[], dict[str, Any]], response: Response) -> dict[str, Any]:
    """Run the DB query and cache it; if the database is unreachable, serve the last known copy."""
    try:
        result = query()
    except (db.DatabaseUnavailable, PoolTimeout, psycopg.OperationalError):
        stale = cache.get_stale(key)
        if stale is None:
            raise
        response.headers["X-Cache"] = "STALE"
        return stale
    cache.set_json(key, result)
    return result


@router.get("/terms")
def terms(_: dict = Depends(current_user), conn: Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT code, name, registration_opens_at, registration_closes_at, drop_deadline,
                  (now() BETWEEN registration_opens_at AND registration_closes_at) AS registration_open
           FROM terms ORDER BY registration_opens_at"""
    ).fetchall()


@router.get("/departments")
def departments(_: dict = Depends(current_user), conn: Connection = Depends(get_conn)) -> list[str]:
    return [r["department"] for r in conn.execute("SELECT DISTINCT department FROM courses ORDER BY 1").fetchall()]


@router.get("/courses")
def search_courses(
    response: Response,
    term: str = Query(..., max_length=10),
    q: str | None = Query(None, max_length=60, description="Matches course code or title"),
    department: str | None = Query(None, max_length=10),
    available_only: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _: dict = Depends(current_user),
) -> dict[str, Any]:
    params = {"term": term, "q": (q or "").strip() or None, "department": department or None,
              "available_only": available_only, "page": page, "page_size": page_size}
    key = cache.make_key("search", params)
    cached, status = cache.get_json(key)
    response.headers["X-Cache"] = status
    if cached is not None:
        return cached

    where = """t.code = %(term)s AND s.status = 'open'
        AND (%(department)s::text IS NULL OR c.department = %(department)s)
        AND (%(q)s::text IS NULL OR c.code ILIKE %(like)s OR c.title ILIKE %(like)s)
        AND (NOT %(available_only)s OR s.enrolled_count < s.capacity)"""
    sql_params = {**params, "like": f"%{params['q']}%" if params["q"] else None,
                  "limit": page_size, "offset": (page - 1) * page_size}

    def query() -> dict[str, Any]:
        # A DB connection is borrowed only on a cache miss, so cached catalogue pages keep
        # working (read-only) even while the database is unavailable.
        with db.connection() as conn:
            total = conn.execute(
                f"SELECT count(*) AS n FROM sections s JOIN courses c ON c.id = s.course_id JOIN terms t ON t.id = s.term_id WHERE {where}",
                sql_params,
            ).fetchone()["n"]
            rows = conn.execute(
                f"""SELECT {SECTION_COLUMNS}
                    FROM sections s JOIN courses c ON c.id = s.course_id JOIN terms t ON t.id = s.term_id
                    LEFT JOIN users u ON u.id = s.instructor_id
                    WHERE {where}
                    ORDER BY c.code, s.section_code LIMIT %(limit)s OFFSET %(offset)s""",
                sql_params,
            ).fetchall()
        return {"total": total, "page": page, "page_size": page_size, "results": rows}

    return _fresh_or_stale(key, query, response)


@router.get("/courses/{code}")
def course_detail(code: str, response: Response, term: str = Query(..., max_length=10),
                  _: dict = Depends(current_user)) -> dict[str, Any]:
    key = cache.make_key("course", {"code": code.upper(), "term": term})
    cached, status = cache.get_json(key)
    response.headers["X-Cache"] = status
    if cached is not None:
        return cached

    def query() -> dict[str, Any]:
        with db.connection() as conn:
            course = conn.execute(
                "SELECT id, code, title, department, description, credits::float8 AS credits FROM courses WHERE code = %s",
                (code.upper(),),
            ).fetchone()
            if course is None:
                raise not_found("Course")
            prereqs = [r["code"] for r in conn.execute(
                """SELECT c.code FROM course_prerequisites p JOIN courses c ON c.id = p.prereq_course_id
                   WHERE p.course_id = %s ORDER BY c.code""", (course["id"],)).fetchall()]
            sections = conn.execute(
                f"""SELECT {SECTION_COLUMNS}
                    FROM sections s JOIN courses c ON c.id = s.course_id JOIN terms t ON t.id = s.term_id
                    LEFT JOIN users u ON u.id = s.instructor_id
                    WHERE c.id = %s AND t.code = %s ORDER BY s.section_code""",
                (course["id"], term),
            ).fetchall()
        course.pop("id")
        result = {**course, "prerequisites": prereqs, "sections": sections}
        return result

    return _fresh_or_stale(key, query, response)
