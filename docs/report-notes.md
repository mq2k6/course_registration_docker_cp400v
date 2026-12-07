# Notes for the report: prototype vs. proposed design, and measured results

## 1. Prototype vs. proposed cloud architecture

The guidelines require the report to clearly separate what the prototype implements from what is only proposed.

| Concern (Erl pattern) | Implemented in the prototype (Docker Compose) | Proposed for the cloud deployment |
|---|---|---|
| Entry point / DNS | nginx on `127.0.0.1:8080` | DNS → WAF → managed public load balancer (TLS termination) |
| Service Load Balancing | nginx round-robin across all backend replicas, passive health checks, retries to the next replica on failure | Cloud load balancer + Kubernetes Services across availability zones |
| Compute | Docker containers, 3 backend replicas | Containers on a managed Kubernetes cluster (PaaS) on IaaS worker nodes |
| Dynamic Scalability | Manual: `docker compose up --scale backend=N`; nginx picks up new replicas automatically | Horizontal Pod Autoscaler (CPU / request rate) + cluster node autoscaling |
| Resource Reservation | Per-container CPU/memory limits | Reserved node capacity and a higher minimum replica count set before registration opens |
| Dynamic Failure Detection & Recovery | Container healthchecks, `restart: unless-stopped`, nginx stops routing to failed replicas, DB circuit breaker with automatic recovery | Kubernetes liveness/readiness probes, ReplicaSets, managed DB failover, monitoring alerts |
| Zero Downtime | Not implemented (single host) | Multi-AZ node pools, rolling updates, provider live migration |
| Database | Single PostgreSQL 16 container + named volume | Managed PostgreSQL with synchronous standby in a second zone |
| Redundant Storage / backups | Hourly `pg_dump` to a separate volume, 24 h retention, documented restore | Replicated managed storage, point-in-time recovery, encrypted backups in object storage |
| Resilient Disaster Recovery | Not implemented | Warm standby in a second Canadian region, async replication (RPO 5 min, RTO 30 min) |
| Caching | Redis (catalogue only, 10 s TTL, stale copy for outages) | Managed Redis with replica |
| Virtual Private Cloud | Compose networks: only nginx is reachable; `app` and `data` are internal networks with no internet route | VPC with public / private-app / private-data subnets, security groups, NAT |
| Identity | Local accounts, bcrypt, JWT (60 min), role checks on every endpoint | University SSO (OIDC/SAML) issuing the token; same role checks |
| Secrets | Compose file-based secrets mounted at `/run/secrets`, generated locally, never committed | Cloud secrets manager + KMS, rotation |
| Encryption | Not in transit inside the host; at rest = host disk | TLS everywhere, encrypted volumes, DB and backups (KMS) |
| Logging / monitoring | Structured JSON logs per request, rotated; audit-log table; admin health page | Centralised logging, metrics dashboards and alerting |
| Object storage | Not used | Backups and exports in object storage |

## 2. Measured results (prototype)

**Environment and caveat.** These numbers come from the same code and nginx configuration run as native processes
(3 API replicas, nginx, PostgreSQL 16, Redis 7) on **one 2-vCPU machine that also ran the load generator**.
Docker images could not be pulled in that environment, so `docker compose up` itself was not executed there.
Rerun V3–V13 from the README on your own machine and use your numbers if they differ.

| Test | Result |
|---|---|
| Integration test suite (23 tests, real PostgreSQL + Redis) | All pass, repeated runs |
| Race: 300 students, 50-seat section, simultaneous | 50 enrolled, 250 `SECTION_FULL`, 0 errors; p95 1.7 s |
| Race: 1,000 students, 100-seat section | 100 enrolled, 900 `SECTION_FULL`, 0 errors; p95 4.3 s (CPU-bound on 2 vCPU) |
| One student, 20 parallel enroll clicks | 1 enrolled, 19 `ALREADY_ENROLLED` |
| Load: 500 simulated students, realistic think time | ~170 req/s, 0 failures; search p95 200 ms, enroll p95 170 ms |
| Overload: 300 students, almost no think time | ~406 req/s, 0.14 % failures (fast 503s with `Retry-After`, no crash) |
| Kill a backend replica during traffic (40 req/s) | 800 / 800 requests OK; the replica rejoined automatically |
| Database stopped for 15 s during traffic (20 req/s) | 640 / 640 catalogue requests OK (served `STALE` from cache); writes fail fast with 503; full recovery ≤ 1 s after the DB returned |
| Redis stopped during traffic | 360 / 360 OK (`BYPASS` → PostgreSQL) |

**Bugs found by testing and fixed** (useful for the "limitations / lessons" part of the report):
1. Holding the section lock across 8 queries made 300 simultaneous requests queue for 4 s, and 77 timed out. Fix: checks run before the lock, sections already full are rejected without locking, and the seat write is a single statement. Result: 0 errors, p95 4.2 s → 1.4 s.
2. Login held a DB connection during the bcrypt check, so a login rush exhausted the pool. Fix: release the connection before hashing.
3. Catalogue reads took a DB connection before checking the cache, so they failed during a DB outage. Fix: cache first, plus a stale-if-error copy and a circuit breaker.
4. The connection pool's exponential reconnect back-off delayed recovery after an outage. Fix: a background probe swaps in a fresh pool once the DB answers.

## 3. Correctness guarantees (how over-enrollment is prevented)
- Every enrollment runs in a short PostgreSQL transaction that locks the **student** row, then the **section** row (`SELECT … FOR UPDATE`), always in that order, so it cannot deadlock.
- The seat check and the seat increment happen under the section lock, so they cannot interleave.
- Database constraints are a second line of defence: `CHECK (enrolled_count <= capacity)` and a partial `UNIQUE` index (one active enrollment per student, course and term).
- While anyone is on a section's waitlist, direct enrollment is refused, so nobody can jump the queue. Freed seats go to the front of the queue.
- The Redis cache is never used to decide a seat; it only feeds the catalogue.
