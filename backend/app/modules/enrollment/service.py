"""Enrollment, drop and waitlist logic.

Concurrency design (report: "Relational Database and Caching"):
  * Every state change runs in a short PostgreSQL transaction that takes row locks
    in a fixed order: student row -> section row -> waitlist row. A fixed order
    prevents deadlocks between concurrent enrollments, drops and promotions.
  * Locking the SECTION row (SELECT ... FOR UPDATE) serialises all seat changes for
    that section, so the seat check and the seat increment cannot interleave.
  * Locking the STUDENT row serialises one student's requests, so the credit-limit
    and timetable-conflict checks can't be bypassed by firing requests in parallel.
  * The database constraints (enrolled_within_capacity CHECK, one_active_enrollment_per_course
    partial UNIQUE index) are a second line of defence if application code is wrong.
  * When a seat frees up, the waitlist is promoted in separate transactions after the
    drop commits (keeping the lock order). While anyone is waiting, direct enrollment
    is refused so nobody can jump the queue.
"""
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from ... import audit
from ...db import run_in_tx
from ...errors import ApiError, conflict, not_found

SECTION_SQL = """
SELECT s.id, s.course_id, s.term_id, s.section_code, s.days, s.start_time, s.end_time,
       s.capacity, s.enrolled_count, s.status,
       c.code AS course_code, c.title AS course_title, c.credits,
       t.code AS term_code,
       (now() BETWEEN t.registration_opens_at AND t.registration_closes_at) AS registration_open,
       (now() <= t.drop_deadline) AS before_drop_deadline
FROM sections s
JOIN courses c ON c.id = s.course_id
JOIN terms t ON t.id = s.term_id
WHERE s.id = %s
FOR UPDATE OF s
"""


# Same columns without the lock: used for eligibility checks and fast rejection before
# entering the critical section, so the section row is locked for as little time as possible.
SECTION_PEEK_SQL = SECTION_SQL.replace("FOR UPDATE OF s", "")

# Critical section: lock the seat counter and read everything the seat decision needs in one round trip.
SEAT_LOCK_SQL = """
SELECT s.capacity, s.enrolled_count, s.status,
       (now() BETWEEN t.registration_opens_at AND t.registration_closes_at) AS registration_open,
       (SELECT count(*) FROM waitlist_entries w WHERE w.section_id = s.id AND w.status = 'waiting') AS waiting
FROM sections s JOIN terms t ON t.id = s.term_id
WHERE s.id = %s
FOR UPDATE OF s
"""

# Take the seat, bump the counter, notify and audit in ONE statement (one round trip while locked).
TAKE_SEAT_SQL = """
WITH e AS (
    INSERT INTO enrollments (student_id, section_id, course_id, term_id, status, source)
    VALUES (%(student)s, %(section)s, %(course)s, %(term)s, 'enrolled', %(source)s)
    RETURNING id, enrolled_at
), s AS (
    UPDATE sections SET enrolled_count = enrolled_count + 1 WHERE id = %(section)s
), n AS (
    INSERT INTO notifications (user_id, kind, message) VALUES (%(student)s, %(kind)s, %(message)s)
), a AS (
    INSERT INTO audit_log (actor_id, action, entity, entity_id, details)
    VALUES (%(actor)s, %(action)s, 'section', %(section)s::text, %(details)s)
)
SELECT id, enrolled_at FROM e
"""


def label(sec: dict[str, Any]) -> str:
    return f"{sec['course_code']}-{sec['section_code']} ({sec['term_code']})"


def lock_student(conn: Connection, student_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT user_id, has_hold, max_credits FROM students WHERE user_id = %s FOR UPDATE", (student_id,)
    ).fetchone()
    if row is None:
        raise ApiError(403, "NOT_A_STUDENT", "Only student accounts can register for courses")
    return row


def lock_section(conn: Connection, section_id: int) -> dict[str, Any]:
    sec = conn.execute(SECTION_SQL, (section_id,)).fetchone()
    if sec is None:
        raise not_found("Section")
    return sec


# ---------------------------------------------------------------- validation rules
def check_basic(student: dict[str, Any], sec: dict[str, Any]) -> ApiError | None:
    if sec["status"] != "open":
        return conflict("SECTION_CANCELLED", f"{label(sec)} has been cancelled")
    if not sec["registration_open"]:
        return conflict("REGISTRATION_CLOSED", f"Registration for {sec['term_code']} is not open")
    if student["has_hold"]:
        return conflict("REGISTRATION_HOLD", "Your account has a hold; contact the Registrar's Office")
    return None


