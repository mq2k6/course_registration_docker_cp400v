# Test results after fixes (2026-12-08)

Everything below was run against the fixed code in an isolated Compose project (`-p cr-test`) with
its own volumes, so the normal `course-registration` data volumes were not touched. The test stack
was removed afterwards. Host: Windows 11, Docker Desktop 29.9.3, 8 CPUs / 8 GB given to Docker.

## Fixes under test

| # | Issue found in the first round | Fix | Verified in |
|---|---|---|---|
| 1 | During a database outage, requests hung 5 s each and logins returned `TRY_AGAIN_SHORTLY` until every worker process had hit its own pool timeout | `backend/app/db.py`: each worker now runs a background probe (every 1 s; two failed probes open the breaker and close the pool), and a request waiting for a connection re-checks the breaker every second | `06-db-outage.log`, new test in `01-pytest.log` |
| 2 | `localhost` added ~210 ms to every new connection on Windows (IPv6 tried first; the port is published on IPv4 only) | Script defaults and README now use `http://127.0.0.1:8080` | `03-load-balancing.log` |
| 3 | Course search offered "Enroll" on a section the student already held | `frontend/public/app.js`: the row shows "Enrolled" or "Waitlisted #n" instead of a button | `13-ui-browser.log` |

## Results

| Log | Check | Result |
|---|---|---|
| `00-build-and-health.log` | Build, start, health (V1) | All services healthy, `migrate` exited 0, UI / assets / API docs return 200 |
| `01-pytest.log` | Backend integration suite | **24 / 24 passed** (23 existing + 1 new breaker test) |
| `02-e2e-api.log` | End-to-end API walkthrough, all roles (V2), fresh database | **83 / 83 passed** |
| `03-load-balancing.log` | Load balancing (V3) | 400 / 400 OK, even split over 3 replicas, p95 about 30 ms. Same run via `localhost`: p95 over 1 s |
| `04-race.log` | 300 students, 50 seats (V4) | Exactly 50 enrolled, 250 `SECTION_FULL`; 20 parallel clicks gave 1 enrollment; 0 server errors; breaker did not trip |
| `05-replica-kill.log` | Kill a replica under traffic (V5) | 1199 / 1199 OK; replica restarted and rejoined |
| `06-db-outage.log` | Database outage (V6) | Slowest login during the outage **1.0 s** (was 5.0 s), all others 5-8 ms with `503 DB_UNAVAILABLE` + `Retry-After`; 900 / 900 catalogue reads OK (`STALE`), worst p95 29 ms; login works again about 0.6 s after `start`; no restarts |
| `07-redis-outage.log` | Redis outage (V7) | 1040 / 1040 OK, `BYPASS` then back to `HIT` |
| `08-scale-out.log` | Scale to 5 replicas (V8) | 320 / 320 OK, even 5-way split |
| `09-persistence-backup-restore.log` | Persistence and backup/restore (V9, V10) | Enrollment survived `down` / `up`; restore rolled back to the backup |
| `10-isolation-hardening.log` | Network isolation, hardening, secrets (V11, V12) | Backend has no internet route; only `127.0.0.1:8080` published; backend / frontend / redis non-root, read-only, all capabilities dropped; secrets git-ignored |
| `11-load-test-locust.log` | Locust, 300 users, 60 s (V13) | 6,089 requests, **0 failures**, median 13 ms, p95 1.0 s (the tail is the login ramp) |
| `12-integrity-and-log-scan.log` | Data integrity and log scan after all of the above | 0 over-capacity sections, 0 counter mismatches, 0 duplicate enrollments, 0 ERROR lines, 0 tracebacks |
| `13-ui-browser.log` | Browser pass over every role | **33 / 33 passed**, no console errors |

## Notes

- The locust run was 300 users for 60 s, shorter than the README's 500 users for 2 minutes.
- `00-build-and-health.log` is from the first build of this round; `db.py` was adjusted twice after
  it (see below) and the backend image rebuilt. Logs 01-13 are all from the final build.
- The breaker fix took three iterations. The first version still left a request that was already
  queued when the database died waiting the full 5 s, because the pool library does not wake a
  caller that is between retries when the pool is closed. The final version waits in 1-second
  slices instead. Under sustained overload this means a queued request can lose its place in line
  once a second; the total wait is still capped at 5 s. The race and load tests show no failures.
- One run of the outage check stalled for about 80 s. `docker compose start db` itself took that
  long and neither nginx nor the backends received any requests in that window, so it was a
  Docker Desktop hiccup on the host; it did not recur in two later runs.
- In the browser pass, buttons were activated with scripted clicks (the automation tool's mouse
  clicks did not register). Registrar "cancel section" and saving term dates were exercised
  through the API only.
- Seat counts in course search can lag up to 10 s after a student's enroll or drop. That is the
  documented cache design (10 s TTL), not a defect; details at the end of `13-ui-browser.log`.

## Not changed

- Logins (successful or failed) are still written to the container logs only, not the audit log.
- `scripts/e2e_check.py` is new: the walkthrough behind `02-e2e-api.log`. It needs a freshly
  seeded database.
