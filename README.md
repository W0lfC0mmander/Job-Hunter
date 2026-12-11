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

1. **Profile tab:** open your resume PDF, copy all the text, paste it into the box, and press
   **Fill the form from my resume**. It fills in your name, email, degrees, skills, target roles, and
   whether you want internships or entry-level jobs. Review it, then Save. (It runs locally with plain
   text rules, no AI, and flags any `[bracketed]` placeholders left in your resume.) You can also fill
   the form in by hand. Cover letters quote the most relevant project or job from your resume.
2. **Discover tab:** press **Find new jobs**. Results are ranked by match score (0-100) and show which of your skills each job mentions. Use **Details**, **Save**, **Cover letter**, or **I applied**.
3. **My Applications tab:** board (Saved, Applied, Interview, Offer, Rejected). Add notes, move jobs with the dropdown, and watch for the "Follow up" flag after 7 days. **Export** gives you a CSV.

## Where jobs come from

Free public APIs that need no keys: Remotive, Arbeitnow, and The Muse. If a source is down,
the app tells you and keeps going.

**Optional: USAJOBS (US federal jobs).** Request a free API key at https://developer.usajobs.gov/apirequest/
(they email it to you), then paste your email and key into the **Federal jobs** card at the bottom of
the Profile tab. The app then also searches USAJOBS, limited to the student and recent-graduate
(Pathways) hiring paths that match your "Looking for" setting. The key is stored only in the local
database (`data/`, ignored by git) and is never sent back to the browser. Without a key, USAJOBS is skipped. Many big boards (LinkedIn, Indeed) forbid scraping, so use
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
