// Course Registration prototype UI. Plain JS, no build step.
// All API calls go to /api on the same origin; nginx proxies them to the backend replicas.
"use strict";

const state = { token: sessionStorage.getItem("token"), user: null, terms: [], term: null, tab: null };
const $ = (sel) => document.querySelector(sel);

// Build DOM nodes safely (text is never parsed as HTML, which prevents XSS).
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (v === true) el.setAttribute(k, "");
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c != null) el.append(c instanceof Node ? c : String(c));
  return el;
}

function toast(message, kind = "") {
  const t = $("#toast");
  t.textContent = message;
  t.className = `toast ${kind}`;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.add("hidden"), 4000);
}

async function api(path, { method = "GET", body } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const res = await fetch(`/api${path}`, { method, headers, body: body ? JSON.stringify(body) : undefined });
  $("#served-by").textContent = res.headers.get("X-Served-By") || "-";
  $("#cache-status").textContent = res.headers.get("X-Cache") || "-";
  $("#latency").textContent = res.headers.get("X-Response-Time-ms") ? `${res.headers.get("X-Response-Time-ms")} ms` : "-";
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && state.token) { logout(); throw new Error("Session expired, please sign in again"); }
  if (!res.ok) {
    const err = new Error(data.error?.message || data.detail?.[0]?.msg || `Request failed (${res.status})`);
    err.code = data.error?.code;
    throw err;
  }
  return data;
}

const run = (fn) => async (...args) => {
  try { await fn(...args); } catch (e) { toast(e.message, "bad"); }
};

// ------------------------------------------------------------------ session
async function login(ev) {
  ev.preventDefault();
  const form = new FormData(ev.target);
  $("#login-error").textContent = "";
  try {
    const data = await api("/auth/login", { method: "POST", body: { username: form.get("username"), password: form.get("password") } });
    state.token = data.access_token;
    sessionStorage.setItem("token", state.token);
    await start();
  } catch (e) { $("#login-error").textContent = e.message; }
}

function logout() {
  state.token = null; state.user = null;
  sessionStorage.removeItem("token");
  $("#app-view").classList.add("hidden"); $("#who").classList.add("hidden");
  $("#login-view").classList.remove("hidden");
}

const TABS = {
  student: [["search", "Course search"], ["schedule", "My schedule"], ["notifications", "Notifications"]],
  instructor: [["teaching", "My sections"], ["notifications", "Notifications"]],
  registrar: [["manage", "Sections"], ["terms", "Registration periods"], ["audit", "Audit log"]],
  admin: [["system", "System health"], ["audit", "Audit log"]],
};

async function start() {
  state.user = await api("/auth/me");
  state.terms = await api("/terms");
  state.term = (state.terms.find((t) => t.registration_open) || state.terms[0])?.code;
  $("#who-name").textContent = state.user.full_name;
  $("#who-role").textContent = state.user.role;
  $("#login-view").classList.add("hidden");
  $("#app-view").classList.remove("hidden"); $("#who").classList.remove("hidden");
  show(TABS[state.user.role][0][0]);
}

async function show(tab) {
  state.tab = tab;
  const tabs = $("#tabs");
  tabs.replaceChildren(...TABS[state.user.role].map(([id, label]) =>
    h("button", { class: id === tab ? "active" : "", onclick: () => show(id) }, label)));
  const panel = $("#panel");
  panel.replaceChildren(h("p", { class: "muted" }, "Loading..."));
  try { panel.replaceChildren(await VIEWS[tab]()); } catch (e) { panel.replaceChildren(h("p", { class: "error" }, e.message)); }
  if (state.user.role === "student" || state.user.role === "instructor") refreshBadge();
}

async function refreshBadge() {
  const unread = await api("/notifications?unread_only=true").catch(() => []);
  const btn = [...$("#tabs").children].find((b) => b.textContent.startsWith("Notifications"));
  if (btn && unread.length) btn.append(h("span", { class: "badge" }, unread.length));
}

const termSelect = (onchange) => h("select", { onchange: (e) => { state.term = e.target.value; onchange(); } },
  state.terms.map((t) => h("option", { value: t.code, selected: t.code === state.term }, `${t.name}${t.registration_open ? "" : " (closed)"}`)));

const seats = (r) => h("span", { class: r.seats_available === 0 ? "seats-none" : r.seats_available <= 5 ? "seats-low" : "seats-ok" },
  `${r.seats_available} / ${r.capacity}`);
