from typing import Any

from fastapi import APIRouter, Depends, Query
from psycopg import Connection

from ...db import get_conn
from ...errors import not_found
from ...security import current_user

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("")
def list_notifications(unread_only: bool = False, limit: int = Query(50, ge=1, le=200),
                       user: dict = Depends(current_user), conn: Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT id, kind, message, created_at, read_at FROM notifications
           WHERE user_id = %s AND (NOT %s OR read_at IS NULL) ORDER BY created_at DESC, id DESC LIMIT %s""",
        (user["id"], unread_only, limit),
    ).fetchall()


@router.post("/{notification_id}/read")
def mark_read(notification_id: int, user: dict = Depends(current_user), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    # Ownership check is part of the WHERE clause: users can only touch their own notifications.
    row = conn.execute(
        "UPDATE notifications SET read_at = COALESCE(read_at, now()) WHERE id = %s AND user_id = %s RETURNING id, read_at",
        (notification_id, user["id"]),
    ).fetchone()
    if row is None:
        raise not_found("Notification")
    return row
