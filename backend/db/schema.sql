-- Course Registration System: PostgreSQL schema
-- Idempotent: safe to run on every deploy (the migrate Job runs it).
-- Correctness rules that must hold under concurrent load are enforced HERE,
-- not only in application code, so a bug or race in the API cannot break them.

CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    full_name     TEXT NOT NULL,
    email         TEXT UNIQUE NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('student', 'instructor', 'registrar', 'admin')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS students (
    user_id        BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    student_number TEXT UNIQUE NOT NULL,
    program        TEXT NOT NULL,
    has_hold       BOOLEAN NOT NULL DEFAULT false,      -- e.g. unpaid fees: blocks registration
    max_credits    NUMERIC(3,1) NOT NULL DEFAULT 2.5     -- 5 half-credit courses per term
);

CREATE TABLE IF NOT EXISTS terms (
    id                     SERIAL PRIMARY KEY,
    code                   TEXT UNIQUE NOT NULL,          -- e.g. 2027W
    name                   TEXT NOT NULL,
    registration_opens_at  TIMESTAMPTZ NOT NULL,
    registration_closes_at TIMESTAMPTZ NOT NULL,
    drop_deadline          TIMESTAMPTZ NOT NULL,
    CHECK (registration_opens_at < registration_closes_at)
);

CREATE TABLE IF NOT EXISTS courses (
    id          SERIAL PRIMARY KEY,
    code        TEXT UNIQUE NOT NULL,                     -- e.g. CP317
    title       TEXT NOT NULL,
    department  TEXT NOT NULL,                            -- e.g. CP
    description TEXT NOT NULL DEFAULT '',
    credits     NUMERIC(3,1) NOT NULL DEFAULT 0.5 CHECK (credits > 0)
);

CREATE TABLE IF NOT EXISTS course_prerequisites (
    course_id        INT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    prereq_course_id INT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    PRIMARY KEY (course_id, prereq_course_id),
    CHECK (course_id <> prereq_course_id)
);

CREATE TABLE IF NOT EXISTS completed_courses (
    student_id BIGINT NOT NULL REFERENCES students(user_id) ON DELETE CASCADE,
    course_id  INT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    term_code  TEXT,
    grade      TEXT,
    PRIMARY KEY (student_id, course_id)
);

CREATE TABLE IF NOT EXISTS sections (
    id             SERIAL PRIMARY KEY,
    course_id      INT NOT NULL REFERENCES courses(id),
    term_id        INT NOT NULL REFERENCES terms(id),
    section_code   TEXT NOT NULL,                          -- e.g. A, B
    instructor_id  BIGINT REFERENCES users(id),
    days           TEXT NOT NULL CHECK (days ~ '^[MTWRF]+$'), -- M T W R(Thu) F
    start_time     TIME NOT NULL,
    end_time       TIME NOT NULL,
    location       TEXT,
    capacity       INT NOT NULL CHECK (capacity >= 0),
    enrolled_count INT NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'cancelled')),
    UNIQUE (course_id, term_id, section_code),
    CHECK (start_time < end_time),
    -- Hard guarantee against over-enrollment: no transaction can commit a seat count above capacity.
    CONSTRAINT enrolled_within_capacity CHECK (enrolled_count >= 0 AND enrolled_count <= capacity)
);
CREATE INDEX IF NOT EXISTS sections_term_idx ON sections (term_id);
CREATE INDEX IF NOT EXISTS sections_instructor_idx ON sections (instructor_id);

CREATE TABLE IF NOT EXISTS enrollments (
    id          BIGSERIAL PRIMARY KEY,
    student_id  BIGINT NOT NULL REFERENCES students(user_id),
    section_id  INT NOT NULL REFERENCES sections(id),
    course_id   INT NOT NULL REFERENCES courses(id),
    term_id     INT NOT NULL REFERENCES terms(id),
    status      TEXT NOT NULL CHECK (status IN ('enrolled', 'dropped')),
    source      TEXT NOT NULL DEFAULT 'direct' CHECK (source IN ('direct', 'waitlist')),
    enrolled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    dropped_at  TIMESTAMPTZ
);
-- Hard guarantee against duplicate active registrations: one active enrollment per course per term,
-- which also blocks enrolling in two sections of the same course.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_enrollment_per_course
    ON enrollments (student_id, course_id, term_id) WHERE status = 'enrolled';
CREATE INDEX IF NOT EXISTS enrollments_section_active_idx
    ON enrollments (section_id) WHERE status = 'enrolled';
CREATE INDEX IF NOT EXISTS enrollments_student_term_idx
    ON enrollments (student_id, term_id) WHERE status = 'enrolled';

CREATE TABLE IF NOT EXISTS waitlist_entries (
    id          BIGSERIAL PRIMARY KEY,
    section_id  INT NOT NULL REFERENCES sections(id),
    student_id  BIGINT NOT NULL REFERENCES students(user_id),
    status      TEXT NOT NULL CHECK (status IN ('waiting', 'promoted', 'removed', 'skipped', 'cancelled')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    resolved_at TIMESTAMPTZ,
    note        TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_waiting_entry_per_section
    ON waitlist_entries (section_id, student_id) WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS waitlist_queue_idx
    ON waitlist_entries (section_id, created_at, id) WHERE status = 'waiting';

CREATE TABLE IF NOT EXISTS notifications (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS notifications_user_idx ON notifications (user_id, created_at DESC);

-- Auditability requirement: significant enrollment and administrative actions.
CREATE TABLE IF NOT EXISTS audit_log (
    id         BIGSERIAL PRIMARY KEY,
    actor_id   BIGINT REFERENCES users(id),
    action     TEXT NOT NULL,
    entity     TEXT NOT NULL,
    entity_id  TEXT,
    details    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_log_created_idx ON audit_log (created_at DESC);
