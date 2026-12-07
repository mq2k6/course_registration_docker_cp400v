"""Load test: simulated students browsing and registering during a registration rush.

    pip install locust
    locust -f scripts/locustfile.py --host http://localhost:8080 \
           --headless -u 500 -r 50 -t 2m --csv load-results/run

Each simulated student logs in once, then searches, opens course pages, checks their
schedule and occasionally enrolls or drops. 409 responses (section full, time conflict,
missing prerequisite...) are correct business outcomes, so they count as successes.
"""
import os
import random
import time

from locust import HttpUser, between, task
from locust.exception import StopUser

PASSWORD = "Password123!"
SEED_STUDENTS = int(os.getenv("SEED_STUDENTS", "2000"))
TERM = os.getenv("TERM_CODE", "2027W")
QUERIES = ["CP", "BU", "MA1", "EC", "PS", "ST2", "Data", "Intro", "Management", "BI", "CP3", "BU2", "Calculus"]
COURSES = ["CP104", "CP164", "CP213", "CP317", "CP363", "BU111", "BU127", "BU283", "MA103", "EC120", "PS101", "ST230"]


class Student(HttpUser):
    wait_time = between(float(os.getenv("THINK_MIN", "1")), float(os.getenv("THINK_MAX", "4")))

    def on_start(self) -> None:
        self.sections: list[int] = []
        self.enrolled: list[int] = []
        n = random.choice([i for i in range(2, SEED_STUDENTS + 1) if i % 50 != 0])
        for attempt in range(5):  # like a real user, retry the login if the service is momentarily busy
            r = self.client.post("/api/auth/login", json={"username": f"student{n}", "password": PASSWORD}, name="login")
            if r.status_code == 200:
                self.client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
                return
            time.sleep(1 + attempt)
        raise StopUser()

    @task(6)
    def search(self) -> None:
        params = {"term": TERM, "q": random.choice(QUERIES), "page_size": 25}
        if random.random() < 0.3:
            params["available_only"] = "true"
        with self.client.get("/api/courses", params=params, name="search courses", catch_response=True) as r:
            if r.status_code == 200:
                self.sections = [s["section_id"] for s in r.json()["results"] if s["seats_available"] > 0]

    @task(2)
    def course_detail(self) -> None:
        self.client.get(f"/api/courses/{random.choice(COURSES)}", params={"term": TERM}, name="course detail")

    @task(2)
    def schedule(self) -> None:
        r = self.client.get("/api/schedule", params={"term": TERM}, name="my schedule")
        if r.status_code == 200:
            self.enrolled = [e["section_id"] for e in r.json()["enrolled"]]

    @task(2)
    def enroll(self) -> None:
        if not self.sections:
            return
        with self.client.post("/api/enrollments", json={"section_id": random.choice(self.sections)},
                              name="enroll", catch_response=True) as r:
            if r.status_code in (201, 409):
                r.success()

    @task(1)
    def drop(self) -> None:
        if not self.enrolled:
            return
        with self.client.delete(f"/api/enrollments/{self.enrolled.pop()}", name="drop", catch_response=True) as r:
            if r.status_code in (200, 404, 409):
                r.success()
