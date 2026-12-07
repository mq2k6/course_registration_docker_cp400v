"""Registrar / academic staff: course offerings, capacities, registration periods."""
import datetime as dt
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from psycopg import Connection
from psycopg import errors as pgerr
from pydantic import BaseModel, Field

from ... import audit, cache
from ...db import run_in_tx
from ...db import get_conn
from ...errors import ApiError, conflict, not_found
from ...security import require_roles
from ..enrollment.service import label, lock_section, promote_waitlist

router = APIRouter(prefix="/api/registrar", tags=["registrar"])
registrar = require_roles("registrar")
DAYS = r"^[MTWRF]{1,5}$"


class CourseCreate(BaseModel):
    code: str = Field(pattern=r"^[A-Z]{2,4}[0-9]{3}[A-Z]?$")
    title: str = Field(min_length=3, max_length=120)
    department: str = Field(pattern=r"^[A-Z]{2,4}$")
    description: str = Field("", max_length=2000)
    credits: Decimal = Field(Decimal("0.5"), gt=0, le=2)
    prerequisites: list[str] = []


class SectionCreate(BaseModel):
    course_code: str
    term_code: str
    section_code: str = Field(pattern=r"^[A-Z0-9]{1,6}$")
    instructor_username: str | None = None
    days: str = Field(pattern=DAYS)
    start_time: dt.time
    end_time: dt.time
    location: str | None = Field(None, max_length=60)
    capacity: int = Field(ge=0, le=2000)


class SectionPatch(BaseModel):
    capacity: int | None = Field(None, ge=0, le=2000)
    status: Literal["cancelled"] | None = None
    location: str | None = Field(None, max_length=60)
    instructor_username: str | None = None


class TermPatch(BaseModel):
    registration_opens_at: dt.datetime | None = None
    registration_closes_at: dt.datetime | None = None
    drop_deadline: dt.datetime | None = None


def _user_id(conn: Connection, username: str | None, role: str) -> int | None:
    if username is None:
        return None
    row = conn.execute("SELECT id FROM users WHERE username = %s AND role = %s", (username, role)).fetchone()
    if row is None:
        raise ApiError(422, "UNKNOWN_INSTRUCTOR", f"No instructor with username {username}")
    return row["id"]


