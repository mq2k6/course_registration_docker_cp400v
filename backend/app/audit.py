"""Audit trail and in-app notifications. Both are written inside the caller's
transaction, so they commit or roll back together with the change they describe."""
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb


def record(conn: Connection, actor_id: int | None, action: str, entity: str,
           entity_id: Any = None, details: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (actor_id, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
        (actor_id, action, entity, None if entity_id is None else str(entity_id), Jsonb(details or {})),
    )


def notify(conn: Connection, user_id: int, kind: str, message: str) -> None:
    conn.execute("INSERT INTO notifications (user_id, kind, message) VALUES (%s, %s, %s)", (user_id, kind, message))
