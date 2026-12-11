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
import os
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
LEVELS = ["both", "internship", "entry", "any"]
DEFAULT_PROFILE = {
    "name": "", "email": "", "major": "", "level": "both",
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
    try:  # the database can hold an API key, so keep it private to your user account
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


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
    level = profile.get("level", "both")
    if level in ("internship", "both") and "intern" in title:
        score += 10
    elif level in ("entry", "both") and ENTRY.search(title):
        score += 10
    if level != "any" and SENIOR.search(title):
        score -= 30
    job_loc = (job.get("location") or "").lower()
    if any(term_in(t, job_loc) for t in split_terms(profile.get("location"))):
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


def get_settings():
    with conn() as c:
        row = c.execute("SELECT v FROM kv WHERE k='settings'").fetchone()
    return json.loads(row["v"]) if row else {}


def rescore_all(c, profile):
    rows = c.execute("SELECT id, title, description, location FROM jobs").fetchall()
    for r in rows:
        s, m = score_job(dict(r), profile)
        c.execute("UPDATE jobs SET score=?, matched=? WHERE id=?", (s, json.dumps(m), r["id"]))


def now():
    return datetime.now().isoformat(timespec="seconds")


# ----------------------------------------------------------------- fetchers
# Free, key-less public job APIs. Each returns a list of normalized job dicts.


def http_json(url, timeout=20, headers=None):
    hdrs = {"User-Agent": "JobHunter/1.0 (personal use)", "Accept": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, headers=hdrs)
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


def usajobs_path_codes(level):
    """Look up USAJOBS hiring-path codes for students / recent graduates (public list, no key needed)."""
    wanted = []
    if level in ("internship", "both"):
        wanted.append(("student",))
    if level in ("entry", "both"):
        wanted.append(("recent grad", "graduate"))
    if not wanted:
        return []
    found = []

    def walk(x):
        if isinstance(x, dict):
            if "Code" in x and "Value" in x and x.get("IsDisabled") != "Yes":
                found.append((x["Code"], str(x["Value"]).lower()))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(http_json("https://data.usajobs.gov/api/codelist/hiringpaths"))
    codes = []
    for needles in wanted:
        for code, value in found:
            if any(n in value for n in needles) and code not in codes:
                codes.append(code)
    return codes


def fetch_usajobs(query, key, email, path_code=None):
    qs = {"Keyword": query, "ResultsPerPage": 50}
    if path_code:
        qs["HiringPath"] = path_code
    d = http_json("https://data.usajobs.gov/api/search?" + urllib.parse.urlencode(qs),
                  headers={"User-Agent": email, "Authorization-Key": key})
    out = []
    for item in (d.get("SearchResult") or {}).get("SearchResultItems") or []:
        o = item.get("MatchedObjectDescriptor") or {}
        details = (o.get("UserArea") or {}).get("Details") or {}
        apply_uris = o.get("ApplyURI") or [""]
        out.append(dict(
            source="USAJOBS", ext_id=str(item.get("MatchedObjectId")), title=o.get("PositionTitle", ""),
            company=o.get("OrganizationName", ""), location=o.get("PositionLocationDisplay", ""),
            url=safe_url(o.get("PositionURI")) or safe_url(apply_uris[0]),
            description=strip_html(" ".join(filter(None, [details.get("JobSummary"), o.get("QualificationSummary")]))),
            posted=(o.get("PublicationStartDate") or "")[:10]))
    return out


def relevant(job, words):
    title = (job["title"] or "").lower()
    return any(term_in(w, title) for w in words)


def run_search(profile, settings=None):
    queries = split_terms(profile.get("titles")) or split_terms(profile.get("major"))
    if not queries:
        raise ValueError("Add at least one target job title (or your major) in the Profile tab first.")
    queries = queries[:4]
    words = sorted({w for q in queries for w in q.split() if len(w) > 2})
    level = profile.get("level", "both")
    muse_levels = {"internship": ["Internship"], "entry": ["Entry Level"],
                   "both": ["Internship", "Entry Level"]}.get(level, [""])

    tasks = [("Remotive", fetch_remotive, (q,), False) for q in queries]
    tasks.append(("Arbeitnow", fetch_arbeitnow, (None,), True))
    tasks += [("The Muse", fetch_muse, (lv, p), True) for lv in muse_levels for p in (1, 2, 3)]

    uj_key = (settings or {}).get("usajobs_key", "")
    uj_email = (settings or {}).get("usajobs_email", "")
    if uj_key and uj_email:  # optional source: only used once you have saved a key
        try:
            codes = usajobs_path_codes(level)
        except Exception:
            codes = []  # lookup failed: search without the student/graduate filter
        for q in queries[:2]:
            for code in codes or [None]:
                tasks.append(("USAJOBS", fetch_usajobs, (q, uj_key, uj_email, code), False))

    found, errors = [], {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = [(name, ex.submit(fn, *args), filt) for name, fn, args, filt in tasks]
        for name, fut, filt in futures:
            try:
                jobs = fut.result()
                found += [j for j in jobs if relevant(j, words)] if filt else jobs
            except Exception as e:  # network down, API changed, etc.
                msg = str(e)[:120]
                errors[name] = msg.replace(uj_key, "***") if uj_key else msg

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


# ------------------------------------------------------------ resume import
# Runs entirely on your computer. Plain-text heuristics, no AI and no network.

SECTION_NAMES = {
    "summary", "objective", "profile", "education", "technical skills", "skills", "projects",
    "experience", "work experience", "professional experience", "activities & certifications",
    "activities", "certifications", "references",
}
SKILL_STOP = {"mills", "lathes", "drills", "and", ""}
KNOWN_SKILLS = [
    "python", "java", "javascript", "typescript", "c++", "c#", "sql", "html", "css", "react",
    "node.js", "git", "linux", "matlab", "solidworks", "autocad", "ansys", "pspice", "simulink",
    "labview", "embedded systems", "microcontroller", "arduino", "raspberry pi", "robotics",
    "cad", "3d printing", "machine learning", "data structures", "algorithms", "operating systems",
    "verilog", "vhdl", "fpga", "pcb", "rtos", "ros", "docker", "aws", "flask", "django",
    "rest api", "mechatronics", "control systems",
]
TITLE_WORDS = {"embedded": "embedded software engineer"}


def strip_placeholders(text):
    return re.sub(r"\[[^\]]*\]", " ", text or "")


def split_sections(text):
    sections, cur = {"header": []}, "header"
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"Page \d+ of \d+", line, re.I):
            continue
        if line.lower().rstrip(":") in SECTION_NAMES:
            cur = line.lower().rstrip(":")
            sections.setdefault(cur, [])
        else:
            sections[cur].append(line)
    return sections


def split_top_level(s):
    """Split on commas that are not inside (parentheses)."""
    parts, depth, cur = [], 0, ""
    for ch in s:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return parts + [cur]


def extract_skills(sections, clean_text):
    lines = sections.get("technical skills") or sections.get("skills") or []
    groups = []
    for line in lines:  # "Label: a, b, c", merging wrapped continuation lines
        if re.match(r"^[A-Za-z &/()-]{2,40}:", line):
            groups.append(line)
        elif groups:
            groups[-1] += " " + line
    skills = []
    for g in groups:
        label, _, rest = g.partition(":")
        if "spoken" in label.lower():
            continue
        for part in split_top_level(rest):
            part = re.sub(r"\(.*?\)", "", part).strip(" .;").lower()
            for s in (part.split("/") if part == "html/css" else [part]):
                s = s.strip()
                if s not in SKILL_STOP and s not in skills:
                    skills.append(s)
    lower = clean_text.lower()
    for k in KNOWN_SKILLS:  # also pick up skills mentioned elsewhere in the resume
        if k not in skills and term_in(k, lower):
            skills.append(k)
    return skills[:30]


def extract_titles(sections, skills):
    summary = " ".join(sections.get("summary", []) + sections.get("objective", []))
    titles = []
    m = re.search(r"\broles?\s+in\s+([^.]+?)(?:\s+where\b|\.|$)", summary, re.I)
    if m:
        for word in re.split(r",|\bor\b|\band\b", m.group(1)):
            word = word.strip().lower()
            if word and len(word.split()) <= 2:
                titles.append(TITLE_WORDS.get(word, word + " engineer"))
    fallback = [  # used only when the summary does not name roles
        ({"embedded systems", "microcontroller", "arduino", "pspice", "fpga"}, "embedded software engineer"),
        ({"robotics", "ros"}, "robotics engineer"),
        ({"solidworks", "autocad", "cad", "ansys"}, "mechanical engineer"),
        ({"python", "javascript", "java", "c++", "html", "react"}, "software engineer"),
    ]
    if not titles:
        titles = [title for keys, title in fallback if keys & set(skills)]
    return titles[:6]


def parse_resume(text):
    text = text or ""
    clean = strip_placeholders(text)
    sections = split_sections(clean)
    head = [ln for ln in sections["header"] if ln]
    out = {}
    if head and len(head[0].split()) <= 6 and "@" not in head[0]:
        out["name"] = head[0]
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", clean)
    if m:
        out["email"] = m.group(0)
    for line in head[1:4]:  # the contact line, e.g. "City, ST · phone · email"
        m = re.search(r"([A-Z][A-Za-z. ]+),\s*([A-Z]{2})\b", line)
        if m:
            out["location"] = f"{m.group(1).strip()}, {m.group(2)}"
            break
    majors = re.findall(
        r"(?:\bB\.?\s?[SA]\.?|Bachelor(?:'s)?(?:\s+of\s+(?:Science|Arts))?)\s+in\s+"
        r"([A-Za-z &]+?)(?=\s*(?:\(|·|,|$))", " \n".join(sections.get("education", [])), re.M)
    majors = list(dict.fromkeys(x.strip() for x in majors if x.strip()))
    if majors:
        out["major"] = ", ".join(majors)
    summary = " ".join(sections.get("summary", []) + sections.get("objective", [])).lower()
    wants_intern, wants_entry = "intern" in summary, bool(re.search(r"entry|new grad|junior", summary))
    out["level"] = "internship" if wants_intern and not wants_entry else \
        "entry" if wants_entry and not wants_intern else "both"
    skills = extract_skills(sections, clean)
    if skills:
        out["skills"] = ", ".join(skills)
    titles = extract_titles(sections, skills)
    if titles:
        out["titles"] = ", ".join(titles)
    placeholders = len(re.findall(r"\[[^\]]*\]", text))
    warnings = [f"Your resume still has {placeholders} [bracketed] placeholder"
                f"{'s' if placeholders != 1 else ''} to fill in."] if placeholders else []
    return {"profile": out, "warnings": warnings}


def resume_bullets(text):
    """Return [(entry title, bullet text)] for the Projects and Experience sections."""
    sections = split_sections(strip_placeholders(text))
    entries = []
    for key in ("projects", "experience", "work experience", "professional experience"):
        cur = None
        for line in sections.get(key, []):
            if re.search(r"·\s*(?:[A-Za-z]{3,9}\.? )?(?:19|20)\d{2}", line):
                cur = {"title": re.split(r"\s+·\s+", line)[0].strip(), "lines": []}
                entries.append(cur)
            elif cur is not None and re.search(r"[A-Za-z]{3}", line):
                cur["lines"].append(line)
    out = []
    for e in entries:
        if not e["lines"]:
            continue
        longest, prev, bullets = max(len(x) for x in e["lines"]), 0, []
        for line in e["lines"]:  # PDF text wraps lines; a short line followed by a capital starts a new bullet
            if bullets and not (line[:1].isupper() and prev < 0.75 * longest):
                bullets[-1] += " " + line
            else:
                bullets.append(line)
            prev = len(line)
        out += [(e["title"], b.strip(" ;,")) for b in bullets]
    return out


def best_bullet(resume_text, job):
    items = resume_bullets(resume_text)
    if not items:
        return None
    words = set(re.findall(r"[a-z][a-z+#]{3,}", ((job.get("title") or "") + " " + (job.get("description") or "")).lower()))
    scored = [(len(words & set(re.findall(r"[a-z][a-z+#]{3,}", b.lower()))), -i, t, b)
              for i, (t, b) in enumerate(items)]
    best = max(scored)
    return best[2], best[3]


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


def api_get_settings():
    s = get_settings()  # the key itself is never sent back to the browser
    return {"usajobs_email": s.get("usajobs_email", ""), "usajobs_key_set": bool(s.get("usajobs_key"))}


def api_save_settings(body):
    s = get_settings()
    if body.get("clear_usajobs"):
        s.pop("usajobs_key", None)
        s.pop("usajobs_email", None)
    else:
        email = str(body.get("usajobs_email") or "").strip()
        key = str(body.get("usajobs_key") or "").strip()
        for v in (email, key):
            if re.search(r"[\x00-\x20\x7f]", v) or len(v) > 200:
                raise ValueError("The email and key can't contain spaces or line breaks.")
        if email:
            if not re.fullmatch(r"[^@]+@[^@]+\.[^@]+", email):
                raise ValueError("Enter the email address you used when you requested the key.")
            s["usajobs_email"] = email
        if key:
            s["usajobs_key"] = key
        if s.get("usajobs_key") and not s.get("usajobs_email"):
            raise ValueError("Enter the email address you used when you requested the key.")
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('settings', ?)", (json.dumps(s),))
    return api_get_settings()


def api_letter(job_id):
    job = api_get_job(job_id)
    p = get_profile()
    skills = job["matched"][:5] or split_terms(p["skills"])[:4]
    skill_txt = ", ".join(skills[:-1]) + (" and " if len(skills) > 1 else "") + skills[-1] if skills else "[your key skills]"
    major = p["major"].strip() or "[your major]"
    company = job["company"] or "your"
    hit = best_bullet(p.get("resume", ""), job)
    if hit:
        story = (f"[From your resume ({hit[0][:70]}): \"{hit[1][:240]}\" Rewrite this in your own words: "
                 f"what you built, what you used, and the result.]")
    else:
        story = ("[Add 2-3 sentences about one specific project or experience that relates to this role. "
                 "Say what you built, what you used, and what the result was.]")
    text = (
        f"Dear {job['company'] or 'Hiring'} Hiring Team,\n\n"
        f"I am excited to apply for the {job['title']} role. I am studying {major}, and my coursework "
        f"and projects have given me hands-on experience with {skill_txt}.\n\n"
        f"{story}\n\n"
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
    elif path == "/profile/import" and method == "POST":
        text = str(body.get("text") or "").strip()
        if len(text) < 40:
            raise ValueError("Paste your resume text into the Resume box first.")
        return parse_resume(text)
    elif path == "/jobs":
        if method == "GET":
            return api_list_jobs()
        if method == "POST":
            return api_add_job(body)
    elif path == "/settings":
        if method == "GET":
            return api_get_settings()
        if method == "POST":
            return api_save_settings(body)
    elif path == "/search" and method == "POST":
        return run_search(get_profile(), get_settings())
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
