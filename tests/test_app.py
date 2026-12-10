import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402

PROFILE = {"major": "Computer Science", "level": "internship", "titles": "software engineer, web developer",
           "skills": "python, javascript, sql, c++", "location": "", "remote_only": False}


class ScoringTests(unittest.TestCase):
    def test_whole_word_matching(self):
        self.assertTrue(app.term_in("java", "we use java daily"))
        self.assertFalse(app.term_in("java", "we use javascript daily"))
        self.assertTrue(app.term_in("c++", "experience with c++ required"))

    def test_good_match_beats_bad_match(self):
        good = {"title": "Software Engineer Intern", "description": "Python, SQL and JavaScript", "location": ""}
        bad = {"title": "Senior Sales Manager", "description": "Negotiation and travel", "location": ""}
        gs, gm = app.score_job(good, PROFILE)
        bs, _ = app.score_job(bad, PROFILE)
        self.assertGreater(gs, 70)
        self.assertEqual(bs, 0)
        self.assertEqual(sorted(gm), ["javascript", "python", "sql"])

    def test_senior_roles_penalized_for_interns(self):
        j = {"title": "Senior Software Engineer", "description": "python sql", "location": ""}
        s, _ = app.score_job(j, PROFILE)
        self.assertLess(s, 60)

    def test_strip_html_and_safe_url(self):
        self.assertEqual(app.strip_html("<p>Hi&nbsp;<b>there</b><script>x()</script></p>"), "Hi there")
        self.assertEqual(app.safe_url("javascript:alert(1)"), "")
        self.assertEqual(app.safe_url("https://a.com/x"), "https://a.com/x")


SAMPLE_RESUME = """Alex Rivera
Austin, TX · 555-010-0000 · alex.rivera@example.com
Summary
Student seeking internship or entry-level roles in software, embedded, or robotics where hardware and software meet.
Education
State University – Austin, TX
B.S. in Computer Engineering (second bachelor's) · Expected [Month Year]
B.S. in Mechanical Engineering · Graduated 2021
Technical Skills
Languages: C++, Python, HTML/CSS
Tools: Git, AI-assisted development (Claude, via CodePath), SolidWorks
Languages (spoken): English, Spanish
Page 1 of 2
Projects
Line Painting Robot – Senior Design · 2021
Designed and built a robot that paints regulation lines on a football field by following a path
script
Integrated mechanical design with control scripting; [add your role]
Web Dashboard – Class Project · Oct 2026
Built a Python dashboard that charts sensor data
Experience
Warehouse Associate, Acme Supply · Oct 2023 – Aug 2024
Operated forklifts to move pallets between trucks and storage
Page 2 of 2
"""


class ResumeImportTests(unittest.TestCase):
    def test_parse_fields(self):
        p = app.parse_resume(SAMPLE_RESUME)["profile"]
        self.assertEqual(p["name"], "Alex Rivera")
        self.assertEqual(p["email"], "alex.rivera@example.com")
        self.assertEqual(p["location"], "Austin, TX")
        self.assertEqual(p["major"], "Computer Engineering, Mechanical Engineering")
        self.assertEqual(p["level"], "both")
        self.assertEqual(p["titles"], "software engineer, embedded software engineer, robotics engineer")

    def test_skills_are_clean(self):
        skills = app.parse_resume(SAMPLE_RESUME)["profile"]["skills"].split(", ")
        for s in ("c++", "python", "html", "css", "git", "solidworks", "ai-assisted development"):
            self.assertIn(s, skills)
        self.assertNotIn("english", skills)       # spoken languages are not skills
        self.assertNotIn("claude", skills)        # parentheses are not split into skills

    def test_placeholders_are_ignored_and_reported(self):
        r = app.parse_resume(SAMPLE_RESUME)
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("2", r["warnings"][0])

    def test_bullets_and_best_match(self):
        items = app.resume_bullets(SAMPLE_RESUME)
        self.assertEqual(items[0][0], "Line Painting Robot – Senior Design")
        self.assertTrue(items[0][1].endswith("path script"))  # wrapped PDF lines are rejoined
        title, bullet = app.best_bullet(SAMPLE_RESUME, {"title": "Python Developer", "description": "dashboard charts"})
        self.assertEqual(title, "Web Dashboard – Class Project")

    def test_location_matches_whole_terms(self):
        p = dict(PROFILE, location="Austin, TX")
        near = {"title": "Software Engineer Intern", "description": "python", "location": "Austin, TX"}
        far = {"title": "Software Engineer Intern", "description": "python", "location": "Flexible / Remote"}
        self.assertGreater(app.score_job(near, p)[0], app.score_job(far, p)[0])


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        app.DB_PATH = Path(self.tmp.name) / "t.db"
        app.init_db()
        app.api_save_profile(PROFILE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_manual_add_update_delete(self):
        j = app.api_add_job({"title": "Web Developer Intern", "company": "Acme",
                             "description": "python and sql", "url": "https://acme.test/1"})
        self.assertGreater(j["score"], 50)
        j = app.api_update_job(j["id"], {"status": "applied"})
        self.assertEqual(j["status"], "applied")
        self.assertTrue(j["applied_on"])
        with self.assertRaises(ValueError):
            app.api_update_job(j["id"], {"status": "bogus"})
        with self.assertRaises(ValueError):
            app.api_add_job({"title": "x", "url": "javascript:alert(1)"})
        app.api_delete_job(j["id"])
        with self.assertRaises(LookupError):
            app.api_get_job(j["id"])

    def test_search_dedupes_and_reports_errors(self):
        fake = [dict(source="Remotive", ext_id="1", title="Software Engineer Intern", company="A",
                     location="Remote", url="https://a.test/1", description="python", posted="2026-01-01")]
        orig = (app.fetch_remotive, app.fetch_arbeitnow, app.fetch_muse)
        app.fetch_remotive = lambda q: fake
        app.fetch_arbeitnow = lambda q=None: (_ for _ in ()).throw(OSError("offline"))
        app.fetch_muse = lambda lvl, p: []
        try:
            r1 = app.run_search(app.get_profile())
            r2 = app.run_search(app.get_profile())
        finally:
            app.fetch_remotive, app.fetch_arbeitnow, app.fetch_muse = orig
        self.assertEqual(r1["added"], 1)
        self.assertEqual(r2["added"], 0)  # same job is not added twice
        self.assertIn("Arbeitnow", r1["errors"])
        self.assertEqual(len(app.api_list_jobs()), 1)

    def test_search_needs_profile(self):
        app.api_save_profile({"titles": "", "major": ""})
        with self.assertRaises(ValueError):
            app.run_search(app.get_profile())

    def test_letter_and_csv(self):
        j = app.api_add_job({"title": "Software Engineer Intern", "company": "Acme",
                             "description": "python", "notes": "x"})
        self.assertIn("Acme", app.api_letter(j["id"])["text"])
        self.assertIn("Software Engineer Intern", app.api_csv())

    def test_csv_blocks_formula_injection(self):
        app.api_add_job({"title": "=HYPERLINK(\"http://evil\")", "company": "X"})
        out = app.api_csv()
        self.assertIn("'=HYPERLINK", out)
        self.assertNotIn(",',", out)  # empty cells stay empty


if __name__ == "__main__":
    unittest.main()
