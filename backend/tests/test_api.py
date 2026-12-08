"""Functional, security and concurrency tests for the registration API."""
import datetime as dt
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from app import cache, db
from app.modules.enrollment import service
from conftest import auth, make_section, next_slot


def code(r) -> str:
    return r.json()["error"]["code"]


def user_id(client, username: str) -> int:
    return client.get("/api/auth/me", headers=auth(client, username)).json()["id"]


# ---------------------------------------------------------------- authentication / authorization
def test_login_rejects_bad_password(client):
    r = client.post("/api/auth/login", json={"username": "student1", "password": "wrong"})
    assert r.status_code == 401 and code(r) == "INVALID_CREDENTIALS"
    r = client.post("/api/auth/login", json={"username": "nobody", "password": "wrong"})
    assert r.status_code == 401 and code(r) == "INVALID_CREDENTIALS"


def test_protected_routes_require_valid_token(client):
    assert client.get("/api/courses?term=2027W").status_code == 401
    r = client.get("/api/courses?term=2027W", headers={"Authorization": "Bearer not-a-real-token"})
    assert r.status_code == 401 and code(r) == "INVALID_TOKEN"


def test_role_based_access(client):
    student = auth(client, "student1")
    assert client.post("/api/registrar/courses", headers=student, json={}).status_code == 403
    assert client.get("/api/admin/system", headers=student).status_code == 403
    assert client.get("/api/registrar/audit", headers=auth(client, "instructor1")).status_code == 403
    assert client.post("/api/enrollments", headers=auth(client, "registrar"), json={"section_id": 1}).status_code == 403
    r = client.get("/api/admin/system", headers=auth(client, "itadmin"))
    assert r.status_code == 200 and r.json()["data"]["over_enrolled_sections"] == 0


# ---------------------------------------------------------------- catalogue + cache
def test_search_filters_and_cache(client):
    h = auth(client, "student1")
    r1 = client.get("/api/courses?term=2027W&department=CP&q=cloud", headers=h)
    assert r1.status_code == 200
    assert [row["course"] for row in r1.json()["results"]] == ["CP400V"]
    r2 = client.get("/api/courses?term=2027W&department=CP&q=cloud", headers=h)
    assert r2.headers["X-Cache"] == "HIT" and r2.json() == r1.json()
    detail = client.get("/api/courses/CP400V?term=2027W", headers=h).json()
    assert detail["prerequisites"] == ["CP317", "CP372"]


def test_registrar_change_invalidates_cache(client):
    h = auth(client, "student1")
    client.get("/api/courses?term=2027W&department=TS", headers=h)
    assert client.get("/api/courses?term=2027W&department=TS", headers=h).headers["X-Cache"] == "HIT"
    _, new_code = make_section(client, capacity=10)
    r = client.get("/api/courses?term=2027W&department=TS", headers=h)
    assert r.headers["X-Cache"] == "MISS"
    assert new_code in {row["course"] for row in r.json()["results"]}


def test_redis_outage_degrades_to_database(client, monkeypatch):
    import redis
    monkeypatch.setattr(cache, "_client", redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.1))
    monkeypatch.setattr(cache, "_open_until", 0.0)
    r = client.get("/api/courses?term=2027W&q=CP1", headers=auth(client, "student1"))
    assert r.status_code == 200 and r.headers["X-Cache"] == "BYPASS" and r.json()["total"] > 0
    monkeypatch.setattr(cache, "_open_until", 0.0)


def test_database_outage_serves_stale_catalogue_and_fails_writes_fast(client, monkeypatch):
    h = auth(client, "student1")
    url = "/api/courses?term=2027W&department=MA"
    assert client.get(url, headers=h).status_code == 200      # warm the cache
    cache.invalidate_catalog()                                  # fresh copy gone; stale copy remains

    def down():
        raise db.DatabaseUnavailable()
    monkeypatch.setattr(db, "connection", lambda: down())
    r = client.get(url, headers=h)
    assert r.status_code == 200 and r.headers["X-Cache"] == "STALE" and r.json()["total"] > 0
    r = client.get("/api/courses?term=2027W&department=ZZ", headers=h)
    assert r.status_code == 503 and code(r) == "DB_UNAVAILABLE" and r.headers["Retry-After"]


