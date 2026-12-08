# University Course Registration: Cloud Architecture Prototype (CP400V)

A local Docker Compose prototype of the proposed three-tier course-registration architecture.
Students search courses, enroll, drop and join waitlists. Instructors view class lists. The
registrar manages sections, capacities and registration dates. IT admins see system health and
the audit log.

```
 Browser ──► nginx (frontend, :8080) ──► backend ×3 (FastAPI) ──► PostgreSQL 16 (volume: db-data)
            static UI + load balancer      stateless replicas   └─► Redis 7 (cache)
            edge network                   app network           data network (internal)
                                                                 backup (pg_dump ► volume: db-backups)
```

| Container | Image | Role |
|---|---|---|
| `frontend` | `nginxinc/nginx-unprivileged:1.28-alpine` + UI | Entry point, static UI, load-balances `/api` across all backend replicas |
| `backend` ×3 | `python:3.13-slim` + app | Modular monolith: auth, courses, enrollment/waitlist, notifications, instructor, registrar, admin |
| `migrate` | backend image | One-shot job: applies the schema and seeds demo data, then exits |
| `db` | `postgres:16-alpine` | Source of truth. Row locks and constraints prevent over-enrollment |
| `redis` | `redis:7-alpine` | Cache for catalogue reads (optional: the app falls back to the DB) |
| `backup` | `postgres:16-alpine` | `pg_dump` every hour, 24 h retention |

## 1. Setup

**Requires** Docker Desktop (or Docker Engine + Compose v2) and Python 3.10+ (for the helper scripts).

```bash
python scripts/generate_secrets.py     # once: random DB password + JWT key in ./secrets (git-ignored)
docker compose up -d --build           # first build takes a few minutes
docker compose ps                      # wait until backend/frontend show "healthy"; migrate "exited (0)"
```

Open **http://127.0.0.1:8080**. (Use `127.0.0.1` rather than `localhost`: the port is published on IPv4 only, and on Windows `localhost` tries IPv6 first, adding ~200 ms to every new connection.) Every demo account uses the password `Password123!`. These are fake local demo credentials, not real ones.

| Username | Role | Use it to show |
|---|---|---|
| `student1` | Student, 4th year | CP400V-A is full: **Join waitlist** |
| `student9` | Student | Enrolled in CP400V-A: **Drop** it and student1 is promoted automatically |
| `student50` | Student with a hold | Enrollment is refused (`REGISTRATION_HOLD`) |
| `instructor1` | Instructor | Class list for CP400V-A only (other sections are forbidden) |
| `registrar` | Registrar | Change capacity, cancel a section, edit registration dates, audit log |
| `itadmin` | IT admin | Health of the replica that served the request, pool and cache status, audit log |

The footer of every page shows **which backend replica answered**, whether the cache was hit, and the latency.

Stop: `docker compose down` (data is kept). Full reset: `docker compose down -v` (deletes the database and backups).

## 2. Verification

Install the script dependencies once: `pip install httpx locust`.
Run `traffic.py` in one terminal while you break things in a second terminal.