@router.post("/courses", status_code=201)
def create_course(body: CourseCreate, user: dict = Depends(registrar), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    def tx(conn: Connection) -> dict[str, Any]:
        try:
            course = conn.execute(
                """INSERT INTO courses (code, title, department, description, credits)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id, code""",
                (body.code, body.title, body.department, body.description, body.credits),
            ).fetchone()
        except pgerr.UniqueViolation:
            raise conflict("DUPLICATE_COURSE", f"Course {body.code} already exists")
        for code in body.prerequisites:
            pre = conn.execute("SELECT id FROM courses WHERE code = %s", (code,)).fetchone()
            if pre is None:
                raise ApiError(422, "UNKNOWN_PREREQUISITE", f"Prerequisite {code} does not exist")
            conn.execute("INSERT INTO course_prerequisites (course_id, prereq_course_id) VALUES (%s, %s)", (course["id"], pre["id"]))
        audit.record(conn, user["id"], "course_create", "course", body.code, {"prerequisites": body.prerequisites})
        return {"course_id": course["id"], "code": course["code"]}
    result = run_in_tx(conn, tx)
    cache.invalidate_catalog()
    return result


@router.post("/sections", status_code=201)
def create_section(body: SectionCreate, user: dict = Depends(registrar), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    if body.start_time >= body.end_time:
        raise ApiError(422, "INVALID_TIME", "start_time must be before end_time")

    def tx(conn: Connection) -> dict[str, Any]:
        course = conn.execute("SELECT id FROM courses WHERE code = %s", (body.course_code,)).fetchone()
        term = conn.execute("SELECT id FROM terms WHERE code = %s", (body.term_code,)).fetchone()
        if course is None or term is None:
            raise not_found("Course or term")
        instructor_id = _user_id(conn, body.instructor_username, "instructor")
        try:
            row = conn.execute(
                """INSERT INTO sections (course_id, term_id, section_code, instructor_id, days, start_time, end_time, location, capacity)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (course["id"], term["id"], body.section_code, instructor_id, body.days,
                 body.start_time, body.end_time, body.location, body.capacity),
            ).fetchone()
        except pgerr.UniqueViolation:
            raise conflict("DUPLICATE_SECTION", f"Section {body.section_code} already exists for {body.course_code} {body.term_code}")
        audit.record(conn, user["id"], "section_create", "section", row["id"], body.model_dump(mode="json"))
        return {"section_id": row["id"]}
    result = run_in_tx(conn, tx)
    cache.invalidate_catalog()
    return result


@router.patch("/sections/{section_id}")
def update_section(section_id: int, body: SectionPatch, user: dict = Depends(registrar),
                   conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    def tx(conn: Connection) -> dict[str, Any]:
        sec = lock_section(conn, section_id)
        changes: dict[str, Any] = {}
        if body.capacity is not None and body.capacity != sec["capacity"]:
            if body.capacity < sec["enrolled_count"]:
                raise conflict("CAPACITY_BELOW_ENROLLMENT",
                               f"{sec['enrolled_count']} students are enrolled; capacity cannot go below that")
            conn.execute("UPDATE sections SET capacity = %s WHERE id = %s", (body.capacity, section_id))
            changes["capacity"] = {"from": sec["capacity"], "to": body.capacity}
        if body.location is not None:
            conn.execute("UPDATE sections SET location = %s WHERE id = %s", (body.location, section_id))
            changes["location"] = body.location
        if body.instructor_username is not None:
            conn.execute("UPDATE sections SET instructor_id = %s WHERE id = %s",
                         (_user_id(conn, body.instructor_username, "instructor"), section_id))
            changes["instructor"] = body.instructor_username
        if body.status == "cancelled" and sec["status"] != "cancelled":
            dropped = conn.execute(
                """UPDATE enrollments SET status = 'dropped', dropped_at = now()
                   WHERE section_id = %s AND status = 'enrolled' RETURNING student_id""",
                (section_id,),
            ).fetchall()
            waiting = conn.execute(
                """UPDATE waitlist_entries SET status = 'cancelled', resolved_at = now(), note = 'section cancelled'
                   WHERE section_id = %s AND status = 'waiting' RETURNING student_id""",
                (section_id,),
            ).fetchall()
            conn.execute("UPDATE sections SET status = 'cancelled', enrolled_count = 0 WHERE id = %s", (section_id,))
            for r in dropped + waiting:
                audit.notify(conn, r["student_id"], "section_cancelled",
                             f"{label(sec)} has been cancelled by the Registrar's Office.")
            changes["status"] = "cancelled"
            changes["students_dropped"] = len(dropped)
            changes["waitlist_cancelled"] = len(waiting)
        audit.record(conn, user["id"], "section_update", "section", section_id, changes)
        return {"section_id": section_id, "changes": changes}

    result = run_in_tx(conn, tx)
    if "capacity" in result["changes"]:
        result["waitlist_promoted"] = len(promote_waitlist(conn, section_id))
    cache.invalidate_catalog()
    return result


@router.patch("/terms/{code}")
def update_term(code: str, body: TermPatch, user: dict = Depends(registrar), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise ApiError(422, "NO_CHANGES", "Provide at least one date to change")
    sets = ", ".join(f"{name} = %({name})s" for name in fields)   # names come from the pydantic model, not user input

    def tx(conn: Connection) -> dict[str, Any]:
        try:
            row = conn.execute(
                f"""UPDATE terms SET {sets} WHERE code = %(code)s
                    RETURNING code, registration_opens_at, registration_closes_at, drop_deadline""",
                {**fields, "code": code},
            ).fetchone()
        except pgerr.CheckViolation:
            raise ApiError(422, "INVALID_PERIOD", "Registration must open before it closes")
        if row is None:
            raise not_found("Term")
        audit.record(conn, user["id"], "term_update", "term", code, body.model_dump(mode="json", exclude_none=True))
        return row
    result = run_in_tx(conn, tx)
    cache.invalidate_catalog()
    return result


@router.get("/audit")
def audit_log(limit: int = Query(100, ge=1, le=500), action: str | None = None,
              _: dict = Depends(require_roles("registrar", "admin")), conn: Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT a.id, a.created_at, u.username AS actor, a.action, a.entity, a.entity_id, a.details
           FROM audit_log a LEFT JOIN users u ON u.id = a.actor_id
           WHERE (%s::text IS NULL OR a.action = %s) ORDER BY a.id DESC LIMIT %s""",
        (action, action, limit),
    ).fetchall()
