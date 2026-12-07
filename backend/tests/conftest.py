"""Integration tests run against a REAL PostgreSQL database (and Redis if available).

    TEST_DATABASE_URL=postgresql://user:pass@localhost:5432/registration_test pytest -q

The test database is wiped and re-created on every run.
"""
import itertools
import os

import psycopg
import pytest

os.environ["DATABASE_URL"] = os.getenv(
    "TEST_DATABASE_URL", "postgresql://registration:devpass@127.0.0.1:5432/registration_test")
os.environ["REDIS_URL"] = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
os.environ["JWT_SECRET"] = "test-secret-test-secret-test-secret-123"
os.environ["APP_ENV"] = "test"
os.environ["BCRYPT_ROUNDS"] = "4"
os.environ["DB_POOL_MAX"] = "30"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.migrate import apply_schema  # noqa: E402
from app.seed import seed  # noqa: E402

PASSWORD = "Password123!"
STUDENTS = 150


@pytest.fixture(scope="session")
def seeded() -> dict:
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        apply_schema(conn)
        summary = seed(conn, students=STUDENTS, instructors=5)
    try:
        import redis
        redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    except Exception:
        pass
    return summary


@pytest.fixture(scope="session")
def client(seeded) -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def db_url() -> str:
    return os.environ["DATABASE_URL"]


_token_cache: dict[str, dict] = {}


def auth(client: TestClient, username: str) -> dict:
    if username not in _token_cache:
        r = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        _token_cache[username] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return _token_cache[username]


@pytest.fixture(scope="session")
def student_pool(seeded):
    """Hands out students that have no hold and no existing enrollments, one per call."""
    reserved = {1, *[int(u.removeprefix("student")) for u in seeded["cp400v_prefilled_with"]]}
    numbers = (i for i in range(2, STUDENTS + 1) if i % 50 != 0 and i not in reserved)
    return lambda: f"student{next(numbers)}"


_course_counter = itertools.count(100)
_slot_counter = itertools.count(0)


def next_slot() -> tuple[str, str, str]:
    """Unique (day, start, end) so test sections never clash unless a test wants them to."""
    n = next(_slot_counter)
    day = "MTWRF"[n % 5]
    hour = 7 + (n // 5) % 15
    return day, f"{hour:02d}:00", f"{hour:02d}:50"


def make_section(client: TestClient, capacity: int, prerequisites: list[str] | None = None,
                 slot: tuple[str, str, str] | None = None, term: str = "2027W",
                 instructor: str | None = None) -> tuple[int, str]:
    reg = auth(client, "registrar")
    code = f"TS{next(_course_counter)}"
    r = client.post("/api/registrar/courses", headers=reg,
                    json={"code": code, "title": f"Test Course {code}", "department": "TS",
                          "prerequisites": prerequisites or []})
    assert r.status_code == 201, r.text
    day, start, end = slot or next_slot()
    r = client.post("/api/registrar/sections", headers=reg,
                    json={"course_code": code, "term_code": term, "section_code": "A", "days": day,
                          "start_time": start, "end_time": end, "capacity": capacity,
                          "instructor_username": instructor})
    assert r.status_code == 201, r.text
    return r.json()["section_id"], code
