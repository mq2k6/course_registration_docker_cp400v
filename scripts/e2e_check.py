"""End-to-end API walk-through of every role, through nginx. Prints PASS/FAIL per check.

Run against a freshly seeded stack (`docker compose down -v && docker compose up -d`): it relies
on the seed state (CP400V-A full at 3/3) and changes it.

    python scripts/e2e_check.py
"""
import sys
import httpx

B = "http://127.0.0.1:8080"
PW = "Password123!"
c = httpx.Client(base_url=B, timeout=20)
fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"   [{detail}]" if detail and not cond else ""))
    if not cond:
        fails.append(name)


def login(u, pw=PW):
    r = c.post("/api/auth/login", json={"username": u, "password": pw})
    return r


def hdr(u):
    r = login(u)
    assert r.status_code == 200, (u, r.status_code, r.text)
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def err(r):
    try:
        return r.json().get("error", {}).get("code")
    except Exception:
        return None


# ---------------- auth
r = login("student1", "wrong-password")
check("bad password -> 401", r.status_code == 401, f"{r.status_code} {r.text[:120]}")
r = login("nosuchuser")
check("unknown user -> 401", r.status_code == 401, f"{r.status_code} {r.text[:120]}")
r = c.get("/api/courses?term=2027W")
check("no token -> 401", r.status_code == 401, f"{r.status_code}")
r = c.get("/api/auth/me", headers={"Authorization": "Bearer garbage.token.here"})
check("forged token -> 401", r.status_code == 401, f"{r.status_code}")
r = c.post("/api/auth/login", json={"username": "student1"})
check("malformed login body -> 422", r.status_code == 422, f"{r.status_code} {r.text[:120]}")

s1, s9, s50 = hdr("student1"), hdr("student9"), hdr("student50")
ins, reg, adm = hdr("instructor1"), hdr("registrar"), hdr("itadmin")
for u, h, role in (("student1", s1, "student"), ("instructor1", ins, "instructor"),
                   ("registrar", reg, "registrar"), ("itadmin", adm, "admin")):
    me = c.get("/api/auth/me", headers=h).json()
    check(f"/me for {u} has role containing '{role}'", role in str(me.get("role", "")), str(me))

