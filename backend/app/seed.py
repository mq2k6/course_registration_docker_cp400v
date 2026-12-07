"""Deterministic demo data: terms, ~50 courses with prerequisite chains, ~110 sections,
instructors, staff accounts and N students (default 2,000) with completed-course histories.

All accounts share the demo password in SEED_PASSWORD (default: Password123!).
These are fake demo credentials for a local prototype, not real ones.
"""
import datetime as dt
import logging
import os
import random
from typing import Any

import psycopg

from .security import hash_password

log = logging.getLogger("seed")

# code, title, prerequisites
CATALOG: dict[str, list[tuple[str, str, list[str]]]] = {
    "CP": [
        ("CP104", "Introduction to Programming", []),
        ("CP164", "Data Structures I", ["CP104"]),
        ("CP213", "Object-Oriented Programming", ["CP164"]),
        ("CP216", "Introduction to Microprocessors", ["CP164"]),
        ("CP264", "Data Structures II", ["CP164"]),
        ("CP312", "Algorithm Design and Analysis I", ["CP264"]),
        ("CP317", "Software Engineering", ["CP213"]),
        ("CP363", "Database I", ["CP164"]),
        ("CP372", "Computer Networks", ["CP264"]),
        ("CP386", "Operating Systems", ["CP216", "CP264"]),
        ("CP400V", "Cloud Computing", ["CP317", "CP372"]),
        ("CP421", "Data Mining", ["CP312"]),
        ("CP468", "Artificial Intelligence", ["CP312"]),
        ("CP476", "Internet Computing", ["CP363"]),
    ],
    "BU": [
        ("BU111", "Understanding the Business Environment", []),
        ("BU121", "Functional Areas of the Organization", []),
        ("BU127", "Introductory Financial Accounting", []),
        ("BU231", "Business Law", ["BU111"]),
        ("BU247", "Management Accounting", ["BU127"]),
        ("BU252", "Organizational Behaviour I", ["BU121"]),
        ("BU283", "Financial Management I", ["BU127"]),
        ("BU288", "Operations Management", ["BU121"]),
        ("BU352", "Marketing Management", ["BU121"]),
        ("BU393", "Strategic Management", ["BU283", "BU352"]),
    ],
    "MA": [
        ("MA103", "Calculus I", []),
        ("MA104", "Calculus II", ["MA103"]),
        ("MA121", "Introduction to Mathematical Proofs", []),
        ("MA122", "Introductory Linear Algebra", []),
        ("MA238", "Discrete Mathematics", ["MA121"]),
        ("MA270", "Probability", ["MA104"]),
    ],
    "EC": [
        ("EC120", "Introduction to Microeconomics", []),
        ("EC140", "Introduction to Macroeconomics", []),
        ("EC250", "Intermediate Microeconomics", ["EC120", "MA103"]),
        ("EC260", "Intermediate Macroeconomics", ["EC140"]),
    ],
    "ST": [("ST230", "Introductory Statistics", []), ("ST231", "Statistical Methods", ["ST230"])],
    "PS": [
        ("PS101", "Introduction to Psychology I", []),
        ("PS102", "Introduction to Psychology II", ["PS101"]),
        ("PS260", "Social Psychology", ["PS102"]),
        ("PS275", "Cognitive Psychology", ["PS102"]),
    ],
    "BI": [("BI110", "Biology I", []), ("BI111", "Biology II", ["BI110"]), ("BI226", "Genetics", ["BI111"])],
    "EN": [("EN190", "Writing for University", []), ("EN236", "Professional Communication", ["EN190"])],
}

PROGRAMS = [
    ("Computer Science & Business (Double Degree)", ["CP", "BU", "MA"]),
    ("Computer Science", ["CP", "MA"]),
    ("Business Administration", ["BU", "EC"]),
    ("Mathematics", ["MA", "ST"]),
    ("Economics", ["EC", "MA"]),
    ("Psychology", ["PS", "ST"]),
    ("Biology", ["BI", "ST"]),
]

