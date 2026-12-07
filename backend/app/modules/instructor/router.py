from typing import Any

from fastapi import APIRouter, Depends
from psycopg import Connection

from ...db import get_conn
from ...errors import forbidden, not_found
from ...security import require_roles

router = APIRouter(prefix="/api/instructor", tags=["instructor"])
staff = require_roles("instructor", "registrar")


@router.get("/sections")
def my_sections(user: dict = Depends(require_roles("instructor")), conn: Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT s.id AS section_id, c.code AS course, c.title, s.section_code AS section, t.code AS term,
                  s.days, to_char(s.start_time, 'HH24:MI') AS start_time, to_char(s.end_time, 'HH24:MI') AS end_time,
                  s.location, s.capacity, s.enrolled_count, s.status
           FROM sections s JOIN courses c ON c.id = s.course_id JOIN terms t ON t.id = s.term_id
           WHERE s.instructor_id = %s ORDER BY t.code, c.code, s.section_code""",
        (user["id"],),
    ).fetchall()


@router.get("/sections/{section_id}/classlist")
def class_list(section_id: int, user: dict = Depends(staff), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    sec = conn.execute(
        """SELECT s.id, s.instructor_id, c.code AS course, s.section_code AS section, t.code AS term,
                  s.capacity, s.enrolled_count
           FROM sections s JOIN courses c ON c.id = s.course_id JOIN terms t ON t.id = s.term_id WHERE s.id = %s""",
        (section_id,),
    ).fetchone()
    if sec is None:
        raise not_found("Section")
    # Record ownership: instructors may only see class lists for sections they teach.
    if user["role"] == "instructor" and sec["instructor_id"] != user["id"]:
        raise forbidden("You can only view class lists for your own sections")
    students = conn.execute(
        """SELECT st.student_number, u.full_name, u.email, e.enrolled_at, e.source
           FROM enrollments e JOIN students st ON st.user_id = e.student_id JOIN users u ON u.id = e.student_id
           WHERE e.section_id = %s AND e.status = 'enrolled' ORDER BY u.full_name""",
        (section_id,),
    ).fetchall()
    sec.pop("instructor_id")
    return {**sec, "students": students}
