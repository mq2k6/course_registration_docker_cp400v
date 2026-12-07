import logging
from typing import Any

from fastapi import APIRouter, Depends
from psycopg import Connection
from pydantic import BaseModel, Field

from ... import db
from ...db import get_conn
from ...errors import ApiError
from ...security import create_token, current_user, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = logging.getLogger("security")


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


@router.post("/login")
def login(body: LoginRequest) -> dict[str, Any]:
    # Borrow a DB connection only for the lookup. bcrypt is deliberately slow (CPU-bound), so
    # holding a pooled connection during the check would starve other requests in a login rush.
    with db.connection() as conn:
        user = conn.execute(
            "SELECT id, username, full_name, role, password_hash FROM users WHERE username = %s", (body.username,)
        ).fetchone()
    if not verify_password(body.password, user["password_hash"] if user else None):
        log.warning("security_event=login_failed username=%s", body.username)
        raise ApiError(401, "INVALID_CREDENTIALS", "Incorrect username or password")
    user.pop("password_hash")
    return {"access_token": create_token(user), "token_type": "bearer", "user": user}


@router.get("/me")
def me(user: dict = Depends(current_user), conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    row = conn.execute(
        """SELECT u.id, u.username, u.full_name, u.email, u.role,
                  st.student_number, st.program, st.has_hold, st.max_credits::float8 AS max_credits
           FROM users u LEFT JOIN students st ON st.user_id = u.id WHERE u.id = %s""",
        (user["id"],),
    ).fetchone()
    if row is None:
        raise ApiError(401, "INVALID_TOKEN", "Account no longer exists")
    return row
