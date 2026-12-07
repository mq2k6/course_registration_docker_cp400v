"""One-shot schema migration (+ optional demo seed). Runs as its own Compose service
before the API replicas start, so N replicas never race to create tables.

    python -m app.migrate            # apply schema only
    python -m app.migrate --seed     # apply schema and load demo data if the DB is empty
"""
import argparse
import logging
import pathlib
import sys
import time

import psycopg

from .config import settings

log = logging.getLogger("migrate")
SCHEMA = pathlib.Path(__file__).resolve().parent.parent / "db" / "schema.sql"


def connect_with_retry(url: str, wait_seconds: int = 60) -> psycopg.Connection:
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return psycopg.connect(url, autocommit=True)
        except psycopg.OperationalError as exc:
            if time.monotonic() > deadline:
                raise
            log.info("database not ready (%s); retrying", exc.__class__.__name__)
            time.sleep(2)


def apply_schema(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(424242)")  # one migrator at a time
        conn.execute(SCHEMA.read_text())
    log.info("schema applied")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", action="store_true", help="load demo data if the database is empty")
    parser.add_argument("--students", type=int, default=None)
    args = parser.parse_args()
    if not settings.database_url:
        log.error("database settings are missing")
        return 1
    with connect_with_retry(settings.database_url) as conn:
        apply_schema(conn)
        if args.seed:
            from .seed import seed_if_empty
            seed_if_empty(conn, students=args.students)
    return 0


if __name__ == "__main__":
    sys.exit(main())