SLOTS = [(d, s, e) for d in ("MW", "TR") for s, e in (
    ("08:30", "09:50"), ("10:00", "11:20"), ("11:30", "12:50"), ("13:00", "14:20"), ("14:30", "15:50"), ("16:00", "17:20"))
] + [("F", "09:00", "11:50"), ("F", "13:00", "15:50"), ("M", "18:30", "21:20"), ("W", "18:30", "21:20")]

FIRST = ["Aisha", "Ben", "Chloe", "Daniel", "Emma", "Farhan", "Grace", "Hassan", "Isla", "Jun", "Kiran", "Liam",
         "Maya", "Noah", "Olivia", "Priya", "Quinn", "Ravi", "Sofia", "Tariq", "Uma", "Victor", "Wei", "Yara", "Zain"]
LAST = ["Ahmed", "Brown", "Chen", "Dubois", "Evans", "Fernandes", "Gill", "Huang", "Ibrahim", "Johnson", "Khan",
        "Lee", "Martin", "Nguyen", "Okafor", "Patel", "Rossi", "Singh", "Tremblay", "Wilson", "Yilmaz", "Zhang"]


def _level(code: str) -> int:
    return int("".join(ch for ch in code if ch.isdigit())[0])  # CP317 -> 3


def seed_if_empty(conn: psycopg.Connection, students: int | None = None) -> bool:
    if conn.execute("SELECT EXISTS (SELECT 1 FROM users) AS e").fetchone()[0]:
        log.info("database already has data; skipping seed")
        return False
    seed(conn, students=students or int(os.getenv("SEED_STUDENTS", "2000")))
    return True


