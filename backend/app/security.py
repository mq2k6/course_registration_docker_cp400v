"""Authentication (bcrypt + JWT) and role-based authorization dependencies.

Prototype: local accounts with bcrypt-hashed passwords.
Proposed cloud design: university SSO (OIDC/SAML identity provider) issues the token;
the role checks below stay the same.
"""
import datetime as dt
import logging
from collections.abc import Callable
from typing import Any

import bcrypt
import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings
from .errors import ApiError, forbidden

log = logging.getLogger("security")
ISSUER = "course-registration"
_bearer = HTTPBearer(auto_error=False)
_dummy_hash: bytes | None = None


def hash_password(password: str, rounds: int | None = None) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds or settings.bcrypt_rounds)).decode()


def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-ish time: always runs one bcrypt check, even for unknown users."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = bcrypt.hashpw(b"timing-equaliser", bcrypt.gensalt(settings.bcrypt_rounds))
    try:
        target = password_hash.encode() if password_hash else _dummy_hash
        ok = bcrypt.checkpw(password.encode(), target)
    except ValueError:  # e.g. password longer than bcrypt's 72-byte limit
        return False
    return ok and password_hash is not None


def create_token(user: dict[str, Any]) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "sub": str(user["id"]),
        "role": user["role"],
        "name": user["full_name"],
        "iss": ISSUER,
        "iat": now,
        "exp": now + dt.timedelta(minutes=settings.jwt_ttl_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> dict[str, Any]:
    if creds is None:
        raise ApiError(401, "UNAUTHENTICATED", "Log in to access this resource")
    try:
        claims = jwt.decode(
            creds.credentials, settings.jwt_secret, algorithms=["HS256"],
            issuer=ISSUER, options={"require": ["exp", "sub", "role"]},
        )
    except jwt.ExpiredSignatureError:
        raise ApiError(401, "TOKEN_EXPIRED", "Session expired; log in again")
    except jwt.InvalidTokenError:
        log.warning("security_event=invalid_token")
        raise ApiError(401, "INVALID_TOKEN", "Invalid authentication token")
    return {"id": int(claims["sub"]), "role": claims["role"], "name": claims.get("name", "")}


def require_roles(*roles: str) -> Callable[..., dict[str, Any]]:
    def dependency(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user["role"] not in roles:
            log.warning("security_event=forbidden user_id=%s role=%s required=%s", user["id"], user["role"], roles)
            raise forbidden()
        return user
    return dependency