| # | What it shows | How | Expected |
|---|---|---|---|
| V1 | Service communication, health | `docker compose ps` then `curl -s 127.0.0.1:8080/healthz` | All services healthy; `ok` |
| V2 | End-to-end flow, waitlist | UI: `student1` joins the CP400V waitlist → `registrar` sets capacity to 4 → `student1` checks Notifications | "A seat opened up: you are now enrolled in CP400V-A" |
| V3 | Load balancing | `python scripts/traffic.py --seconds 10` | `served_by` is split evenly over 3 container IDs |
| V4 | No over-enrollment under a rush | `python scripts/race_test.py --students 300 --capacity 50` | Exactly 50 enrolled, 250 `SECTION_FULL`; one student's 20 parallel clicks give 1 enrollment. Both PASS |
| V5 | Backend instance failure | Terminal A: `python scripts/traffic.py --seconds 40`. Terminal B: `docker exec $(docker compose ps -q backend \| head -1) sh -c 'kill 1'` | Traffic moves to the other replicas with no failed requests; `docker compose ps` shows the replica restarted (`restart: unless-stopped`) |
| V6 | Database unavailable | Terminal A: traffic. Terminal B: `docker compose stop db`, wait 20 s, `docker compose start db` | Catalogue keeps working read-only (`cache=STALE`); each replica notices on its own within ~2 s (background probe), then login/enroll fail fast with `503 DB_UNAVAILABLE` + `Retry-After`; recovers within ~2 s of `start`, no restarts needed |
| V7 | Cache unavailable | `docker compose stop redis` … `docker compose start redis` | Every request still `200`, `cache=BYPASS` (served from PostgreSQL) |
| V8 | Horizontal scaling | `docker compose up -d --scale backend=5`, then traffic | nginx re-resolves within ~5 s; `served_by` shows 5 replicas |
| V9 | Persistent data | Enroll a student → `docker compose down` → `docker compose up -d` | The enrollment is still there (named volume `db-data`) |
| V10 | Backup / restore | `docker compose exec backup ls -lh /backups` (restart `backup` to take one immediately); restore command below | A `.dump` file per run |
| V11 | Network isolation | `docker compose exec backend python -c "import urllib.request as u; u.urlopen('https://example.com', timeout=3)"` and `curl 127.0.0.1:8000` | Both fail: backend has no internet route; only nginx publishes a port (127.0.0.1:8080) |
| V12 | Container hardening | `docker compose exec backend id` · `docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}}' $(docker compose ps -q backend \| head -1)` | `uid=10001(app)` · `true [ALL]` |
| V13 | Load test | `locust -f scripts/locustfile.py --host http://127.0.0.1:8080 --headless -u 500 -r 25 -t 2m` | 409 responses are expected business outcomes and count as successes |

Restore a backup (overwrites current data):
```bash
docker compose exec backup sh -c 'PGPASSWORD=$(cat /run/secrets/db_password) pg_restore -h db -U registration -d registration --clean --if-exists /backups/<file>.dump'
```

API docs (all endpoints, try-it-out): **http://127.0.0.1:8080/api/docs**

### Automated tests (24 integration tests against real PostgreSQL + Redis)
```bash
docker run -d --name regtest-db -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:16-alpine
docker run -d --name regtest-redis -p 127.0.0.1:56379:6379 redis:7-alpine
cd backend && pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres TEST_REDIS_URL=redis://127.0.0.1:56379/15 pytest -q
```
The tests cover authentication and role checks, every enrollment rule, waitlist promotion, cache invalidation, the Redis and database outage paths, and two concurrency tests (40 threads racing for 10 seats; one student sending 15 parallel requests).

## 3. Troubleshooting
- **Port 8080 in use**: change `127.0.0.1:8080:8080` in `docker-compose.yml`.
- **`migrate` fails with "password authentication failed"**: the secrets were regenerated after the database volume was created. Run `docker compose down -v` and start again.
- **Linux: backend can't read `/run/secrets/...`**: rerun `python scripts/generate_secrets.py --force` (it sets the file permissions the non-root containers need), then `docker compose down -v && docker compose up -d`.
- Logs: `docker compose logs -f backend` (structured JSON, one line per request).

## 4. Project layout
```
backend/   app/ (main.py, db.py, cache.py, security.py, modules/*), db/schema.sql, tests/, Dockerfile
frontend/  public/ (index.html, app.js, styles.css), nginx.conf, Dockerfile
scripts/   generate_secrets.py, race_test.py, traffic.py, locustfile.py, e2e_check.py (API walkthrough; needs a fresh seed)
logs/      test results from the last full verification run (start with SUMMARY.md)
docs/      report-notes.md: prototype vs. proposed design, measured results
```