def seed(conn: psycopg.Connection, students: int = 2000, instructors: int = 30, rng_seed: int = 42) -> dict[str, Any]:
    rng = random.Random(rng_seed)
    password = os.getenv("SEED_PASSWORD", "Password123!")
    pw_hash = hash_password(password)   # one hash shared by all demo accounts keeps seeding fast
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    with conn.transaction():
        cur = conn.cursor()
        # Terms: Winter registration is open now; Spring opens later (used to show REGISTRATION_CLOSED).
        cur.execute(
            """INSERT INTO terms (code, name, registration_opens_at, registration_closes_at, drop_deadline) VALUES
               ('2027W', 'Winter 2027', %s, %s, %s), ('2027S', 'Spring 2027', %s, %s, %s)""",
            (now - dt.timedelta(days=1), now + dt.timedelta(days=45), now + dt.timedelta(days=30),
             now + dt.timedelta(days=90), now + dt.timedelta(days=120), now + dt.timedelta(days=140)),
        )
        terms = {r[0]: r[1] for r in cur.execute("SELECT code, id FROM terms").fetchall()}

        # Courses + prerequisites
        course_ids: dict[str, int] = {}
        for dept, courses in CATALOG.items():
            for code, title, _ in courses:
                course_ids[code] = cur.execute(
                    "INSERT INTO courses (code, title, department, description) VALUES (%s, %s, %s, %s) RETURNING id",
                    (code, title, dept, f"{title}. Demo course description for the registration prototype."),
                ).fetchone()[0]
        prereq_rows = [(course_ids[c], course_ids[p]) for cs in CATALOG.values() for c, _, ps in cs for p in ps]
        cur.executemany("INSERT INTO course_prerequisites (course_id, prereq_course_id) VALUES (%s, %s)", prereq_rows)

        # Users: COPY is used so that 20,000+ students load in seconds.
        with cur.copy("COPY users (username, password_hash, full_name, email, role) FROM STDIN") as copy:
            copy.write_row(("registrar", pw_hash, "Registrar Office", "registrar@university.example", "registrar"))
            copy.write_row(("itadmin", pw_hash, "IT Administrator", "itadmin@university.example", "admin"))
            for i in range(1, instructors + 1):
                copy.write_row((f"instructor{i}", pw_hash, f"Dr. {rng.choice(FIRST)} {rng.choice(LAST)}",
                                f"instructor{i}@university.example", "instructor"))
            for i in range(1, students + 1):
                copy.write_row((f"student{i}", pw_hash, f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                                f"student{i}@students.university.example", "student"))
        ids = {r[0]: r[1] for r in cur.execute("SELECT username, id FROM users").fetchall()}
        instructor_ids = [ids[f"instructor{i}"] for i in range(1, instructors + 1)]

        # Students and completed-course histories (by program and year level).
        by_dept_level: dict[tuple[str, int], list[str]] = {}
        for dept, courses in CATALOG.items():
            for code, _, _ in courses:
                by_dept_level.setdefault((dept, _level(code)), []).append(code)
        profiles: dict[int, tuple[int, list[str]]] = {}
        with cur.copy("COPY students (user_id, student_number, program, has_hold) FROM STDIN") as copy:
            for i in range(1, students + 1):
                program, depts = PROGRAMS[(i - 1) % len(PROGRAMS)]
                year = 4 - ((i - 1) % 4)                      # student1 is a 4th-year double-degree student
                profiles[i] = (year, depts)
                copy.write_row((ids[f"student{i}"], f"{169000000 + i}", program, i % 50 == 0))  # every 50th has a hold
        with cur.copy("COPY completed_courses (student_id, course_id, term_code, grade) FROM STDIN") as copy:
            for i, (year, depts) in profiles.items():
                for dept in depts:
                    for level in range(1, year):              # a year-3 student has finished 100- and 200-level courses
                        for code in by_dept_level.get((dept, level), []):
                            copy.write_row((ids[f"student{i}"], course_ids[code], "2026F", rng.choice(["A", "B+", "B", "A-"])))

        # Sections for Winter 2027 (and a few for Spring 2027).
        buildings = ["LH", "BA", "N", "P", "SBE", "AR"]
        section_rows = []
        for dept, courses in CATALOG.items():
            for code, _, _ in courses:
                level = _level(code)
                count, (lo, hi) = {1: (3, (150, 250)), 2: (2, (80, 120)), 3: (2, (45, 80)), 4: (1, (30, 45))}[level]
                for k in range(count):
                    days, start, end = rng.choice(SLOTS)
                    cap = 3 if code == "CP400V" else rng.randrange(lo, hi + 1, 5)  # tiny section: waitlist demo
                    section_rows.append((course_ids[code], terms["2027W"], "ABC"[k], rng.choice(instructor_ids), days,
                                         start, end, f"{rng.choice(buildings)} {rng.randint(1, 4)}0{rng.randint(1, 9)}", cap))
        for code in ("CP104", "BU111", "MA103"):
            days, start, end = rng.choice(SLOTS)
            section_rows.append((course_ids[code], terms["2027S"], "A", rng.choice(instructor_ids), days, start, end, "LH 1001", 200))
        cur.executemany(
            """INSERT INTO sections (course_id, term_id, section_code, instructor_id, days, start_time, end_time, location, capacity)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            section_rows,
        )
        # instructor1 always teaches CP400V-A (class-list demo)
        cur.execute("UPDATE sections SET instructor_id = %s WHERE course_id = %s", (ids["instructor1"], course_ids["CP400V"]))

        # Fill CP400V-A (capacity 3) with three eligible 4th-year CS students so it starts full.
        cp400 = cur.execute("SELECT id, course_id, term_id FROM sections WHERE course_id = %s", (course_ids["CP400V"],)).fetchone()
        fillers = [i for i, (year, depts) in profiles.items() if i != 1 and year == 4 and "CP" in depts and i % 50 != 0][:3]
        for i in fillers:
            cur.execute(
                "INSERT INTO enrollments (student_id, section_id, course_id, term_id, status) VALUES (%s, %s, %s, %s, 'enrolled')",
                (ids[f"student{i}"], cp400[0], cp400[1], cp400[2]),
            )
        cur.execute("UPDATE sections SET enrolled_count = %s WHERE id = %s", (len(fillers), cp400[0]))

    summary = {"students": students, "instructors": instructors, "courses": len(course_ids),
               "sections": len(section_rows), "cp400v_prefilled_with": [f"student{i}" for i in fillers]}
    log.info("seeded demo data: %s", summary)
    return summary
