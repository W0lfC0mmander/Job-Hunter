# Job Hunter

A local job search and application tracker with a point-and-click interface.
It finds listings that fit your major and skills, ranks them by how well they match,
helps you draft cover letters, and tracks every application so nothing slips.

- No installs: Python 3.8+ standard library only.
- Private: your data lives in `data/jobs.db` on your computer (ignored by git).
- You stay in control: it never submits applications for you. You apply on the real site.

## Run it

```
python3 app.py
```

Your browser opens at http://localhost:8000. (`--port 9000` and `--no-browser` are available.)

## How to use it

1. **Profile tab:** enter your major, target job titles, and skills. Save.
2. **Discover tab:** press **Find new jobs**. Results are ranked by match score (0-100) and show which of your skills each job mentions. Use **Details**, **Save**, **Cover letter**, or **I applied**.
3. **My Applications tab:** board (Saved, Applied, Interview, Offer, Rejected). Add notes, move jobs with the dropdown, and watch for the "Follow up" flag after 7 days. **Export** gives you a CSV.

## Where jobs come from

Free public APIs that need no keys: Remotive, Arbeitnow, and The Muse. If a source is down,
the app tells you and keeps going. Many big boards (LinkedIn, Indeed) forbid scraping, so use
**+ Add a job** to track postings you find there.

## How scoring works

`app.py` -> `score_job()`: up to 55 points for skills found in the posting, 40 for target-title
similarity, a bonus for internship/entry wording, and a penalty for "senior/lead/manager" titles when
you are looking for internships or entry-level roles. Tweak it freely.

## Tests

```
python3 tests/test_app.py
```

## Ideas to extend it

- Use the Claude API to tailor your resume bullets to each posting (keep your API key in `.env`).
- Add more sources (Adzuna and USAJobs have free API keys).
- Email or desktop reminders for follow-ups.
