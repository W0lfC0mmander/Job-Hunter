#!/usr/bin/env python3
"""Job Hunter: a local job search + application tracker.

Standard library only (no pip install needed). Run:  python3 app.py
Then open http://localhost:8000 (it opens automatically).
All data stays on your computer in data/jobs.db.
"""
import argparse
import csv
import html
import io
import json
import re
import sqlite3
import threading
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "data" / "jobs.db"
INDEX = BASE / "static" / "index.html"

STATUSES = ["new", "saved", "applied", "interview", "offer", "rejected", "hidden"]
LEVELS = ["any", "internship", "entry"]
DEFAULT_PROFILE = {
    "name": "", "email": "", "major": "", "level": "internship",
    "titles": "", "skills": "", "location": "", "remote_only": False, "resume": "",
}

# ----------------------------------------------------------------- database


@contextmanager
def conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db():
    with conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS jobs(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              source TEXT, ext_id TEXT, title TEXT, company TEXT, location TEXT,
              url TEXT, description TEXT, posted TEXT,
              score INTEGER DEFAULT 0, matched TEXT DEFAULT '[]',
              status TEXT DEFAULT 'new', notes TEXT DEFAULT '',
              applied_on TEXT, updated_on TEXT, created_on TEXT,
              UNIQUE(source, ext_id)
            );
            """
        )


# ------------------------------------------------------------------ helpers


def split_terms(s):
    return [t.strip().lower() for t in re.split(r"[,\n;]+", s or "") if t.strip()]


def strip_html(s):
    s = re.sub(r"<(script|style).*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def safe_url(u):
    u = (u or "").strip()
    return u if re.match(r"^https?://", u, re.I) else ""


def term_in(term, text):
    """Whole-term match, so 'java' does not match 'javascript' and 'c++' works."""
    return re.search(r"(?<![a-z0-9+#])" + re.escape(term) + r"(?![a-z0-9+#])", text) is not None


SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead|director|manager|head of|vp)\b", re.I)
ENTRY = re.compile(r"\b(junior|jr\.?|entry|new grad|graduate|associate|early career|apprentice)\b", re.I)


def score_job(job, profile):
    """Return (score 0-100, matched skill list). Simple, explainable keyword scoring."""
    skills = split_terms(profile.get("skills"))
    titles = split_terms(profile.get("titles")) or split_terms(profile.get("major"))
    title = (job.get("title") or "").lower()
    text = title + " " + (job.get("description") or "").lower()

    matched = [s for s in skills if term_in(s, text)]
    skill_part = min(1.0, len(matched) / min(len(skills), 6)) if skills else 0.0

    title_part = 0.0
    for t in titles:
        words = [w for w in t.split() if len(w) > 1]
        if words:
            title_part = max(title_part, sum(term_in(w, title) for w in words) / len(words))

    score = 55 * skill_part + 40 * title_part
    level = profile.get("level", "any")
    if level == "internship" and "intern" in title:
        score += 10
    elif level == "entry" and ENTRY.search(title):
        score += 10
    if level in ("internship", "entry") and SENIOR.search(title):
        score -= 30
    loc = (profile.get("location") or "").strip().lower()
    if loc and loc in (job.get("location") or "").lower():
        score += 5
    return max(0, min(100, round(score))), matched


def get_profile(c=None):
    def read(cc):
        row = cc.execute("SELECT v FROM kv WHERE k='profile'").fetchone()
        p = dict(DEFAULT_PROFILE)
        if row:
            p.update(json.loads(row["v"]))
        return p

    if c is not None:
        return read(c)
    with conn() as cc:
        return read(cc)


def rescore_all(c, profile):
    rows = c.execute("SELECT id, title, description, location FROM jobs").fetchall()
    for r in rows:
        s, m = score_job(dict(r), profile)
        c.execute("UPDATE jobs SET score=?, matched=? WHERE id=?", (s, json.dumps(m), r["id"]))


def now():
    return datetime.now().isoformat(timespec="seconds")


# ----------------------------------------------------------------- fetchers
# Free, key-less public job APIs. Each returns a list of normalized job dicts.


def http_json(url, timeout=20):
    req = urllib.request.Request(
        url, headers={"User-Agent": "JobHunter/1.0 (personal use)", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def fetch_remotive(query):
    d = http_json("https://remotive.com/api/remote-jobs?limit=50&search=" + urllib.parse.quote(query))
    out = []
    for j in d.get("jobs", []):
        loc = j.get("candidate_required_location") or ""
        out.append(dict(
            source="Remotive", ext_id=str(j.get("id")), title=j.get("title", ""),
            company=j.get("company_name", ""), location=("Remote - " + loc) if loc else "Remote",
            url=safe_url(j.get("url")), description=strip_html(j.get("description")),
            posted=(j.get("publication_date") or "")[:10]))
    return out


def fetch_arbeitnow(_query=None):
    d = http_json("https://www.arbeitnow.com/api/job-board-api")
    out = []
    for j in d.get("data", []):
        ts = j.get("created_at")
        posted = ""
        if isinstance(ts, (int, float)):
            posted = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
        loc = j.get("location") or ""
        if j.get("remote"):
            loc = ("Remote - " + loc) if loc else "Remote"
        out.append(dict(
            source="Arbeitnow", ext_id=str(j.get("slug")), title=j.get("title", ""),
            company=j.get("company_name", ""), location=loc, url=safe_url(j.get("url")),
            description=strip_html(j.get("description")), posted=posted))
    return out


def fetch_muse(level_name, page):
    qs = {"page": page}
    if level_name:
        qs["level"] = level_name
    d = http_json("https://www.themuse.com/api/public/jobs?" + urllib.parse.urlencode(qs))
    out = []
    for j in d.get("results", []):
        locs = ", ".join(x.get("name", "") for x in j.get("locations", []))
        out.append(dict(
            source="The Muse", ext_id=str(j.get("id")), title=j.get("name", ""),
            company=(j.get("company") or {}).get("name", ""), location=locs,
            url=safe_url((j.get("refs") or {}).get("landing_page")),
            description=strip_html(j.get("contents")), posted=(j.get("publication_date") or "")[:10]))
    return out


def relevant(job, words):
    title = (job["title"] or "").lower()
    return any(term_in(w, title) for w in words)


def run_search(profile):
    queries = split_terms(profile.get("titles")) or split_terms(profile.get("major"))
    if not queries:
        raise ValueError("Add at least one target job title (or your major) in the Profile tab first.")
    queries = queries[:4]
    words = sorted({w for q in queries for w in q.split() if len(w) > 2})
    level = profile.get("level", "any")
    muse_level = {"internship": "Internship", "entry": "Entry Level"}.get(level, "")

    tasks = [("Remotive", fetch_remotive, (q,), False) for q in queries]
    tasks.append(("Arbeitnow", fetch_arbeitnow, (None,), True))
    tasks += [("The Muse", fetch_muse, (muse_level, p), True) for p in (1, 2, 3)]

    found, errors = [], {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = [(name, ex.submit(fn, *args), filt) for name, fn, args, filt in tasks]
        for name, fut, filt in futures:
            try:
                jobs = fut.result()
                found += [j for j in jobs if relevant(j, words)] if filt else jobs
            except Exception as e:  # network down, API changed, etc.
                errors[name] = str(e)[:120]

    if profile.get("remote_only"):
        found = [j for j in found if "remote" in (j["location"] or "").lower()]

    added = 0
    stamp = now()
    with conn() as c:
        for j in found:
            if not j["url"] or not j["title"]:
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO jobs(source, ext_id, title, company, location, url, description,"
                " posted, status, created_on, updated_on) VALUES(?,?,?,?,?,?,?,?, 'new', ?, ?)",
                (j["source"], j["ext_id"], j["title"], j["company"], j["location"], j["url"],
                 j["description"], j["posted"], stamp, stamp))
            added += cur.rowcount
        rescore_all(c, profile)
    return {"added": added, "checked": len(found), "errors": errors}


# ------------------------------------------------------------------ API


def row_out(r, full=False):
    d = dict(r)
    d["matched"] = json.loads(d.get("matched") or "[]")
    desc = d.pop("description", "") or ""
    if full:
        d["description"] = desc
    else:
        d["snippet"] = desc[:320]
    return d


def api_list_jobs():
    with conn() as c:
        rows = c.execute("SELECT * FROM jobs ORDER BY score DESC, posted DESC, id DESC").fetchall()
    return [row_out(r) for r in rows]


def api_get_job(job_id):
    with conn() as c:
        r = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not r:
        raise LookupError("Job not found")
    return row_out(r, full=True)


def api_add_job(body):
    title = (body.get("title") or "").strip()
    if not title:
        raise ValueError("A job title is required.")
    url = safe_url(body.get("url"))
    if body.get("url") and not url:
        raise ValueError("The link must start with http:// or https://")
    status = body.get("status", "saved")
    if status not in STATUSES:
        raise ValueError("Invalid status")
    job = dict(title=title, company=(body.get("company") or "").strip(),
               location=(body.get("location") or "").strip(),
               description=(body.get("description") or "").strip())
    stamp = now()
    with conn() as c:
        s, m = score_job(job, get_profile(c))
        cur = c.execute(
            "INSERT INTO jobs(source, ext_id, title, company, location, url, description, posted,"
            " score, matched, status, applied_on, created_on, updated_on)"
            " VALUES('Manual', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("manual-" + stamp + "-" + str(id(body)), job["title"], job["company"], job["location"], url,
             job["description"], date.today().isoformat(), s, json.dumps(m), status,
             date.today().isoformat() if status == "applied" else None, stamp, stamp))
        new_id = cur.lastrowid
    return api_get_job(new_id)


def api_update_job(job_id, body):
    sets, vals = [], []
    if "status" in body:
        if body["status"] not in STATUSES:
            raise ValueError("Invalid status")
        sets.append("status=?")
        vals.append(body["status"])
        if body["status"] in ("applied", "interview", "offer"):
            sets.append("applied_on=COALESCE(applied_on, ?)")
            vals.append(date.today().isoformat())
    if "notes" in body:
        sets.append("notes=?")
        vals.append(str(body["notes"])[:5000])
    for f in ("title", "company", "location"):
        if f in body:
            sets.append(f + "=?")
            vals.append(str(body[f]).strip()[:300])
    if not sets:
        raise ValueError("Nothing to update")
    sets.append("updated_on=?")
    vals.append(now())
    with conn() as c:
        cur = c.execute("UPDATE jobs SET " + ", ".join(sets) + " WHERE id=?", vals + [job_id])
        if cur.rowcount == 0:
            raise LookupError("Job not found")
    return api_get_job(job_id)


def api_delete_job(job_id):
    with conn() as c:
        c.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    return {"ok": True}


def api_save_profile(body):
    p = dict(DEFAULT_PROFILE)
    for k, default in DEFAULT_PROFILE.items():
        if k in body:
            p[k] = bool(body[k]) if isinstance(default, bool) else str(body[k])[:20000]
    if p["level"] not in LEVELS:
        p["level"] = "any"
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('profile', ?)", (json.dumps(p),))
        rescore_all(c, p)
    return p


def api_letter(job_id):
    job = api_get_job(job_id)
    p = get_profile()
    skills = job["matched"][:5] or split_terms(p["skills"])[:4]
    skill_txt = ", ".join(skills[:-1]) + (" and " if len(skills) > 1 else "") + skills[-1] if skills else "[your key skills]"
    major = p["major"].strip() or "[your major]"
    company = job["company"] or "your"
    text = (
        f"Dear {job['company'] or 'Hiring'} Hiring Team,\n\n"
        f"I am excited to apply for the {job['title']} role. I am studying {major}, and my coursework "
        f"and projects have given me hands-on experience with {skill_txt}.\n\n"
        f"[Add 2-3 sentences about one specific project or experience that relates to this role. "
        f"Say what you built, what you used, and what the result was.]\n\n"
        f"I am particularly interested in {company} because [add one genuine reason, such as a product, "
        f"mission, or team that stands out to you]. I would welcome the chance to discuss how I can contribute.\n\n"
        f"Thank you for your time and consideration.\n\n"
        f"Sincerely,\n{p['name'] or '[Your name]'}\n{p['email']}"
    ).strip()
    return {"text": text}


def api_csv():
    with conn() as c:
        rows = c.execute(
            "SELECT title, company, location, status, score, url, source, posted, applied_on, notes "
            "FROM jobs WHERE status NOT IN ('new','hidden') ORDER BY updated_on DESC").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Title", "Company", "Location", "Status", "Match score", "Link", "Source",
                "Posted", "Applied on", "Notes"])
    for r in rows:
        w.writerow([("'" + v if isinstance(v, str) and v and v[0] in "=+-@" else v) for v in tuple(r)])
    return buf.getvalue()


def handle_api(method, path, body):
    if path == "/profile":
        if method == "GET":
            return get_profile()
        if method == "POST":
            return api_save_profile(body)
    elif path == "/jobs":
        if method == "GET":
            return api_list_jobs()
        if method == "POST":
            return api_add_job(body)
    elif path == "/search" and method == "POST":
        return run_search(get_profile())
    else:
        m = re.fullmatch(r"/jobs/(\d+)", path)
        if m:
            jid = int(m.group(1))
            if method == "GET":
                return api_get_job(jid)
            if method == "PATCH":
                return api_update_job(jid, body)
            if method == "DELETE":
                return api_delete_job(jid)
        m = re.fullmatch(r"/jobs/(\d+)/letter", path)
        if m and method == "POST":
            return api_letter(int(m.group(1)))
    raise LookupError("Unknown endpoint")


# ------------------------------------------------------------------ server


class Handler(BaseHTTPRequestHandler):
    server_version = "JobHunter"

    def log_message(self, *args):  # keep the terminal quiet
        pass

    def _send(self, code, payload, ctype="application/json", headers=None):
        data = payload if isinstance(payload, bytes) else (
            payload.encode() if isinstance(payload, str) else json.dumps(payload).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            data = json.loads(self.rfile.read(min(n, 2_000_000)))
        except ValueError:
            raise ValueError("Invalid JSON")
        return data if isinstance(data, dict) else {}

    def _route(self, method):
        # Only answer requests addressed to localhost (blocks DNS-rebinding tricks), and require a
        # custom header on writes (blocks other websites from POSTing to this local server).
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in ("localhost", "127.0.0.1", "::1"):
            return self._send(403, {"error": "Forbidden"})
        path = urllib.parse.urlparse(self.path).path
        try:
            if method == "GET" and path == "/":
                return self._send(200, INDEX.read_bytes(), "text/html")
            if not path.startswith("/api/"):
                return self._send(404, {"error": "Not found"})
            if method != "GET" and self.headers.get("X-Requested-With") != "jobhunter":
                return self._send(403, {"error": "Forbidden"})
            api_path = path[4:]
            if method == "GET" and api_path == "/export.csv":
                return self._send(200, api_csv(), "text/csv", {
                    "Content-Disposition": 'attachment; filename="applications.csv"'})
            return self._send(200, handle_api(method, api_path, self._body() if method != "GET" else {}))
        except LookupError as e:
            self._send(404, {"error": str(e)})
        except ValueError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": "Server error: " + str(e)})

    def do_GET(self): self._route("GET")
    def do_POST(self): self._route("POST")
    def do_PATCH(self): self._route("PATCH")
    def do_DELETE(self): self._route("DELETE")


def make_server(port):
    for p in range(port, port + 11):
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), Handler), p
        except OSError:
            continue
    raise SystemExit(f"Ports {port}-{port + 10} are all busy. Try --port 9000.")


def main():
    ap = argparse.ArgumentParser(description="Job Hunter: local job search and application tracker")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    init_db()
    server, port = make_server(args.port)
    url = f"http://localhost:{port}"
    print(f"Job Hunter is running at {url}  (press Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