def check_duplicate(conn: Connection, student_id: int, sec: dict[str, Any]) -> ApiError | None:
    row = conn.execute(
        """SELECT s.section_code FROM enrollments e JOIN sections s ON s.id = e.section_id
           WHERE e.student_id = %s AND e.course_id = %s AND e.term_id = %s AND e.status = 'enrolled'""",
        (student_id, sec["course_id"], sec["term_id"]),
    ).fetchone()
    if row:
        return conflict("ALREADY_ENROLLED", f"You are already enrolled in {sec['course_code']} (section {row['section_code']})")
    return None


def check_prerequisites(conn: Connection, student_id: int, sec: dict[str, Any]) -> ApiError | None:
    missing = [r["code"] for r in conn.execute(
        """SELECT c.code FROM course_prerequisites p JOIN courses c ON c.id = p.prereq_course_id
           WHERE p.course_id = %s AND NOT EXISTS (
               SELECT 1 FROM completed_courses cc WHERE cc.student_id = %s AND cc.course_id = p.prereq_course_id)
           ORDER BY c.code""",
        (sec["course_id"], student_id),
    ).fetchall()]
    if missing:
        return conflict("PREREQUISITES_NOT_MET", f"Missing prerequisites for {sec['course_code']}", {"missing": missing})
    return None


def check_load(conn: Connection, student: dict[str, Any], sec: dict[str, Any]) -> ApiError | None:
    current = conn.execute(
        """SELECT COALESCE(SUM(c.credits), 0) AS credits FROM enrollments e JOIN courses c ON c.id = e.course_id
           WHERE e.student_id = %s AND e.term_id = %s AND e.status = 'enrolled'""",
        (student["user_id"], sec["term_id"]),
    ).fetchone()["credits"]
    if current + sec["credits"] > student["max_credits"]:
        return conflict("CREDIT_LIMIT_EXCEEDED",
                        f"Adding {sec['course_code']} would exceed your {student['max_credits']} credit limit",
                        {"current_credits": float(current), "max_credits": float(student["max_credits"])})
    clash = conn.execute(
        """SELECT c.code, s.section_code FROM enrollments e
           JOIN sections s ON s.id = e.section_id JOIN courses c ON c.id = s.course_id
           WHERE e.student_id = %s AND e.term_id = %s AND e.status = 'enrolled'
             AND s.start_time < %s AND %s < s.end_time
             AND s.days ~ %s
           LIMIT 1""",
        # days is constrained to [MTWRF]+ by the schema, so it is safe as a regex character class
        (student["user_id"], sec["term_id"], sec["end_time"], sec["start_time"], f"[{sec['days']}]"),
    ).fetchone()
    if clash:
        return conflict("TIME_CONFLICT", f"{sec['course_code']} conflicts with {clash['code']}-{clash['section_code']}",
                        {"conflicts_with": f"{clash['code']}-{clash['section_code']}"})
    return None


def eligibility(conn: Connection, student: dict[str, Any], sec: dict[str, Any]) -> ApiError | None:
    return (check_basic(student, sec)
            or check_duplicate(conn, student["user_id"], sec)
            or check_prerequisites(conn, student["user_id"], sec)
            or check_load(conn, student, sec))


def waiting_count(conn: Connection, section_id: int) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM waitlist_entries WHERE section_id = %s AND status = 'waiting'", (section_id,)
    ).fetchone()["n"]


def _take_seat(conn: Connection, student_id: int, sec: dict[str, Any], source: str, actor_id: int | None,
               kind: str, message: str, action: str) -> dict[str, Any]:
    return conn.execute(TAKE_SEAT_SQL, {
        "student": student_id, "section": sec["id"], "course": sec["course_id"], "term": sec["term_id"],
        "source": source, "kind": kind, "message": message, "actor": actor_id, "action": action,
        "details": Jsonb({"course": sec["course_code"], "student_id": student_id, "source": source}),
    }).fetchone()


def _full(sec: dict[str, Any], waiting: int) -> ApiError:
    return conflict("SECTION_FULL", f"{label(sec)} is full; you can join the waitlist",
                    {"capacity": sec["capacity"], "waitlist_length": waiting})


