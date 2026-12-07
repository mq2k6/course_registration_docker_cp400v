"""Runtime configuration, read from environment variables.

Secrets are never hard-coded. In Docker Compose they are mounted as files under
/run/secrets (Compose `secrets:`), and the app reads them via *_FILE variables.
Plain env vars are also accepted for tests and local development.
"""
import os
import socket
from urllib.parse import quote


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _secret(name: str) -> str:
    """Read NAME from NAME_FILE if set (Docker secret), else from NAME."""
    path = os.getenv(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    return os.getenv(name, "")


def _database_url() -> str:
    if os.getenv("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    host = os.getenv("DB_HOST")
    if not host:
        return ""
    user = os.getenv("DB_USER", "registration")
    name = os.getenv("DB_NAME", "registration")
    port = os.getenv("DB_PORT", "5432")
    password = quote(_secret("DB_PASSWORD"), safe="")
    return f"postgresql://{user}:{password}@{host}:{port}/{name}"


class Settings:
    def __init__(self) -> None:
        self.app_env = os.getenv("APP_ENV", "production")
        self.database_url = _database_url()
        self.redis_url = os.getenv("REDIS_URL", "")
        self.jwt_secret = _secret("JWT_SECRET")
        self.jwt_ttl_minutes = _int("JWT_TTL_MINUTES", 60)
        self.db_pool_min = _int("DB_POOL_MIN", 2)
        self.db_pool_max = _int("DB_POOL_MAX", 10)
        self.db_pool_timeout = _int("DB_POOL_TIMEOUT", 5)
        self.db_statement_timeout_ms = _int("DB_STATEMENT_TIMEOUT_MS", 5000)
        self.db_lock_timeout_ms = _int("DB_LOCK_TIMEOUT_MS", 4000)
        self.cache_ttl_seconds = _int("CACHE_TTL_SECONDS", 10)
        self.bcrypt_rounds = _int("BCRYPT_ROUNDS", 12)
        self.instance_id = os.getenv("INSTANCE_ID") or socket.gethostname()  # container ID under Docker

    def validate(self) -> None:
        missing = [n for n, v in (("database settings", self.database_url), ("JWT_SECRET", self.jwt_secret)) if not v]
        if missing:
            raise RuntimeError(f"Missing required configuration: {', '.join(missing)}")
        if len(self.jwt_secret) < 32 and self.app_env == "production":
            raise RuntimeError("JWT_SECRET must be at least 32 characters in production")


settings = Settings()
