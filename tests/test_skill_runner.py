"""Agent CLI (skill_runner.py / main.py --render-only), the application bundle, and edge-case clean-up.

No Claude calls. The PDF test runs only when a headless browser is available; everything else runs with --no-pdf
or with the PDF step made to fail on purpose. Run: python -m unittest discover -s tests
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ats  # noqa: E402
import evidence  # noqa: E402
import guard  # noqa: E402
import main  # noqa: E402
import render  # noqa: E402
import review  # noqa: E402
import skill_runner  # noqa: E402

PROFILE = ROOT / "master_resume.json"
JOB = ROOT / "examples" / "sample_job.txt"
BUNDLE = ROOT / "examples" / "sample_bundle.json"


def run_cli(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = skill_runner.main(list(args))
    return code, out.getvalue(), err.getvalue()


class RunnerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.out = self.dir / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name: str, data) -> str:
        path = self.dir / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)

    def bundle(self, **changes) -> dict:
        data = json.loads(BUNDLE.read_text(encoding="utf-8"))
        data.update(changes)
        return data

    def run_bundle(self, *extra: str, bundle: dict | None = None, profile: str = str(PROFILE)) -> tuple[int, dict]:
        path = self.write("bundle.json", bundle or self.bundle())
        code, out, err = run_cli("--profile", profile, "--resume-json", path, "--job", str(JOB),
                                 "--out-dir", str(self.out), "--no-pdf", "--json", *extra)
        self.assertEqual(err, "", err)
        return code, json.loads(out)


class TestBundle(RunnerCase):
    def test_complete_bundle_without_a_browser(self):
        code, s = self.run_bundle()
        self.assertEqual(code, 0)
        names = set(s["files"].values())
        for suffix in (".docx", ".md", ".json", "-Cover-Letter.docx", "-Cover-Letter.txt", "-Outreach.txt",
                       "-Scorecard.json", "-Scorecard.md"):
            self.assertIn(f"Jane-Doe-Data-Engineer{suffix}", names)
            self.assertTrue((self.out / f"Jane-Doe-Data-Engineer{suffix}").is_file(), suffix)
        self.assertNotIn("resume_pdf", s["files"])
        self.assertFalse(s["pdf"]["created"])
        self.assertIn("--no-pdf", s["pdf"]["hint"])
        self.assertEqual(s["ats"]["source"], "plain-text layout (no PDF printed)")
        self.assertGreater(s["ats"]["score"], 50)
        self.assertGreater(s["job_match"]["score"], 60)
        self.assertEqual(s["job_match"]["counts_by_category"]["essential"], [7, 7])

    def test_fabricated_claims_are_stripped_and_true_ones_kept(self):
        _, s = self.run_bundle()
        resume = json.loads((self.out / "Jane-Doe-Data-Engineer.json").read_text(encoding="utf-8"))
        bullets = " ".join(b for j in resume["experience"] for b in j["bullets"])
        self.assertNotIn("Snowflake", bullets)                       # not in the profile: removed
        self.assertNotIn("Snowflake", " ".join(resume["skills"]))
        self.assertIn("ETL pipelines", bullets)                      # "data pipelines" in the profile proves ETL
        self.assertIn("CI/CD in GitHub Actions", bullets)            # GitHub Actions proves CI/CD
        self.assertTrue(any("Snowflake" in c["removed"] for c in s["verification"]["stripped_claims"]))
        self.assertIn("linkedin.com/in/jane-doe-example", resume["contact"])  # profile link, no JSON residue

        letter = (self.out / "Jane-Doe-Data-Engineer-Cover-Letter.txt").read_text(encoding="utf-8")
        self.assertNotIn("5 years of Snowflake", letter)
        self.assertIn("40,000 shipments", letter)                    # the company's own figure, from the job ad
        self.assertIn("2M+ daily records", letter)                   # the candidate's real figure
        self.assertEqual([c["text"][:30] for c in s["cover_letter"]["stripped_sentences"]],
                         ["I have 5 years of Snowflake ex"])
        self.assertEqual(s["outreach"]["stripped_sentences"], [])
        self.assertLessEqual(s["outreach"]["characters"], skill_runner.OUTREACH_SOFT_LIMIT)

    def test_gaps_come_with_advice_most_important_first(self):
        _, s = self.run_bundle()
        gaps = [g["skill"] for g in s["skill_gaps"]]
        self.assertEqual(gaps[0], "Snowflake")                       # preferred, weight 2 before additional
        self.assertEqual(set(gaps), {"Snowflake", "Airflow", "dbt"})
        self.assertTrue(all(g["advice"] for g in s["skill_gaps"]))
        md = (self.out / "Jane-Doe-Data-Engineer-Scorecard.md").read_text(encoding="utf-8")
        for heading in ("# Application Scorecard", "## Skill gaps", "## Claims removed", "## Files"):
            self.assertIn(heading, md)

    def test_keep_flagged_reports_instead_of_removing(self):
        code, s = self.run_bundle("--keep-flagged", "--strict-exit")
        self.assertEqual(code, skill_runner.EXIT_REVIEW)
        self.assertEqual(s["status"], "needs_review")
        self.assertEqual(s["verification"]["stripped_claims"], [])
        self.assertTrue(any("Snowflake" in i["message"] for i in s["verification"]["needs_review"]))

    def test_clean_bundle_is_ready(self):
        data = self.bundle()
        data["resume"]["experience"][0]["bullets"] = data["resume"]["experience"][0]["bullets"][:3]
        data["resume"]["skills"] = ["Languages: Python, SQL", "Backend & Cloud: Django, REST APIs, Docker, AWS"]
        data["cover_letter"]["paragraphs"] = data["cover_letter"]["paragraphs"][:2]
        code, s = self.run_bundle("--strict-exit", bundle=data)
        self.assertEqual(code, 0, s["verification"]["needs_review"])
        self.assertEqual(s["status"], "ready")
        self.assertEqual(s["verification"]["stripped_claims"], [])
        self.assertEqual(s["cover_letter"]["stripped_sentences"], [])

    def test_bare_resume_and_separate_files(self):
        data = self.bundle()
        resume = self.write("resume.json", data["resume"])
        analysis = self.write("analysis.json", data["analysis"])
        letter = self.write("letter.txt", "Dear team,\n\nI build Python pipelines in PostgreSQL.\n\nKind regards,")
        note = self.write("note.txt", "Hi, I build Python pipelines at Acme Analytics. Open to a chat?")
        code, out, _ = run_cli("--profile", str(PROFILE), "--resume-json", resume, "--job", str(JOB),
                               "--analysis", analysis, "--cover-letter", letter, "--outreach", note,
                               "--job-type", "remote", "--timezone", "UTC-5", "--template", "compact",
                               "--page", "US Letter", "--out-dir", str(self.out), "--no-pdf", "--json")
        self.assertEqual(code, 0)
        s = json.loads(out)
        self.assertTrue(s["cover_letter"]["included"] and s["outreach"]["included"])
        resume_out = json.loads((self.out / s["files"]["resume_json"]).read_text(encoding="utf-8"))
        self.assertEqual(resume_out["availability"], "Open to remote work (UTC-5)")

    def test_text_profile_and_keywords_only(self):
        """A Markdown profile and a bundle with job_keywords but no analysis."""
        profile = self.write("profile.md", main.profile_text(PROFILE.read_text(encoding="utf-8")))
        data = self.bundle()
        data.pop("analysis")
        data.pop("cover_letter")
        data.pop("outreach_note")
        code, s = self.run_bundle(bundle=data, profile=profile)
        self.assertEqual(code, 0)
        self.assertFalse(s["cover_letter"]["included"])
        self.assertNotIn("cover_letter_docx", s["files"])
        self.assertEqual(set(s["job_match"]["coverage_by_category"]), {"essential"})

    def test_pdf_failure_falls_back_cleanly(self):
        path = self.write("bundle.json", self.bundle())
        with mock.patch.object(render, "build_pdf", side_effect=render.RenderError("no browser")):
            code, out, _ = run_cli("--profile", str(PROFILE), "--resume-json", path, "--job", str(JOB),
                                   "--out-dir", str(self.out), "--json")
        s = json.loads(out)
        self.assertEqual(code, 0)
        self.assertFalse(s["pdf"]["created"])
        self.assertIn("python -m playwright install chromium", s["pdf"]["hint"])
        self.assertTrue((self.out / s["files"]["resume_docx"]).is_file())

    def test_main_render_only_delegates(self):
        path = self.write("bundle.json", self.bundle())
        argv = ["main.py", "--render-only", "--profile", str(PROFILE), "--resume-json", path, "--job", str(JOB),
                "--out-dir", str(self.out), "--no-pdf"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as ctx:
            main.main()
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("Jane-Doe-Data-Engineer.docx", out.getvalue())

    def test_schema_and_rules(self):
        code, out, _ = run_cli("--schema", "bundle")
        self.assertEqual(code, 0)
        shape = json.loads(out)
        self.assertEqual(set(shape) >= {"resume", "analysis", "cover_letter", "outreach_note"}, True)
        for name in ("analysis", "tailor", "cover_letter", "outreach", "recruiter"):
            code, out, _ = run_cli("--rules", name)
            self.assertEqual(code, 0)
            self.assertGreater(len(out), 200, name)

    def test_no_api_client_or_web_ui_needed(self):
        code = ("import sys\nfor m in ('anthropic', 'streamlit', 'engines'): sys.modules[m] = None\n"
                "import skill_runner\n")
        proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestInputValidation(RunnerCase):
    def expect_error(self, *args: str, contains: str) -> None:
        code, _, err = run_cli(*args, "--out-dir", str(self.out), "--no-pdf")
        self.assertEqual(code, skill_runner.EXIT_INPUT, err)
        self.assertIn(contains, err)

    def test_bad_inputs_exit_with_code_2(self):
        good = self.write("bundle.json", self.bundle())
        self.expect_error("--resume-json", good, "--job", str(JOB), contains="--profile is required")
        self.expect_error("--profile", "nope.json", "--resume-json", good, "--job", str(JOB), contains="not found")
        exe = self.write("profile.exe", "x")
        self.expect_error("--profile", exe, "--resume-json", good, "--job", str(JOB), contains="must be one of")
        broken = self.write("broken.json", "{\"resume\": [1, 2")
        self.expect_error("--profile", str(PROFILE), "--resume-json", broken, "--job", str(JOB),
                          contains="not valid JSON")
        nameless = self.write("nameless.json", {"resume": {"experience": [{"title": "X"}]}})
        self.expect_error("--profile", str(PROFILE), "--resume-json", nameless, "--job", str(JOB), contains="no \"name\"")
        empty_job = self.write("job.txt", "   ")
        self.expect_error("--profile", str(PROFILE), "--resume-json", good, "--job", empty_job, contains="--job is empty")
        self.expect_error("--profile", str(PROFILE), "--resume-json", good, "--job", str(JOB), "--job-type", "Moon",
                          contains="--job-type")
        bad_level = self.write("bad_level.json", self.bundle(confirmations={"Snowflake": "Expert"}))
        self.expect_error("--profile", str(PROFILE), "--resume-json", bad_level, "--job", str(JOB),
                          contains="must be one of Strong")
        big = self.dir / "big.txt"
        big.write_bytes(b"a " * (skill_runner.MAX_TEXT_BYTES // 2 + 1))
        self.expect_error("--profile", str(PROFILE), "--resume-json", good, "--job", str(big), contains="larger than")

    def test_out_dir_that_is_a_file(self):
        good = self.write("bundle.json", self.bundle())
        blocker = self.write("out", "a file")
        code, _, err = run_cli("--profile", str(PROFILE), "--resume-json", good, "--job", str(JOB),
                               "--out-dir", blocker, "--no-pdf")
        self.assertEqual(code, skill_runner.EXIT_INPUT)
        self.assertIn("is a file", err)


class TestPdf(RunnerCase):
    @classmethod
    def setUpClass(cls):
        try:
            render.build_pdf(main.normalize({"name": "Test"}, main.RESUME_SCHEMA))
        except Exception as e:  # no browser on this machine
            raise unittest.SkipTest(f"No headless browser: {e}")

    def test_pdf_bundle_scored_from_the_text_layer(self):
        path = self.write("bundle.json", self.bundle())
        code, out, _ = run_cli("--profile", str(PROFILE), "--resume-json", path, "--job", str(JOB),
                               "--out-dir", str(self.out), "--template", "modern", "--json")
        s = json.loads(out)
        self.assertEqual(code, 0)
        self.assertTrue(s["pdf"]["created"])
        self.assertEqual(s["pdf"]["pages"], 1)
        self.assertEqual(s["ats"]["source"], "PDF text layer")
        self.assertTrue((self.out / s["files"]["resume_pdf"]).read_bytes().startswith(b"%PDF"))
        self.assertTrue((self.out / s["files"]["cover_letter_pdf"]).is_file())


class TestEdgeCases(unittest.TestCase):
    def resume(self, **fields) -> dict:
        base = {"name": "Zoë Ångström", "contact": ["zoe@example.com"], "experience": [
            {"title": "Analyst", "company": "Müller GmbH", "dates": "2020-01 – 2022-12", "bullets": ["Built reports."]}]}
        return main.normalize({**base, **fields}, main.RESUME_SCHEMA)

    def test_sanitize_control_characters_bullet_glyphs_and_empties(self):
        r = self.resume(summary="Analyst\x0cwith\x0b SQL​ skills and more.", experience=[
            {"title": "Analyst\x00", "company": "Acme", "dates": "2020 – 2021",
             "bullets": ["• Built dashboards.", "- Wrote SQL.", "1. Ran audits.", "   ", "", "–Cut costs."]},
            {"title": "", "company": "", "dates": "", "bullets": []}])
        clean = render.sanitize(r)
        self.assertEqual(clean["summary"], "Analyst with SQL skills and more.")
        self.assertEqual(clean["experience"][0]["title"], "Analyst")
        self.assertEqual(clean["experience"][0]["bullets"],
                         ["Built dashboards.", "Wrote SQL.", "Ran audits.", "Cut costs."])
        self.assertEqual(len(clean["experience"]), 1)   # the empty entry is dropped
        buf = io.BytesIO()
        render.build_docx(r, buf)                       # python-docx rejects \x0c / \x0b / \x00 unless cleaned
        self.assertGreater(len(buf.getvalue()), 1000)
        self.assertNotIn("\x0c", render.build_html(r))

    def test_markdown_and_text_outputs(self):
        r = self.resume(headline="Data Analyst | SQL", skills=["Tools: C++, C#, *nix"],
                        summary="Uses [brackets] and <tags>.")
        md = render.build_markdown(r)
        self.assertIn("# Zoë Ångström", md)
        self.assertIn("**Data Analyst | SQL**", md)
        self.assertIn(r"\*nix", md)
        self.assertIn(r"\[brackets\] and \<tags\>", md)
        text = render.build_text(r)
        self.assertIn("EXPERIENCE", text)
        self.assertIn("• Built reports.", text)
        report = ats.check_text(r, text, ["SQL"], "Data Analyst")
        self.assertTrue(next(c for c in report.checks if c.name == "Experience section").ok)

    def test_cover_letter_text_and_docx(self):
        r = self.resume()
        letter = {"greeting": "Dear team,", "paragraphs": ["First.\x0c", "", "Second."], "closing": ""}
        text = render.build_cover_text(r, letter)
        self.assertIn("First.\n\nSecond.", text)
        self.assertTrue(text.rstrip().endswith("Kind regards,\nZoë Ångström"))
        render.build_cover_docx(r, letter, io.BytesIO(), "classic", "#1F2937")

    def test_phone_is_not_a_date_range(self):
        self.assertFalse(ats.has_phone("Experience 2019 - 2021"))
        self.assertFalse(ats.has_phone("2020-01 – 2022-12"))
        for phone in ("+1 555 010 0199", "(555) 010-0199", "+44 7700 900123", "+49 30 2020 1234"):
            self.assertTrue(ats.has_phone(phone), phone)

    def test_date_formats(self):
        self.assertEqual(review._point("2023-04", end=False), (2023, 4))
        self.assertEqual(review._point("Sept. 2023", end=False), (2023, 9))
        self.assertEqual(review._point("13/2023", end=True), (2023, 12))   # impossible month: year only
        self.assertEqual(review._point("04/2023", end=False), (2023, 4))
        self.assertEqual(review.experience_years([{"dates": "2020-01 – 2022-12"}]), 3)

    def test_unicode_names_files_and_matching(self):
        self.assertEqual(main.output_stem({"name": "José Müller"}, "Data Engineer"), "Jose-Muller-Data-Engineer")
        self.assertTrue(evidence.mentions("Worked in Zürich", "Zürich"))
        self.assertFalse(ats.has_keyword("café menu", "caf"))
        self.assertIn("müller", evidence.tokens("Müller GmbH"))
        self.assertTrue({"c++", "c#"} <= evidence.tokens("C++ and C# services"))

    def test_links_from_json_profiles(self):
        master = '{"contact":["linkedin.com/in/jane-doe-example","https://jane.dev/work"]}'
        self.assertEqual(guard.master_links(master), ["linkedin.com/in/jane-doe-example", "https://jane.dev/work"])

    def test_implied_evidence_is_one_way(self):
        self.assertEqual(evidence.status("CI/CD", "Set up tests in GitHub Actions.", {}), "verified")
        self.assertEqual(evidence.status("Jenkins", "Built CI/CD pipelines.", {}), "needs confirmation")

    def test_check_prose(self):
        master = "Accountant at Baker & Co. Prepared month-end close for 3 entities in Xero."
        parts = ["I prepared month-end close for 3 entities in Xero.",
                 "I cut close time by 50%. I know SAP well.",
                 "Your move to SAP and your 200-person finance team excite me."]
        kept, removed = guard.check_prose(parts, master, [], {}, ["Xero", "SAP"], "We have a 200-person team on SAP.")
        self.assertEqual(kept, [parts[0], parts[2]])
        self.assertEqual([r["text"] for r in removed], ["I cut close time by 50%.", "I know SAP well."])
        kept, removed = guard.check_prose(["I know SAP well."], master, [], {"sap": {"skill": "SAP", "level": "Strong"}},
                                          ["SAP"])
        self.assertEqual(removed, [])

    def test_profile_text_from_json(self):
        text = main.profile_text(PROFILE.read_text(encoding="utf-8"))
        self.assertIn("\nEXPERIENCE\n", text)
        self.assertIn("Core Skills: Python, SQL", text)
        self.assertIn(("Core Skills", "Docker"), guard.master_skills(text))
        self.assertEqual(main.profile_text("plain text profile"), "plain text profile")


if __name__ == "__main__":
    unittest.main()