# ---------------- catalogue
r = c.get("/api/terms", headers=s1)
check("terms list", r.status_code == 200 and any(t["code"] == "2027W" for t in r.json()))
r = c.get("/api/departments", headers=s1)
check("departments list", r.status_code == 200 and "CP" in r.json(), r.text[:120])
r = c.get("/api/courses", headers=s1, params={"term": "2027W"})
j = r.json()
check("course search (all)", r.status_code == 200 and j["total"] >= 100 and len(j["results"]) == j["page_size"], f"total={j.get('total')}")
r2 = c.get("/api/courses", headers=s1, params={"term": "2027W", "page": 2})
check("pagination page 2 differs", r2.status_code == 200 and r2.json()["results"][0]["section_id"] != j["results"][0]["section_id"])
r = c.get("/api/courses", headers=s1, params={"term": "2027W", "department": "CP"})
check("filter by department", r.status_code == 200 and r.json()["total"] > 0 and all(x["department"] == "CP" for x in r.json()["results"]), r.text[:150])
r = c.get("/api/courses", headers=s1, params={"term": "2027W", "q": "zzzzqqq"})
check("search with no hits -> empty", r.status_code == 200 and r.json()["total"] == 0)
r = c.get("/api/courses", headers=s1, params={"term": "2027W", "q": "'; DROP TABLE users;--"})
check("SQL-injection-looking query is harmless", r.status_code == 200 and r.json()["total"] == 0, f"{r.status_code}")
r = c.get("/api/courses/CP400V", headers=s1, params={"term": "2027W"})
check("course detail", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
r = c.get("/api/courses/NOPE999", headers=s1, params={"term": "2027W"})
check("unknown course -> 404", r.status_code == 404, f"{r.status_code}")
a = c.get("/api/courses", headers=s1, params={"term": "2027W", "q": "CP400"})
b = c.get("/api/courses", headers=s1, params={"term": "2027W", "q": "CP400"})
check("response headers: X-Served-By + X-Cache present", bool(a.headers.get("x-served-by")) and a.headers.get("x-cache") in ("HIT", "MISS"))
check("repeat read is a cache HIT", b.headers.get("x-cache") == "HIT", b.headers.get("x-cache", ""))
cp = a.json()["results"][0]
SID = cp["section_id"]
check("CP400V-A is seeded full (3/3)", cp["capacity"] == 3 and cp["enrolled_count"] == 3 and cp["seats_available"] == 0, str(cp))

# ---------------- role checks
check("student -> registrar audit forbidden", c.get("/api/registrar/audit", headers=s1).status_code == 403)
check("student -> admin system forbidden", c.get("/api/admin/system", headers=s1).status_code == 403)
check("student -> create course forbidden", c.post("/api/registrar/courses", headers=s1, json={"code": "XX100", "title": "x", "department": "XX"}).status_code == 403)
check("student -> patch section forbidden", c.patch(f"/api/registrar/sections/{SID}", headers=s1, json={"capacity": 99}).status_code == 403)
check("student -> classlist forbidden", c.get(f"/api/instructor/sections/{SID}/classlist", headers=s1).status_code == 403)
check("instructor -> enroll forbidden", c.post("/api/enrollments", headers=ins, json={"section_id": SID}).status_code == 403)
check("instructor -> admin system forbidden", c.get("/api/admin/system", headers=ins).status_code == 403)

# ---------------- V2: full section -> waitlist -> capacity increase -> auto-promotion
r = c.post("/api/enrollments", headers=s1, json={"section_id": SID})
check("student1 enroll in full section -> 409 SECTION_FULL", r.status_code == 409 and err(r) == "SECTION_FULL", f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s50, json={"section_id": SID})
check("student50 (hold) enroll -> REGISTRATION_HOLD", err(r) == "REGISTRATION_HOLD", f"{r.status_code} {r.text[:150]}")
r = c.post("/api/waitlist", headers=s50, json={"section_id": SID})
check("student50 (hold) waitlist -> REGISTRATION_HOLD", err(r) == "REGISTRATION_HOLD", f"{r.status_code} {r.text[:150]}")
r = c.post("/api/waitlist", headers=s1, json={"section_id": SID})
check("student1 joins waitlist at position 1", r.status_code == 201 and r.json().get("position") == 1, f"{r.status_code} {r.text[:150]}")
r = c.post("/api/waitlist", headers=s1, json={"section_id": SID})
check("student1 joins waitlist twice -> 409", r.status_code == 409, f"{r.status_code} {r.text[:150]}")
sch = c.get("/api/schedule", headers=s1, params={"term": "2027W"}).json()
check("schedule shows waitlisted entry", len(sch["waitlisted"]) == 1 and not sch["enrolled"], str(sch)[:200])
r = c.patch(f"/api/registrar/sections/{SID}", headers=reg, json={"capacity": 4})
check("registrar raises capacity 3 -> 4", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
sch = c.get("/api/schedule", headers=s1, params={"term": "2027W"}).json()
check("student1 auto-promoted to enrolled", len(sch["enrolled"]) == 1 and not sch["waitlisted"], str(sch)[:200])
n = c.get("/api/notifications", headers=s1).json()
check("promotion notification delivered", any("seat opened up" in str(x).lower() and "CP400V" in str(x) for x in n), str(n)[:250])
un = c.get("/api/notifications", headers=s1, params={"unread_only": "true"}).json()
if un:
    rr = c.post(f"/api/notifications/{un[0]['id']}/read", headers=s1)
    un2 = c.get("/api/notifications", headers=s1, params={"unread_only": "true"}).json()
    check("mark notification read", rr.status_code in (200, 204) and len(un2) == len(un) - 1, f"{rr.status_code}")
    rr = c.post(f"/api/notifications/{un[0]['id']}/read", headers=s9)
    check("cannot mark another user's notification", rr.status_code in (403, 404), f"{rr.status_code}")
else:
    check("unread notification exists", False)
r = c.patch(f"/api/registrar/sections/{SID}", headers=reg, json={"capacity": 2})
check("capacity below enrolled count is refused", r.status_code in (409, 422), f"{r.status_code} {r.text[:200]}")
fresh = c.get("/api/courses", headers=s1, params={"term": "2027W", "q": "CP400"})
check("cache invalidated after write (catalogue shows 4/4)", fresh.json()["results"][0]["enrolled_count"] == 4 and fresh.json()["results"][0]["capacity"] == 4, str(fresh.json()["results"][0]))

# ---------------- drop -> promotion (student9 drops, next in line promoted)
r = c.delete(f"/api/enrollments/{SID}", headers=s1)
check("student1 drops CP400V-A", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
r = c.patch(f"/api/registrar/sections/{SID}", headers=reg, json={"capacity": 3})
check("registrar lowers capacity 4 -> 3 (section full again)", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
r = c.post("/api/waitlist", headers=s1, json={"section_id": SID})
r2 = c.delete(f"/api/waitlist/{SID}", headers=s1)
check("join then leave waitlist", r.status_code == 201 and r2.status_code == 200, f"{r.status_code} {r2.status_code}")
r = c.delete(f"/api/waitlist/{SID}", headers=s1)
check("leave waitlist when not on it -> 404", r.status_code == 404, f"{r.status_code}")
r = c.post("/api/waitlist", headers=hdr("student2"), json={"section_id": SID})
check("waitlist refused without prerequisites", r.status_code == 409 and err(r) == "PREREQUISITES_NOT_MET", f"{r.status_code} {r.text[:150]}")
r = c.post("/api/waitlist", headers=s1, json={"section_id": SID})
check("student1 rejoins waitlist", r.status_code == 201, f"{r.status_code} {r.text[:150]}")
r = c.delete(f"/api/enrollments/{SID}", headers=s9)
check("student9 drops CP400V-A", r.status_code == 200 and r.json().get("waitlist_promoted"), f"{r.status_code} {r.text[:150]}")
sch = c.get("/api/schedule", headers=s1, params={"term": "2027W"}).json()
check("student1 promoted after the drop", len(sch["enrolled"]) == 1 and not sch["waitlisted"], str(sch)[:200])
r = c.delete(f"/api/enrollments/{SID}", headers=s9)
check("dropping twice -> 404/409", r.status_code in (404, 409), f"{r.status_code}")

# ---------------- enrollment rules on fresh sections
def mk(code, cap, days="M", start="07:00", end="07:50", prereq=None, term="2027W"):
    r = c.post("/api/registrar/courses", headers=reg, json={"code": code, "title": f"E2E {code}", "department": "ZZ", "prerequisites": prereq or []})
    assert r.status_code == 201, r.text
    r = c.post("/api/registrar/sections", headers=reg, json={"course_code": code, "term_code": term, "section_code": "A", "days": days, "start_time": start, "end_time": end, "capacity": cap})
    assert r.status_code == 201, r.text
    return r.json()["section_id"]


import random
tag = random.randint(100, 899)
s4 = hdr("student4")
A = mk(f"ZZ{tag}", 5, "T", "07:00", "07:50")
Bc = mk(f"ZY{tag}", 5, "T", "07:30", "08:20")          # overlaps A
P = mk(f"ZX{tag}", 5, "W", "07:00", "07:50", prereq=[f"ZZ{tag}"])
SP = mk(f"ZW{tag}", 5, "R", "07:00", "07:50", term="2027S")   # registration not open yet
check("duplicate course code -> 409", c.post("/api/registrar/courses", headers=reg, json={"code": f"ZZ{tag}", "title": "dup", "department": "ZZ"}).status_code == 409)
r = c.post("/api/registrar/sections", headers=reg, json={"course_code": f"ZZ{tag}", "term_code": "2027W", "section_code": "B", "days": "T", "start_time": "09:00", "end_time": "08:00", "capacity": 5})
check("section with end before start -> 422", r.status_code == 422, f"{r.status_code} {r.text[:150]}")
r = c.post("/api/registrar/sections", headers=reg, json={"course_code": f"ZZ{tag}", "term_code": "2027W", "section_code": "C", "days": "T", "start_time": "09:00", "end_time": "09:50", "capacity": -1})
check("negative capacity -> 422", r.status_code == 422, f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": A})
check("enroll in open section -> 201", r.status_code == 201, f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": A})
check("enroll twice -> ALREADY_ENROLLED", err(r) == "ALREADY_ENROLLED", f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": Bc})
check("time conflict refused", r.status_code == 409 and "CONFLICT" in str(err(r)), f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": P})
check("missing prerequisite refused", r.status_code == 409 and "PREREQ" in str(err(r)), f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": SP})
check("term not open for registration refused", r.status_code == 409 and "REGISTRATION" in str(err(r)), f"{r.status_code} {r.text[:150]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": 99999999})
check("unknown section -> 404", r.status_code == 404, f"{r.status_code}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": "abc"})
check("invalid section id type -> 422", r.status_code == 422, f"{r.status_code}")
r = c.post("/api/waitlist", headers=s4, json={"section_id": Bc})
check("waitlist on a section with free seats refused", r.status_code == 409, f"{r.status_code} {r.text[:150]}")

# credit limit: student1 max 2.5 credits = 5 half-credit courses
s5 = hdr("student5")
mx = c.get("/api/auth/me", headers=s5).json()["max_credits"]
codes = []
for i in range(int(mx / 0.5) + 1):
    sid = mk(f"Z{chr(65 + i)}{tag}C", 5, "F", f"{7 + i:02d}:00", f"{7 + i:02d}:50")
    codes.append(c.post("/api/enrollments", headers=s5, json={"section_id": sid}))
check(f"credit limit: first {int(mx / 0.5)} enrollments succeed", all(x.status_code == 201 for x in codes[:-1]), str([x.status_code for x in codes]))
check("credit limit: next one refused", codes[-1].status_code == 409 and "CREDIT" in str(err(codes[-1])), f"{codes[-1].status_code} {codes[-1].text[:150]}")
tot = c.get("/api/schedule", headers=s5, params={"term": "2027W"}).json()["total_credits"]
check("schedule total_credits equals max", float(tot) == float(mx), f"{tot} vs {mx}")

# cancel section -> students notified & removed
r = c.patch(f"/api/registrar/sections/{A}", headers=reg, json={"status": "cancelled"})
check("registrar cancels a section", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
sch = c.get("/api/schedule", headers=s4, params={"term": "2027W"}).json()
check("cancelled section leaves student's schedule", all(e["section_id"] != A for e in sch["enrolled"]), str(sch)[:200])
n = c.get("/api/notifications", headers=s4).json()
check("student notified of cancellation", any("cancel" in str(x).lower() for x in n), str(n)[:200])
r = c.post("/api/enrollments", headers=hdr("student6"), json={"section_id": A})
check("cannot enroll in cancelled section", r.status_code in (404, 409), f"{r.status_code} {r.text[:150]}")

# registration dates
t = next(x for x in c.get("/api/terms", headers=reg).json() if x["code"] == "2027S")
r = c.patch("/api/registrar/terms/2027S", headers=reg, json={"registration_opens_at": "2026-12-01T00:00:00Z", "registration_closes_at": t["registration_closes_at"], "drop_deadline": t["drop_deadline"]})
check("registrar edits term dates", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
r = c.post("/api/enrollments", headers=s4, json={"section_id": SP})
check("enrollment works once the term is opened", r.status_code == 201, f"{r.status_code} {r.text[:150]}")
r = c.patch("/api/registrar/terms/2027S", headers=reg, json={"registration_opens_at": "2027-05-01T00:00:00Z", "registration_closes_at": "2027-04-01T00:00:00Z", "drop_deadline": t["drop_deadline"]})
check("term with close before open -> 422", r.status_code == 422, f"{r.status_code} {r.text[:150]}")
c.patch("/api/registrar/terms/2027S", headers=reg, json={"registration_opens_at": t["registration_opens_at"], "registration_closes_at": t["registration_closes_at"], "drop_deadline": t["drop_deadline"]})

# ---------------- instructor
r = c.get("/api/instructor/sections", headers=ins)
mine = r.json()
check("instructor1 sees own sections incl. CP400V-A", r.status_code == 200 and any(x["section_id"] == SID for x in mine), r.text[:200])
r = c.get(f"/api/instructor/sections/{SID}/classlist", headers=ins)
cl = r.json()
check("classlist for own section (3 students, matches count)", r.status_code == 200 and len(cl["students"]) == 3 == cl["enrolled_count"], r.text[:200])
other = next(x["section_id"] for x in j["results"] if x["section_id"] not in {m["section_id"] for m in mine})
r = c.get(f"/api/instructor/sections/{other}/classlist", headers=ins)
check("classlist for someone else's section -> 403", r.status_code == 403, f"{r.status_code}")

# ---------------- admin / audit
r = c.get("/api/admin/system", headers=adm)
sysj = r.json()
check("admin system health", r.status_code == 200 and sysj["cache"] == "ok" and sysj["data"]["over_enrolled_sections"] == 0, r.text[:200])
for who, h in (("registrar", reg), ("itadmin", adm)):
    r = c.get("/api/registrar/audit", headers=h, params={"limit": 200})
    check(f"audit log readable by {who}", r.status_code == 200 and len(r.json()) > 5, f"{r.status_code} {r.text[:120]}")
aud = str(r.json())
check("audit log records capacity change and waitlist promotion", "capacity" in aud.lower() and "waitlist_promote" in aud, aud[:300])
check("audit log does not leak password or token", PW not in aud and "eyJ" not in aud)

# ---------------- edge / proxy
r = c.get("/nonexistent/route")
check("SPA fallback serves index.html", r.status_code == 200 and "<html" in r.text.lower())
r = c.get("/api/nonexistent", headers=s1)
check("unknown API route -> 404 JSON", r.status_code == 404 and r.headers["content-type"].startswith("application/json"), f"{r.status_code} {r.headers.get('content-type')}")
r = c.post("/api/enrollments", headers=s1, content=b"x" * 100_000)
check("oversized body rejected (413)", r.status_code == 413, f"{r.status_code}")
r = c.get("/")
check("security headers on UI", r.headers.get("x-frame-options") == "DENY" and "default-src 'self'" in r.headers.get("content-security-policy", ""))

print(f"\n{len(fails)} failed" if fails else "\nALL PASSED")
for f in fails:
    print("  -", f)
sys.exit(1 if fails else 0)
