"""Steady background traffic with a per-second report: use it in one terminal while you
kill a backend, stop the database or stop Redis in another, and watch what users experience.

    python scripts/traffic.py --base-url http://127.0.0.1:8080 --rps 40 --seconds 60

Each line shows: second, requests completed in that second, status-code counts, which replicas answered, cache status, p95 latency.
"""
import argparse
import asyncio
import random
import sys
import time
from collections import Counter

import httpx

QUERIES = ["CP", "BU", "MA", "EC", "PS", "ST", "Data", "Intro"]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--rps", type=int, default=40)
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--user", default="student2")
    args = ap.parse_args()

    async with httpx.AsyncClient(base_url=args.base_url, timeout=20) as client:
        r = await client.post("/api/auth/login", json={"username": args.user, "password": "Password123!"})
        if r.status_code != 200:
            print("login failed:", r.status_code, r.text)
            return 2
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        totals: Counter = Counter()
        buckets: dict[int, list] = {}
        start = time.monotonic()

        async def one() -> None:
            t0 = time.perf_counter()
            try:
                resp = await client.get("/api/courses", headers=headers,
                                        params={"term": "2027W", "q": random.choice(QUERIES)})
                status, served, cache = resp.status_code, resp.headers.get("X-Served-By", "-"), resp.headers.get("X-Cache", "-")
            except httpx.HTTPError as exc:
                status, served, cache = type(exc).__name__, "-", "-"
            # File each result under the second in which it COMPLETED, so slow/hung requests show up.
            done_at = int(time.monotonic() - start)
            buckets.setdefault(done_at, []).append((status, served, cache, (time.perf_counter() - t0) * 1000))

        async def reporter() -> None:
            shown = 0
            while not finished.is_set() or shown <= max(buckets, default=-1):
                await asyncio.sleep(1)
                done = int(time.monotonic() - start) - 1
                while shown <= done:
                    rows = buckets.get(shown, [])
                    codes = Counter(r[0] for r in rows)
                    totals.update(codes)
                    served = Counter(r[1] for r in rows)
                    cache = Counter(r[2] for r in rows)
                    lat = sorted(r[3] for r in rows) or [0]
                    p95 = lat[max(0, int(len(lat) * 0.95) - 1)]
                    print(f"t={shown:3d}s  completed={len(rows):3d}  status={dict(codes)}  served_by={dict(served)}  cache={dict(cache)}  p95={p95:.0f}ms", flush=True)
                    shown += 1

        finished = asyncio.Event()
        rep = asyncio.create_task(reporter())
        tasks = []
        interval = 1 / args.rps
        n = 0
        while (elapsed := time.monotonic() - start) < args.seconds:
            tasks.append(asyncio.create_task(one()))
            n += 1
            await asyncio.sleep(max(0, start + n * interval - time.monotonic()))
        await asyncio.gather(*tasks)
        finished.set()
        await rep
        ok = totals.get(200, 0)
        print(f"\nTotal: {sum(totals.values())} requests, {ok} OK, {sum(totals.values()) - ok} failed -> {dict(totals)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
