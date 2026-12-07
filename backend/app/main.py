"""Course Registration API: a modular monolith (auth, courses, enrollment/waitlist,
notifications, instructor, registrar, admin) deployed as stateless replicas."""
import json
import logging
import sys
import time
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg import errors as pgerr
from psycopg_pool import PoolTimeout

from . import cache, db
from .config import settings
from .errors import ApiError, api_error_handler
from .modules.admin.router import router as admin_router
from .modules.auth.router import router as auth_router
from .modules.courses.router import router as courses_router
from .modules.enrollment.router import router as enrollment_router
from .modules.instructor.router import router as instructor_router
from .modules.notifications.router import router as notifications_router
from .modules.registrar.router import router as registrar_router


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
                 "logger": record.name, "instance": settings.instance_id, "msg": record.getMessage()}
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)


handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(JsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings.validate()
    db.init_pool()
    cache.init_cache()
    log.info("instance started")
    yield
    db.close_pool()
    log.info("instance stopped")


app = FastAPI(title="University Course Registration API", version="1.0.0", lifespan=lifespan,
              docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)

for r in (auth_router, courses_router, enrollment_router, notifications_router,
          instructor_router, registrar_router, admin_router):
    app.include_router(r)


@app.middleware("http")
async def observe(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    # X-Served-By shows which replica answered: used to demonstrate load balancing.
    response.headers["X-Served-By"] = settings.instance_id
    response.headers["X-Response-Time-ms"] = f"{ms:.1f}"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if not request.url.path.startswith(("/healthz", "/readyz")):
        log.info("%s %s %s %.1fms", request.method, request.url.path, response.status_code, ms)
    return response


# ---------------------------------------------------------------- error mapping
app.add_exception_handler(ApiError, api_error_handler)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}},
                        headers={"Retry-After": "2"} if status == 503 else None)


@app.exception_handler(pgerr.LockNotAvailable)
async def busy(_: Request, __: Exception) -> JSONResponse:
    return _error(503, "BUSY_TRY_AGAIN", "The system is busy processing other registrations; try again")


@app.exception_handler(pgerr.QueryCanceled)
async def timeout(_: Request, __: Exception) -> JSONResponse:
    return _error(503, "TIMEOUT", "The request took too long; try again")


@app.exception_handler(PoolTimeout)
async def pool_timeout(_: Request, __: Exception) -> JSONResponse:
    # No database connection became free in time: the instance is saturated, or the database is down.
    log.warning("no database connection available within timeout")
    return _error(503, "TRY_AGAIN_SHORTLY", "Registration is very busy or temporarily unavailable; try again shortly")


@app.exception_handler(db.DatabaseUnavailable)
@app.exception_handler(psycopg.OperationalError)
async def db_down(_: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, psycopg.OperationalError):
        db.mark_down_if_unreachable()   # connection broke mid-request: let the breaker decide
        log.error("database error: %s", exc.__class__.__name__)
    return _error(503, "DB_UNAVAILABLE", "Registration is temporarily unavailable; try again shortly")


@app.exception_handler(pgerr.CheckViolation)
@app.exception_handler(pgerr.UniqueViolation)
async def integrity(_: Request, exc: Exception) -> JSONResponse:
    # Backstop: the database constraints rejected a change the application should have caught.
    log.warning("constraint rejected change: %s", getattr(exc.diag, "constraint_name", None))
    return _error(409, "CONFLICT", "That change conflicts with existing registration data")


# ---------------------------------------------------------------- health probes
@app.get("/healthz", include_in_schema=False)
def liveness() -> dict:
    """Liveness: the process is up. Used by the container HEALTHCHECK / restart policy."""
    return {"status": "ok", "instance": settings.instance_id}


@app.get("/readyz", include_in_schema=False)
def readiness() -> JSONResponse:
    """Readiness: can this instance serve traffic? Requires the database; Redis is optional."""
    db_ok = db.ping()
    body = {"status": "ready" if db_ok else "not_ready", "instance": settings.instance_id,
            "database": "ok" if db_ok else "unavailable", "cache": cache.status()}
    return JSONResponse(status_code=200 if db_ok else 503, content=body)