# ---------------------------------------------------------------- enroll
def _enroll_tx(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    # 1. Serialise this student's own requests (credit limit / timetable / duplicate checks).
    student = lock_student(conn, student_id)
    # 2. Validate against an unlocked read of the section. This can only REJECT a request,
    #    never grant a seat, so a slightly stale read is safe and keeps the critical section short.
    sec = conn.execute(SECTION_PEEK_SQL, (section_id,)).fetchone()
    if sec is None:
        raise not_found("Section")
    err = eligibility(conn, student, sec)
    if err:
        raise err
    if sec["enrolled_count"] >= sec["capacity"]:
        raise _full(sec, waiting_count(conn, section_id))      # fast rejection: no lock taken
    # 3. Critical section: lock the section row, re-check seats with fresh values, take the seat.
    seat = conn.execute(SEAT_LOCK_SQL, (section_id,)).fetchone()
    if seat["status"] != "open":
        raise conflict("SECTION_CANCELLED", f"{label(sec)} has been cancelled")
    if not seat["registration_open"]:
        raise conflict("REGISTRATION_CLOSED", f"Registration for {sec['term_code']} is not open")
    if seat["enrolled_count"] >= seat["capacity"]:
        raise _full(sec, seat["waiting"])
    if seat["waiting"] > 0:
        raise conflict("WAITLIST_ACTIVE", f"{label(sec)} has students waiting; join the waitlist instead",
                       {"waitlist_length": seat["waiting"]})
    row = _take_seat(conn, student_id, sec, "direct", student_id, "enrollment_confirmed",
                     f"You are enrolled in {label(sec)}.", "enroll")
    return {"enrollment_id": row["id"], "section_id": section_id, "course": sec["course_code"],
            "section": sec["section_code"], "term": sec["term_code"], "status": "enrolled",
            "enrolled_at": row["enrolled_at"], "seats_remaining": seat["capacity"] - seat["enrolled_count"] - 1}


def enroll(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    try:
        return run_in_tx(conn, _enroll_tx, student_id, section_id)
    except ApiError as exc:
        if exc.code == "WAITLIST_ACTIVE":
            # Self-healing: a seat is free but people are waiting (e.g. an instance crashed
            # mid-promotion). Run the promotion now so the seat goes to the queue.
            promote_waitlist(conn, section_id)
        raise


# ---------------------------------------------------------------- drop
def _drop_tx(conn: Connection, student_id: int, section_id: int, actor_id: int, enforce_deadline: bool) -> dict[str, Any]:
    lock_student(conn, student_id)
    sec = lock_section(conn, section_id)
    enr = conn.execute(
        "SELECT id FROM enrollments WHERE student_id = %s AND section_id = %s AND status = 'enrolled' FOR UPDATE",
        (student_id, section_id),
    ).fetchone()
    if enr is None:
        raise not_found("Active enrollment in this section")
    if enforce_deadline and not sec["before_drop_deadline"]:
        raise conflict("DROP_DEADLINE_PASSED", f"The drop deadline for {sec['term_code']} has passed")
    conn.execute("UPDATE enrollments SET status = 'dropped', dropped_at = now() WHERE id = %s", (enr["id"],))
    conn.execute("UPDATE sections SET enrolled_count = enrolled_count - 1 WHERE id = %s", (section_id,))
    audit.notify(conn, student_id, "course_dropped", f"You dropped {label(sec)}.")
    audit.record(conn, actor_id, "drop", "section", section_id, {"student_id": student_id, "course": sec["course_code"]})
    return {"section_id": section_id, "course": sec["course_code"], "section": sec["section_code"], "status": "dropped"}


def drop(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    result = run_in_tx(conn, _drop_tx, student_id, section_id, student_id, True)
    result["waitlist_promoted"] = len(promote_waitlist(conn, section_id))
    return result


# ---------------------------------------------------------------- waitlist
def _join_tx(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    student = lock_student(conn, student_id)
    sec = lock_section(conn, section_id)
    err = (check_basic(student, sec) or check_duplicate(conn, student_id, sec)
           or check_prerequisites(conn, student_id, sec))
    if err:
        raise err
    waiting = waiting_count(conn, section_id)
    if sec["enrolled_count"] < sec["capacity"] and waiting == 0:
        raise conflict("SEATS_AVAILABLE", f"{label(sec)} has open seats; enroll directly")
    exists = conn.execute(
        "SELECT 1 FROM waitlist_entries WHERE section_id = %s AND student_id = %s AND status = 'waiting'",
        (section_id, student_id),
    ).fetchone()
    if exists:
        raise conflict("ALREADY_WAITLISTED", f"You are already on the waitlist for {label(sec)}")
    entry = conn.execute(
        "INSERT INTO waitlist_entries (section_id, student_id, status) VALUES (%s, %s, 'waiting') RETURNING id",
        (section_id, student_id),
    ).fetchone()
    position = waiting + 1
    audit.notify(conn, student_id, "waitlist_joined", f"You are #{position} on the waitlist for {label(sec)}.")
    audit.record(conn, student_id, "waitlist_join", "section", section_id, {"position": position})
    return {"waitlist_entry_id": entry["id"], "section_id": section_id, "course": sec["course_code"],
            "section": sec["section_code"], "position": position}


def join_waitlist(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    result = run_in_tx(conn, _join_tx, student_id, section_id)
    promote_waitlist(conn, section_id)  # no-op unless a seat is free
    return result


def _leave_tx(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    lock_student(conn, student_id)
    sec = lock_section(conn, section_id)
    row = conn.execute(
        """UPDATE waitlist_entries SET status = 'removed', resolved_at = now(), note = 'left by student'
           WHERE section_id = %s AND student_id = %s AND status = 'waiting' RETURNING id""",
        (section_id, student_id),
    ).fetchone()
    if row is None:
        raise not_found("Waitlist entry")
    audit.record(conn, student_id, "waitlist_leave", "section", section_id, {})
    return {"section_id": section_id, "course": sec["course_code"], "status": "removed"}


def leave_waitlist(conn: Connection, student_id: int, section_id: int) -> dict[str, Any]:
    result = run_in_tx(conn, _leave_tx, student_id, section_id)
    promote_waitlist(conn, section_id)
    return result


def _promote_one_tx(conn: Connection, section_id: int, entry_id: int, student_id: int) -> str:
    student = lock_student(conn, student_id)
    sec = lock_section(conn, section_id)
    front = conn.execute(
        """SELECT id FROM waitlist_entries WHERE section_id = %s AND status = 'waiting'
           ORDER BY created_at, id LIMIT 1 FOR UPDATE""",
        (section_id,),
    ).fetchone()
    if front is None or front["id"] != entry_id:
        return "stale"            # queue changed since we looked; re-read it
    if sec["status"] != "open" or not sec["registration_open"]:
        return "closed"
    if sec["enrolled_count"] >= sec["capacity"]:
        return "no_seat"
    err = eligibility(conn, student, sec)
    if err:
        conn.execute("UPDATE waitlist_entries SET status = 'skipped', resolved_at = now(), note = %s WHERE id = %s",
                     (err.code, entry_id))
        audit.notify(conn, student_id, "waitlist_skipped",
                     f"A seat opened in {label(sec)} but you could not be enrolled: {err.message}.")
        audit.record(conn, None, "waitlist_skip", "section", section_id, {"student_id": student_id, "reason": err.code})
        return "skipped"
    _take_seat(conn, student_id, sec, "waitlist", None, "waitlist_promoted",
               f"A seat opened up: you are now enrolled in {label(sec)}.", "waitlist_promote")
    conn.execute("UPDATE waitlist_entries SET status = 'promoted', resolved_at = now() WHERE id = %s", (entry_id,))
    return "promoted"


def promote_waitlist(conn: Connection, section_id: int) -> list[int]:
    """Fill free seats from the front of the queue. Safe to call any time, from any instance."""
    promoted: list[int] = []
    for _ in range(10_000):
        cand = conn.execute(
            """SELECT id, student_id FROM waitlist_entries WHERE section_id = %s AND status = 'waiting'
               ORDER BY created_at, id LIMIT 1""",
            (section_id,),
        ).fetchone()
        if cand is None:
            break
        outcome = run_in_tx(conn, _promote_one_tx, section_id, cand["id"], cand["student_id"])
        if outcome == "promoted":
            promoted.append(cand["student_id"])
        elif outcome in ("no_seat", "closed"):
            break
    return promoted


# ---------------------------------------------------------------- reads
def schedule(conn: Connection, student_id: int, term_code: str) -> dict[str, Any]:
    enrolled = conn.execute(
        """SELECT s.id AS section_id, c.code AS course, c.title, c.credits::float8 AS credits, s.section_code AS section,
                  s.days, to_char(s.start_time, 'HH24:MI') AS start_time, to_char(s.end_time, 'HH24:MI') AS end_time,
                  s.location, u.full_name AS instructor, e.source, e.enrolled_at
           FROM enrollments e
           JOIN sections s ON s.id = e.section_id JOIN courses c ON c.id = s.course_id
           JOIN terms t ON t.id = e.term_id LEFT JOIN users u ON u.id = s.instructor_id
           WHERE e.student_id = %s AND t.code = %s AND e.status = 'enrolled'
           ORDER BY s.start_time, c.code""",
        (student_id, term_code),
    ).fetchall()
    waitlisted = conn.execute(
        """SELECT w.section_id, c.code AS course, c.title, s.section_code AS section, w.created_at AS joined_at,
                  (SELECT count(*) FROM waitlist_entries w2 WHERE w2.section_id = w.section_id AND w2.status = 'waiting'
                     AND (w2.created_at, w2.id) <= (w.created_at, w.id)) AS position
           FROM waitlist_entries w
           JOIN sections s ON s.id = w.section_id JOIN courses c ON c.id = s.course_id JOIN terms t ON t.id = s.term_id
           WHERE w.student_id = %s AND t.code = %s AND w.status = 'waiting'
           ORDER BY w.created_at""",
        (student_id, term_code),
    ).fetchall()
    return {"term": term_code, "total_credits": sum(r["credits"] for r in enrolled),
            "enrolled": enrolled, "waitlisted": waitlisted}
