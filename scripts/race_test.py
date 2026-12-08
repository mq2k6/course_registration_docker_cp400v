"""Registration-rush race test: N students hit "Enroll" on the same section at the same instant.

Passes only if exactly `capacity` students get a seat (no over-enrollment) and one student
spamming the button 20 times in parallel ends up enrolled exactly once.

    pip install httpx
    python scripts/race_test.py --base-url http://127.0.0.1:8080 --students 300 --capacity 50

The script creates its own throw-away course and sections through the registrar API and
cancels them afterwards, so it can be run repeatedly.
"""
import argparse
import asyncio
import random
import statistics
import sys
import time
from collections import Counter

import httpx

PASSWORD = "Password123!"


async def login(client: httpx.AsyncClient, username: str, sem: asyncio.Semaphore) -> dict | None:
    async with sem:
        r = await client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    if r.status_code != 200:
        return None
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--students", type=int, default=300)
    ap.add_argument("--capacity", type=int, default=50)
    ap.add_argument("--seed-students", type=int, default=2000, help="how many student accounts were seeded")
    ap.add_argument("--keep", action="store_true", help="do not cancel the test sections afterwards")
    args = ap.parse_args()

    limits = httpx.Limits(max_connections=args.students + 20, max_keepalive_connections=args.students + 20)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=60, limits=limits) as client:
        sem = asyncio.Semaphore(50)
        reg = await login(client, "registrar", sem)
        if reg is None:
            print("Could not log in as registrar; is the stack running and seeded?")
            return 2

        course = f"RT{random.randint(100, 999)}"
        r = await client.post("/api/registrar/courses", headers=reg, json={
            "code": course, "title": "Registration Race Test", "department": "RT"})
        if r.status_code != 201:
            print("create course failed:", r.text)
            return 2
        sections = {}
        for code, cap in (("A", args.capacity), ("B", 10)):
            r = await client.post("/api/registrar/sections", headers=reg, json={
                "course_code": course, "term_code": "2027W", "section_code": code, "days": "F",
                "start_time": "17:00", "end_time": "17:50", "capacity": cap})
            sections[code] = r.json()["section_id"]

        # Pick students without holds (every 50th seeded student has one).
        pool = [i for i in range(2, args.seed_students + 1) if i % 50 != 0]
        usernames = [f"student{i}" for i in random.sample(pool, args.students + 1)]
        print(f"Logging in {args.students + 1} students...")
        tokens = [t for t in await asyncio.gather(*(login(client, u, sem) for u in usernames)) if t]
        racers, spammer = tokens[:-1], tokens[-1]

        # ------------------------------------------------ test 1: many students, one section
        go = asyncio.Event()
        results: list[tuple[int, str, str, float]] = []

        async def enroll(headers: dict, section_id: int) -> None:
            await go.wait()
            t0 = time.perf_counter()
            resp = await client.post("/api/enrollments", headers=headers, json={"section_id": section_id})
            ms = (time.perf_counter() - t0) * 1000
            err = resp.json().get("error", {}).get("code", "") if resp.status_code != 201 else "ENROLLED"
            results.append((resp.status_code, err, resp.headers.get("X-Served-By", "?"), ms))

        tasks = [asyncio.create_task(enroll(h, sections["A"])) for h in racers]
        await asyncio.sleep(0.5)
        print(f"Firing {len(racers)} simultaneous enrollment requests at a {args.capacity}-seat section...")
        go.set()
        await asyncio.gather(*tasks)

        outcomes = Counter(err for _, err, _, _ in results)
        served = Counter(s for _, _, s, _ in results)
        lat = sorted(ms for *_, ms in results)
        cl = (await client.get(f"/api/instructor/sections/{sections['A']}/classlist", headers=reg)).json()
        print("\nOutcomes:", dict(outcomes))
        print("Requests per backend replica:", dict(served))
        print(f"Latency ms: p50={statistics.median(lat):.0f} p95={lat[int(len(lat) * 0.95) - 1]:.0f} max={lat[-1]:.0f}")
        print(f"Class list size: {len(cl['students'])}, enrolled_count: {cl['enrolled_count']}, capacity: {cl['capacity']}")
        server_errors = sum(1 for status, *_ in results if status >= 500)
        ok1 = (outcomes["ENROLLED"] == args.capacity == len(cl["students"]) == cl["enrolled_count"]
               and server_errors == 0)

        # ------------------------------------------------ test 2: one student, 20 parallel clicks
        go = asyncio.Event()
        results = []
        tasks = [asyncio.create_task(enroll(spammer, sections["B"])) for _ in range(20)]
        await asyncio.sleep(0.2)
        go.set()
        await asyncio.gather(*tasks)
        dup = Counter(err for _, err, _, _ in results)
        print("\nOne student, 20 parallel requests:", dict(dup))
        ok2 = dup["ENROLLED"] == 1 and dup["ALREADY_ENROLLED"] == 19

        if not args.keep:
            for sid in sections.values():
                await client.patch(f"/api/registrar/sections/{sid}", headers=reg, json={"status": "cancelled"})

        print(f"\nTest 1 (no over-enrollment): {'PASS' if ok1 else 'FAIL'}")
        print(f"Test 2 (no duplicate enrollment): {'PASS' if ok2 else 'FAIL'}")
        return 0 if ok1 and ok2 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
