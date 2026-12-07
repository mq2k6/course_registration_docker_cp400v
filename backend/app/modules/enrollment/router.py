from typing import Any

from fastapi import APIRouter, Depends, Query
from psycopg import Connection
from pydantic import BaseModel

from ...db import get_conn
from ...security import require_roles
from . import service

router = APIRouter(prefix="/api", tags=["enrollment"])
student_only = require_roles("student")


class EnrollRequest(BaseModel):
    section_id: int


@router.post("/enrollments", status_code=201)
def enroll(body: EnrollRequest, user: dict = Depends(student_only), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    return service.enroll(conn, user["id"], body.section_id)


@router.delete("/enrollments/{section_id}")
def drop(section_id: int, user: dict = Depends(student_only), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    return service.drop(conn, user["id"], section_id)


@router.get("/schedule")
def my_schedule(term: str = Query(..., max_length=10), user: dict = Depends(student_only),
                conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    return service.schedule(conn, user["id"], term)


@router.post("/waitlist", status_code=201)
def join_waitlist(body: EnrollRequest, user: dict = Depends(student_only), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    return service.join_waitlist(conn, user["id"], body.section_id)


@router.delete("/waitlist/{section_id}")
def leave_waitlist(section_id: int, user: dict = Depends(student_only), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    return service.leave_waitlist(conn, user["id"], section_id)