const when = (r) => `${r.days} ${r.start_time}-${r.end_time}`;

// ------------------------------------------------------------------ student views
const VIEWS = {
  async search() {
    const q = h("input", { type: "search", placeholder: "Course code or title, e.g. CP4 or cloud" });
    const dept = h("select", {}, h("option", { value: "" }, "All departments"), (await api("/departments")).map((d) => h("option", { value: d }, d)));
    const avail = h("input", { type: "checkbox" });
    const results = h("div");
    const load = run(async () => {
      const params = new URLSearchParams({ term: state.term, page_size: 100 });
      if (q.value.trim()) params.set("q", q.value.trim());
      if (dept.value) params.set("department", dept.value);
      if (avail.checked) params.set("available_only", "true");
      // The student's own schedule, so sections they already hold show a status instead of a button.
      const [data, mine] = await Promise.all([api(`/courses?${params}`), api(`/schedule?term=${state.term}`).catch(() => null)]);
      const enrolled = new Set((mine?.enrolled || []).map((e) => e.section_id));
      const waiting = new Map((mine?.waitlisted || []).map((w) => [w.section_id, w.position]));
      results.replaceChildren(
        h("p", { class: "muted" }, `${data.total} section${data.total === 1 ? "" : "s"}`),
        h("table", {}, h("thead", {}, h("tr", {}, ["Course", "Title", "Sec", "Time", "Location", "Instructor"].map((t) => h("th", {}, t)),
          h("th", { class: "num" }, "Seats"), h("th", { class: "num" }, "Waitlist"), h("th", {}))),
          h("tbody", {}, data.results.map((r) => h("tr", {},
            h("td", {}, h("b", {}, r.course)), h("td", {}, r.title), h("td", {}, r.section), h("td", {}, when(r)),
            h("td", {}, r.location || ""), h("td", {}, r.instructor || "TBA"), h("td", { class: "num" }, seats(r)),
            h("td", { class: "num" }, r.waitlist_length),
            h("td", {}, enrolled.has(r.section_id) ? h("span", { class: "status-in" }, "Enrolled")
              : waiting.has(r.section_id) ? h("span", { class: "status-wait" }, `Waitlisted #${waiting.get(r.section_id)}`)
              : (r.seats_available > 0 && r.waitlist_length === 0)
              ? h("button", { onclick: run(async () => { const d = await api("/enrollments", { method: "POST", body: { section_id: r.section_id } }); toast(`Enrolled in ${d.course}-${d.section}`, "ok"); load(); }) }, "Enroll")
              : h("button", { class: "secondary", onclick: run(async () => { const d = await api("/waitlist", { method: "POST", body: { section_id: r.section_id } }); toast(`Waitlisted for ${d.course}-${d.section}: position #${d.position}`, "ok"); load(); }) }, "Join waitlist"))))))
      );
    });
    q.addEventListener("keydown", (e) => e.key === "Enter" && load());
    load();
    return h("div", { class: "card" }, h("div", { class: "filters" }, termSelect(load), q, dept,
      h("label", { class: "inline" }, avail, "Open seats only"), h("button", { onclick: load }, "Search")), results);
  },

  async schedule() {
    const s = await api(`/schedule?term=${state.term}`);
    return h("div", {},
      h("div", { class: "card" }, h("div", { class: "filters" }, termSelect(() => show("schedule")),
        h("span", { class: "muted" }, `${s.total_credits} credits (limit ${state.user.max_credits})`)),
        h("h2", {}, "Enrolled"),
        s.enrolled.length ? h("table", {}, h("thead", {}, h("tr", {}, ["Course", "Title", "Sec", "Time", "Location", "Instructor", "Via", ""].map((t) => h("th", {}, t)))),
          h("tbody", {}, s.enrolled.map((r) => h("tr", {}, h("td", {}, h("b", {}, r.course)), h("td", {}, r.title), h("td", {}, r.section),
            h("td", {}, when(r)), h("td", {}, r.location || ""), h("td", {}, r.instructor || "TBA"), h("td", {}, r.source),
            h("td", {}, h("button", { class: "danger", onclick: run(async () => {
              if (!confirmDrop(r)) return;
              const d = await api(`/enrollments/${r.section_id}`, { method: "DELETE" });
              toast(`Dropped ${d.course}-${d.section}${d.waitlist_promoted ? ` (seat given to the next waitlisted student)` : ""}`, "ok");
              show("schedule");
            }) }, "Drop"))))))
          : h("p", { class: "muted" }, "No courses yet.")),
      h("div", { class: "card" }, h("h2", {}, "Waitlists"),
        s.waitlisted.length ? h("table", {}, h("thead", {}, h("tr", {}, ["Course", "Title", "Sec", "Position", ""].map((t) => h("th", {}, t)))),
          h("tbody", {}, s.waitlisted.map((r) => h("tr", {}, h("td", {}, h("b", {}, r.course)), h("td", {}, r.title), h("td", {}, r.section),
            h("td", {}, `#${r.position}`),
            h("td", {}, h("button", { class: "secondary", onclick: run(async () => { await api(`/waitlist/${r.section_id}`, { method: "DELETE" }); toast("Left waitlist"); show("schedule"); }) }, "Leave"))))))
          : h("p", { class: "muted" }, "You are not on any waitlists.")));
  },

  async notifications() {
    const list = await api("/notifications");
    const unread = list.filter((n) => !n.read_at);
    await Promise.all(unread.map((n) => api(`/notifications/${n.id}/read`, { method: "POST" }).catch(() => null)));
    return h("div", { class: "card" }, h("h2", {}, "Notifications"),
      list.length ? list.map((n) => h("div", { class: `notice ${n.read_at ? "" : "unread"}` }, h("div", {}, n.message),
        h("div", { class: "muted" }, new Date(n.created_at).toLocaleString()))) : h("p", { class: "muted" }, "Nothing yet."));
  },

  // ---------------------------------------------------------------- instructor
  async teaching() {
    const sections = await api("/instructor/sections");
    const detail = h("div");
    return h("div", {}, h("div", { class: "card" }, h("h2", {}, "Sections you teach"),
      h("table", {}, h("thead", {}, h("tr", {}, ["Term", "Course", "Title", "Sec", "Time", "Location"].map((t) => h("th", {}, t)), h("th", { class: "num" }, "Enrolled"), h("th", {}))),
        h("tbody", {}, sections.map((r) => h("tr", {}, h("td", {}, r.term), h("td", {}, h("b", {}, r.course)), h("td", {}, r.title), h("td", {}, r.section),
          h("td", {}, when(r)), h("td", {}, r.location || ""), h("td", { class: "num" }, `${r.enrolled_count} / ${r.capacity}`),
          h("td", {}, h("button", { class: "secondary", onclick: run(async () => {
            const c = await api(`/instructor/sections/${r.section_id}/classlist`);
            detail.replaceChildren(h("div", { class: "card" }, h("h2", {}, `Class list: ${c.course}-${c.section} (${c.term})`),
              c.students.length ? h("table", {}, h("thead", {}, h("tr", {}, ["Student #", "Name", "Email", "Enrolled"].map((t) => h("th", {}, t)))),
                h("tbody", {}, c.students.map((s) => h("tr", {}, h("td", {}, s.student_number), h("td", {}, s.full_name), h("td", {}, s.email), h("td", {}, new Date(s.enrolled_at).toLocaleString())))))
                : h("p", { class: "muted" }, "No students enrolled.")));
          }) }, "Class list"))))))), detail);
  },

  // ---------------------------------------------------------------- registrar
  async manage() {
    const q = h("input", { type: "search", placeholder: "Course code or title" });
    const results = h("div");
    const load = run(async () => {
      const params = new URLSearchParams({ term: state.term, page_size: 100 });
      if (q.value.trim()) params.set("q", q.value.trim());
      const data = await api(`/courses?${params}`);
      results.replaceChildren(h("table", {}, h("thead", {}, h("tr", {}, ["Course", "Sec", "Time", "Instructor"].map((t) => h("th", {}, t)),
        h("th", { class: "num" }, "Enrolled"), h("th", { class: "num" }, "Waitlist"), h("th", {}, "Capacity"), h("th", {}))),
        h("tbody", {}, data.results.map((r) => {
          const cap = h("input", { type: "number", min: 0, value: r.capacity });
          return h("tr", {}, h("td", {}, h("b", {}, r.course), " ", h("span", { class: "muted" }, r.title)), h("td", {}, r.section), h("td", {}, when(r)),
            h("td", {}, r.instructor || "TBA"), h("td", { class: "num" }, r.enrolled_count), h("td", { class: "num" }, r.waitlist_length),
            h("td", {}, h("span", { class: "inline" }, cap, h("button", { class: "secondary", onclick: run(async () => {
              const d = await api(`/registrar/sections/${r.section_id}`, { method: "PATCH", body: { capacity: Number(cap.value) } });
              toast(`Capacity updated${d.waitlist_promoted ? `; ${d.waitlist_promoted} waitlisted student(s) enrolled` : ""}`, "ok"); load();
            }) }, "Save"))),
            h("td", {}, h("button", { class: "danger", onclick: run(async () => {
              if (!window.confirm(`Cancel ${r.course}-${r.section}? All enrolled students will be dropped and notified.`)) return;
              const d = await api(`/registrar/sections/${r.section_id}`, { method: "PATCH", body: { status: "cancelled" } });
              toast(`Cancelled; ${d.changes.students_dropped} students dropped`, "ok"); load();
            }) }, "Cancel")));
        }))));
    });
    q.addEventListener("keydown", (e) => e.key === "Enter" && load());
    load();
    return h("div", { class: "card" }, h("div", { class: "filters" }, termSelect(load), q, h("button", { onclick: load }, "Search")), results);
  },

  async terms() {
    state.terms = await api("/terms");
    const local = (iso) => { const d = new Date(iso); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
    return h("div", { class: "grid2" }, state.terms.map((t) => {
      const opens = h("input", { type: "datetime-local", value: local(t.registration_opens_at) });
      const closes = h("input", { type: "datetime-local", value: local(t.registration_closes_at) });
      const drop = h("input", { type: "datetime-local", value: local(t.drop_deadline) });
      return h("div", { class: "card" }, h("h2", {}, `${t.name} `, h("span", { class: "muted" }, t.registration_open ? "open" : "closed")),
        h("label", {}, "Registration opens", opens), h("label", {}, "Registration closes", closes), h("label", {}, "Drop deadline", drop),
        h("button", { onclick: run(async () => {
          await api(`/registrar/terms/${t.code}`, { method: "PATCH", body: {
            registration_opens_at: new Date(opens.value).toISOString(), registration_closes_at: new Date(closes.value).toISOString(),
            drop_deadline: new Date(drop.value).toISOString() } });
          toast("Registration period updated", "ok"); show("terms");
        }) }, "Save"));
    }));
  },

  async audit() {
    const rows = await api("/registrar/audit?limit=200");
    return h("div", { class: "card" }, h("h2", {}, "Audit log (latest 200)"),
      h("table", {}, h("thead", {}, h("tr", {}, ["Time", "Actor", "Action", "Entity", "Details"].map((t) => h("th", {}, t)))),
        h("tbody", {}, rows.map((r) => h("tr", {}, h("td", {}, new Date(r.created_at).toLocaleString()), h("td", {}, r.actor || "system"),
          h("td", {}, r.action), h("td", {}, `${r.entity} ${r.entity_id ?? ""}`), h("td", {}, h("pre", {}, JSON.stringify(r.details))))))));
  },

  // ---------------------------------------------------------------- IT admin
  async system() {
    const s = await api("/admin/system");
    const stat = (label, value) => h("div", {}, h("div", { class: "stat" }, value), h("div", { class: "stat-label" }, label));
    return h("div", {},
      h("div", { class: "card" }, h("h2", {}, `Instance ${s.instance}`), h("p", { class: "muted" }, "Refresh to see requests land on different backend replicas."),
        h("div", { class: "grid2" }, stat("Uptime (s)", s.uptime_seconds), stat("Cache", s.cache),
          stat("DB pool in use", `${(s.db_pool.pool_size ?? 0) - (s.db_pool.pool_available ?? 0)} / ${s.db_pool.pool_max}`),
          stat("Requests waiting for DB", s.db_pool.requests_waiting ?? 0))),
      h("div", { class: "card" }, h("h2", {}, "Data"), h("div", { class: "grid2" },
        stat("Users", s.data.users), stat("Open sections", s.data.open_sections), stat("Active enrollments", s.data.active_enrollments),
        stat("Waitlisted", s.data.waiting), stat("Over-enrolled sections", s.data.over_enrolled_sections), stat("Database size", s.data.database_size))),
      h("button", { onclick: () => show("system") }, "Refresh"));
  },
};

function confirmDrop(r) { return window.confirm(`Drop ${r.course}-${r.section}?`); }

$("#login-form").addEventListener("submit", login);
$("#logout").addEventListener("click", logout);
if (state.token) start().catch(logout);
