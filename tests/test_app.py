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