def test_breaker_opens_without_waiting_for_pool_timeout_and_recovers(client, monkeypatch):
    """The monitor thread notices an unreachable database on its own; requests then fail in
    milliseconds (not after the 5 s pool timeout) and service resumes once the probe succeeds."""
    import time
    body = {"username": "student1", "password": "Password123!"}
    assert client.post("/api/auth/login", json=body).status_code == 200
    monkeypatch.setattr(db, "_probe", lambda: False)
    deadline = time.monotonic() + 4
    while not db.is_down() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert db.is_down(), "breaker did not open within 4 s"
    t0 = time.perf_counter()
    r = client.post("/api/auth/login", json=body)
    assert r.status_code == 503 and code(r) == "DB_UNAVAILABLE" and r.headers["Retry-After"]
    assert time.perf_counter() - t0 < 0.5
    monkeypatch.undo()
    deadline = time.monotonic() + 5
    while db.is_down() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not db.is_down(), "breaker did not close within 5 s"
    assert client.post("/api/auth/login", json=body).status_code == 200


# ---------------------------------------------------------------- enrollment rules
def test_enroll_and_duplicate(client, student_pool):
    s = auth(client, student_pool())
    sid, _ = make_section(client, capacity=5)
    r = client.post("/api/enrollments", headers=s, json={"section_id": sid})
    assert r.status_code == 201 and r.json()["seats_remaining"] == 4
    r = client.post("/api/enrollments", headers=s, json={"section_id": sid})
    assert r.status_code == 409 and code(r) == "ALREADY_ENROLLED"


def test_prerequisites(client, student_pool):
    sid, _ = make_section(client, capacity=5, prerequisites=["CP104"])
    fresh = auth(client, "student4")             # 1st-year student: no completed courses
    r = client.post("/api/enrollments", headers=fresh, json={"section_id": sid})
    assert r.status_code == 409 and code(r) == "PREREQUISITES_NOT_MET"
    assert r.json()["error"]["details"]["missing"] == ["CP104"]
    r = client.post("/api/enrollments", headers=auth(client, "student1"), json={"section_id": sid})  # 4th year
    assert r.status_code == 201


def test_time_conflict(client, student_pool):
    s = auth(client, student_pool())
    a, _ = make_section(client, capacity=5, slot=("MW", "08:00", "09:20"))
    clash, _ = make_section(client, capacity=5, slot=("W", "09:00", "10:00"))
    other_day, _ = make_section(client, capacity=5, slot=("TR", "08:00", "09:20"))
    assert client.post("/api/enrollments", headers=s, json={"section_id": a}).status_code == 201
    r = client.post("/api/enrollments", headers=s, json={"section_id": clash})
    assert r.status_code == 409 and code(r) == "TIME_CONFLICT"
    assert client.post("/api/enrollments", headers=s, json={"section_id": other_day}).status_code == 201


def test_credit_limit(client, student_pool):
    s = auth(client, student_pool())
    sections = [make_section(client, capacity=5)[0] for _ in range(6)]
    for sid in sections[:5]:
        assert client.post("/api/enrollments", headers=s, json={"section_id": sid}).status_code == 201
    r = client.post("/api/enrollments", headers=s, json={"section_id": sections[5]})
    assert r.status_code == 409 and code(r) == "CREDIT_LIMIT_EXCEEDED"


def test_hold_and_closed_registration(client):
    sid, _ = make_section(client, capacity=5)
    r = client.post("/api/enrollments", headers=auth(client, "student50"), json={"section_id": sid})
    assert r.status_code == 409 and code(r) == "REGISTRATION_HOLD"
    spring, _ = make_section(client, capacity=5, term="2027S")
    r = client.post("/api/enrollments", headers=auth(client, "student1"), json={"section_id": spring})
    assert r.status_code == 409 and code(r) == "REGISTRATION_CLOSED"


def test_drop_deadline(client, student_pool):
    s = auth(client, student_pool())
    reg = auth(client, "registrar")
    sid, _ = make_section(client, capacity=5)
    assert client.post("/api/enrollments", headers=s, json={"section_id": sid}).status_code == 201
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat()
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)).isoformat()
    assert client.patch("/api/registrar/terms/2027W", headers=reg, json={"drop_deadline": past}).status_code == 200
    try:
        r = client.delete(f"/api/enrollments/{sid}", headers=s)
        assert r.status_code == 409 and code(r) == "DROP_DEADLINE_PASSED"
    finally:
        client.patch("/api/registrar/terms/2027W", headers=reg, json={"drop_deadline": future})
    assert client.delete(f"/api/enrollments/{sid}", headers=s).status_code == 200


# ---------------------------------------------------------------- waitlist
def test_waitlist_promotion_on_drop_and_capacity_increase(client, student_pool):
    a, b, c = (auth(client, student_pool()) for _ in range(3))
    sid, _ = make_section(client, capacity=1)
    assert client.post("/api/enrollments", headers=a, json={"section_id": sid}).status_code == 201
    r = client.post("/api/enrollments", headers=b, json={"section_id": sid})
    assert r.status_code == 409 and code(r) == "SECTION_FULL"
    assert client.post("/api/waitlist", headers=b, json={"section_id": sid}).json()["position"] == 1
    assert client.post("/api/waitlist", headers=c, json={"section_id": sid}).json()["position"] == 2

    r = client.delete(f"/api/enrollments/{sid}", headers=a)
    assert r.status_code == 200 and r.json()["waitlist_promoted"] == 1
    sched_b = client.get("/api/schedule?term=2027W", headers=b).json()
    assert sid in [e["section_id"] for e in sched_b["enrolled"]]
    assert client.get("/api/notifications", headers=b).json()[0]["kind"] == "waitlist_promoted"
    sched_c = client.get("/api/schedule?term=2027W", headers=c).json()
    assert sched_c["waitlisted"][0]["position"] == 1

    r = client.patch(f"/api/registrar/sections/{sid}", headers=auth(client, "registrar"), json={"capacity": 2})
    assert r.status_code == 200 and r.json()["waitlist_promoted"] == 1
    assert sid in [e["section_id"] for e in client.get("/api/schedule?term=2027W", headers=c).json()["enrolled"]]


def test_waitlist_cannot_be_jumped_and_self_heals(client, student_pool, db_url):
    a, b, late = (student_pool() for _ in range(3))
    sid, _ = make_section(client, capacity=1)
    assert client.post("/api/enrollments", headers=auth(client, a), json={"section_id": sid}).status_code == 201
    assert client.post("/api/waitlist", headers=auth(client, b), json={"section_id": sid}).status_code == 201
    # Simulate an instance crashing after a drop committed but before promotion ran.
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("UPDATE enrollments SET status = 'dropped' WHERE section_id = %s", (sid,))
        conn.execute("UPDATE sections SET enrolled_count = 0 WHERE id = %s", (sid,))
    r = client.post("/api/enrollments", headers=auth(client, late), json={"section_id": sid})
    assert r.status_code == 409 and code(r) == "WAITLIST_ACTIVE"
    enrolled = client.get("/api/schedule?term=2027W", headers=auth(client, b)).json()["enrolled"]
    assert sid in [e["section_id"] for e in enrolled]   # the queued student got the seat, not the late one


def test_ineligible_waitlisted_student_is_skipped(client, student_pool):
    a, b, c = (student_pool() for _ in range(3))
    slot = next_slot()
    sid, _ = make_section(client, capacity=1, slot=slot)
    clash, _ = make_section(client, capacity=5, slot=slot)
    assert client.post("/api/enrollments", headers=auth(client, a), json={"section_id": sid}).status_code == 201
    for s in (b, c):
        assert client.post("/api/waitlist", headers=auth(client, s), json={"section_id": sid}).status_code == 201
    assert client.post("/api/enrollments", headers=auth(client, b), json={"section_id": clash}).status_code == 201
    client.delete(f"/api/enrollments/{sid}", headers=auth(client, a))
    assert client.get("/api/notifications", headers=auth(client, b)).json()[0]["kind"] == "waitlist_skipped"
    assert sid in [e["section_id"] for e in client.get("/api/schedule?term=2027W", headers=auth(client, c)).json()["enrolled"]]


# ---------------------------------------------------------------- registrar / instructor
def test_capacity_cannot_drop_below_enrollment(client, student_pool):
    sid, _ = make_section(client, capacity=3)
    for _ in range(2):
        assert client.post("/api/enrollments", headers=auth(client, student_pool()), json={"section_id": sid}).status_code == 201
    r = client.patch(f"/api/registrar/sections/{sid}", headers=auth(client, "registrar"), json={"capacity": 1})
    assert r.status_code == 409 and code(r) == "CAPACITY_BELOW_ENROLLMENT"


def test_cancel_section_drops_and_notifies(client, student_pool):
    a, b, w = (student_pool() for _ in range(3))
    sid, _ = make_section(client, capacity=2)
    for s in (a, b):
        client.post("/api/enrollments", headers=auth(client, s), json={"section_id": sid})
    client.post("/api/waitlist", headers=auth(client, w), json={"section_id": sid})
    r = client.patch(f"/api/registrar/sections/{sid}", headers=auth(client, "registrar"), json={"status": "cancelled"})
    assert r.json()["changes"]["students_dropped"] == 2 and r.json()["changes"]["waitlist_cancelled"] == 1
    for s in (a, b, w):
        assert client.get("/api/notifications", headers=auth(client, s)).json()[0]["kind"] == "section_cancelled"


def test_instructor_sees_only_own_class_list(client, student_pool):
    sid, _ = make_section(client, capacity=5, instructor="instructor2")
    client.post("/api/enrollments", headers=auth(client, student_pool()), json={"section_id": sid})
    r = client.get(f"/api/instructor/sections/{sid}/classlist", headers=auth(client, "instructor2"))
    assert r.status_code == 200 and len(r.json()["students"]) == 1
    assert client.get(f"/api/instructor/sections/{sid}/classlist", headers=auth(client, "instructor3")).status_code == 403
    assert client.get(f"/api/instructor/sections/{sid}/classlist", headers=auth(client, "student1")).status_code == 403


def test_audit_log_records_actions(client, student_pool):
    sid, course = make_section(client, capacity=5)
    client.post("/api/enrollments", headers=auth(client, student_pool()), json={"section_id": sid})
    entries = client.get("/api/registrar/audit?action=enroll&limit=5", headers=auth(client, "registrar")).json()
    assert entries[0]["entity_id"] == str(sid) and entries[0]["details"]["course"] == course
    assert client.get("/api/registrar/audit", headers=auth(client, "itadmin")).status_code == 200


# ---------------------------------------------------------------- concurrency (the key correctness property)
def _assert_section_consistent(db_url: str, sid: int, capacity: int) -> int:
    with psycopg.connect(db_url) as conn:
        enrolled_count, actual = conn.execute(
            """SELECT s.enrolled_count, (SELECT count(*) FROM enrollments e WHERE e.section_id = s.id AND e.status = 'enrolled')
               FROM sections s WHERE s.id = %s""", (sid,)).fetchone()
    assert enrolled_count == actual <= capacity
    return actual


def test_concurrent_enrollment_never_overfills(client, student_pool, db_url):
    capacity = 10
    sid, _ = make_section(client, capacity=capacity)
    student_ids = [user_id(client, student_pool()) for _ in range(40)]

    def attempt(student_id: int) -> str:
        with db.pool.connection() as conn:
            try:
                service.enroll(conn, student_id, sid)
                return "ok"
            except Exception as exc:  # ApiError
                return getattr(exc, "code", type(exc).__name__)

    with ThreadPoolExecutor(max_workers=40) as ex:
        results = list(ex.map(attempt, student_ids))
    assert results.count("ok") == capacity
    assert results.count("SECTION_FULL") == 40 - capacity
    assert _assert_section_consistent(db_url, sid, capacity) == capacity


def test_concurrent_duplicate_requests_from_one_student(client, student_pool, db_url):
    sid, _ = make_section(client, capacity=10)
    sid_user = user_id(client, student_pool())

    def attempt(_: int) -> str:
        with db.pool.connection() as conn:
            try:
                service.enroll(conn, sid_user, sid)
                return "ok"
            except Exception as exc:
                return getattr(exc, "code", type(exc).__name__)

    with ThreadPoolExecutor(max_workers=15) as ex:
        results = list(ex.map(attempt, range(15)))
    assert results.count("ok") == 1 and results.count("ALREADY_ENROLLED") == 14
    assert _assert_section_consistent(db_url, sid, 10) == 1


def test_database_constraints_are_a_backstop(client, student_pool, db_url):
    sid, _ = make_section(client, capacity=1)
    uid = user_id(client, student_pool())
    with psycopg.connect(db_url, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE sections SET enrolled_count = capacity + 1 WHERE id = %s", (sid,))
        course_id, term_id = conn.execute("SELECT course_id, term_id FROM sections WHERE id = %s", (sid,)).fetchone()
        conn.execute("INSERT INTO enrollments (student_id, section_id, course_id, term_id, status) VALUES (%s,%s,%s,%s,'enrolled')",
                     (uid, sid, course_id, term_id))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO enrollments (student_id, section_id, course_id, term_id, status) VALUES (%s,%s,%s,%s,'enrolled')",
                         (uid, sid, course_id, term_id))
