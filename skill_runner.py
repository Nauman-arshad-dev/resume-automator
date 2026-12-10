r"""
Agent entry point: verify and render a resume an AI agent wrote. No LLM call, no API key, no network.

The host agent (Claude Code, Cursor, Codex CLI, Gemini CLI...) reads the job and the candidate's
profile and writes the tailored resume JSON, cover letter and outreach note with its own reasoning
(see SKILL.md). This runner then applies the same deterministic safety nets as the web app:

    review.fix_resume   mechanical clean-up (hedges, inflated years, duplicate skills, dates)
    guard.enforce       source guard: location line, job-ad text, profile links, saved answers, numbers
    guard.checks        checks 1-7; serious, fixable claims are stripped (or only reported: --keep-flagged)
    quality.gate        dates, contact details, duplicates, tense, buzzwords, keyword stuffing
    guard.check_prose   every sentence of the cover letter and outreach note checked against the profile
    ats.check           the ATS score of the PDF text layer (or of the plain text when no PDF can be printed)
    match.job_match     weighted job-match coverage and the skill gaps, each with advice

and writes the application bundle to --out-dir:

    Firstname-Lastname-Role.pdf / .docx / .md / .json     the verified resume
    ...-Cover-Letter.docx / .txt (/ .pdf)                  the verified cover letter, if one was given
    ...-Outreach.txt                                       the verified recruiter note, if one was given
    ...-Scorecard.json / .md                               ATS score, job match, gaps, stripped claims

Usage:
    python skill_runner.py --profile master_resume.json --resume-json tailored.json --job job.txt
    python skill_runner.py --profile cv.pdf --resume-json bundle.json --job job.txt --template modern \
        --job-type Remote --timezone UTC+1 --out-dir output --json
    python skill_runner.py --schema bundle        # the JSON shape the agent must write
    python skill_runner.py --rules tailor         # the full truthfulness and writing rules

Exit codes: 0 bundle written; 2 invalid input; 3 bundle written but items need review (--strict-exit only).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import ats
import guard
import main as core
import match
import prompts
import quality
import render
import review

VERSION = "1.0.0"
MAX_TEXT_BYTES = 1024 * 1024          # job ads, JSON and notes: 1 MB is far more than any real one
OUTREACH_SOFT_LIMIT = 300             # LinkedIn connection-request notes are capped at 300 characters
EXIT_OK, EXIT_INPUT, EXIT_REVIEW = 0, 2, 3
JOB_TYPE_ALIASES = {"remote": "Remote", "relocation": "Relocation", "relocate": "Relocation",
                    "local": "Local / Onsite", "onsite": "Local / Onsite", "on-site": "Local / Onsite",
                    "local / onsite": "Local / Onsite", "hybrid": "Local / Onsite"}

OUTREACH_RULES = """RECRUITER OUTREACH NOTE (outreach_note: one plain-text string)
- 2-4 sentences, at most 300 characters when it is a LinkedIn connection note (600 for an email or InMail).
- Name the exact role and company; give ONE concrete, verified achievement from the profile that matches the
  job's top requirement (a real number only if the profile has it); end with a low-pressure ask
  ("Would you be open to a short chat?").
- Same evidence rules as the resume: no skill, number, employer or claim the profile, answers or Strong
  confirmations don't show. No flattery, no "I am the perfect fit", no emojis, no placeholder brackets."""


class InputError(Exception):
    """A missing, unreadable or invalid input file or option."""


# --------------------------------------------------------------------------- #
# Reading and validating inputs
# --------------------------------------------------------------------------- #

def _file(path: str | None, what: str, suffixes: tuple[str, ...], limit: int = MAX_TEXT_BYTES) -> Path:
    if not path:
        raise InputError(f"{what} is required.")
    p = Path(path)
    if not p.is_file():
        raise InputError(f"{what} not found: {p}")
    if p.suffix.lower() not in suffixes:
        raise InputError(f"{what} must be one of: {', '.join(suffixes)} (got {p.name}).")
    if p.stat().st_size > limit:
        raise InputError(f"{what} is larger than {limit // 1024} KB: {p.name}")
    return p


def _text(path: Path, what: str) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise InputError(f"{what} is not UTF-8 text: {path.name}") from None


def _json(path: Path, what: str):
    text = _text(path, what)
    try:
        return core._load_json(text.strip())
    except json.JSONDecodeError as e:
        raise InputError(f"{what} is not valid JSON ({e.msg}, line {e.lineno}): {path.name}") from None


def read_profile(path: str | None) -> str:
    p = _file(path, "--profile", (".json", ".md", ".txt", ".pdf", ".docx"), core.MAX_UPLOAD_BYTES)
    try:
        text = core.read_upload(p.name, p.read_bytes())
    except core.TailorError as e:
        raise InputError(f"--profile: {e}") from None
    if len(text.split()) < 20:
        raise InputError("--profile has almost no text. Give the candidate's full resume or profile.")
    return core.profile_text(text)


def read_bundle(path: str | None) -> dict:
    """The agent's output: a bare resume, or {"resume", "job_keywords", "analysis", "cover_letter", ...}."""
    p = _file(path, "--resume-json", (".json",))
    data = _json(p, "--resume-json")
    if not isinstance(data, dict):
        raise InputError("--resume-json must hold a JSON object.")
    if "resume" not in data:
        data = {"resume": data}
    if not isinstance(data["resume"], dict):
        raise InputError("--resume-json: \"resume\" must be an object (see: python skill_runner.py --schema bundle).")
    resume = core.normalize(data["resume"], prompts.RESUME_SCHEMA)
    if not resume["name"].strip():
        raise InputError("--resume-json: the resume has no \"name\".")
    if not resume["experience"] and not resume["projects"] and not resume["education"]:
        raise InputError("--resume-json: the resume has no experience, projects or education.")
    return {**data, "resume": resume}


def read_letter(value) -> dict | None:
    """A cover letter from {"greeting", "paragraphs", "closing"} or plain text (paragraphs split on blank lines)."""
    if value is None or value == "" or value == {}:
        return None
    if isinstance(value, dict):
        letter = core.normalize(value, prompts.COVER_LETTER_SCHEMA)
    elif isinstance(value, list):
        letter = {"greeting": "", "paragraphs": [str(v) for v in value], "closing": ""}
    else:
        letter = core.parse_cover_letter(str(value))
    letter = render.clean_letter(letter)
    return letter if letter["paragraphs"] else None


def read_confirmations(value) -> dict:
    """{key: {"skill", "level"}} from {"Kubernetes": "Basic"}, the app's own shape, or a list of {skill, level}."""
    if not value:
        return {}
    pairs = []
    if isinstance(value, dict):
        for skill, level in value.items():
            if isinstance(level, dict):
                pairs.append((level.get("skill") or skill, level.get("level")))
            else:
                pairs.append((skill, level))
    elif isinstance(value, list):
        pairs = [(c.get("skill"), c.get("level")) for c in value if isinstance(c, dict)]
    else:
        raise InputError("Skill confirmations must be a JSON object or a list of {skill, level}.")
    out = {}
    for skill, level in pairs:
        level = str(level or "").strip().capitalize()
        if not str(skill or "").strip():
            continue
        if level not in core.CONFIRM_LEVELS:
            raise InputError(f"Confirmation for \"{skill}\" must be one of {', '.join(core.CONFIRM_LEVELS)}.")
        out[str(skill).strip().lower()] = {"skill": str(skill).strip(), "level": level}
    return out


def read_answers(value) -> list[dict]:
    if not value:
        return []
    if not isinstance(value, list):
        raise InputError("Saved answers must be a JSON list of {question, answer}.")
    return [{"question": str(a.get("question") or ""), "answer": str(a.get("answer") or "")}
            for a in value if isinstance(a, dict) and str(a.get("answer") or "").strip()]


def job_type(value: str) -> str:
    jt = JOB_TYPE_ALIASES.get((value or "").strip().lower())
    if not jt:
        raise InputError(f"--job-type must be Remote, Relocation or Local (got \"{value}\").")
    return jt


def make_analysis(analysis, keywords: list[str], title: str) -> dict:
    """The job analysis the agent wrote, or a minimal one from the job keywords (every keyword essential)."""
    if isinstance(analysis, dict) and analysis:
        data = core.normalize(analysis, prompts.ANALYSIS_SCHEMA)
    else:
        data = core.normalize({"job_title": title, "skills": [
            {"skill": k, "category": "essential", "importance": "required", "weight": 3} for k in keywords]},
            prompts.ANALYSIS_SCHEMA)
    for s in data["skills"]:
        s["weight"] = max(1, min(5, s["weight"] or 3))
    return guard.split_requirements(data)


# --------------------------------------------------------------------------- #
# Advice for each gap
# --------------------------------------------------------------------------- #

def gap_advice(req: match.Requirement) -> str:
    skill = req.skill
    if req.status in ("verified", "reworded"):
        return (f"Your profile shows {skill}, but this resume doesn't: name it in the bullet where you used it "
                "and in Skills.")
    if req.status == "confirmed":
        return f"You confirmed {skill}: list it in Skills and, if you used it at work, in that role's bullet."
    if req.status == "excluded":
        return f"You said you don't have {skill}: leave it out and lead with your closest real strength instead."
    if req.status == "unsupported":
        return (f"You're learning {skill}: keep it off the resume; mention it in the cover letter with what "
                "you're doing to learn it (a course, a small project).")
    weight = "a core requirement" if req.category == "essential" else "a nice-to-have"
    return (f"{skill} is {weight} that your profile doesn't show. If you have real experience, add a line to "
            "your profile (where, what you did, the result) and rerun; otherwise don't claim it — address it "
            "in the cover letter or close it with a short course or project.")


# --------------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------------- #

def _strip_flagged(resume: dict, items: list[guard.Item]) -> tuple[dict, list[dict]]:
    """Remove each serious, fixable claim (a skill, a bullet, a number); never a role's last bullet."""
    stripped = []
    for item in items:
        if item.severity != guard.SERIOUS or not item.fix:
            continue
        if item.fix == "bullet":
            holder = next((bl for _, bl in guard._sections(resume) if item.value in bl), None)
            if holder is None or len(holder) <= 1:
                continue
        resume = guard.apply_fix(resume, item)
        stripped.append({"check": item.check, "check_name": guard.CHECK_NAMES.get(item.check, ""),
                         "where": item.where, "removed": item.value, "reason": item.message})
    return resume, stripped


def _review_items(resume: dict, master: str, answers, confirmations, settings, analysis, job_skills,
                  pages: int | None, page_limit: int) -> list[dict]:
    """Checks 1-7 plus the other quality checks, as dicts, serious first (the web app's own merge)."""
    items = guard.checks(resume, master, answers, confirmations, settings, analysis, job_skills)
    out = [{"severity": i.severity, "check": i.check, "check_name": guard.CHECK_NAMES.get(i.check, ""),
            "where": i.where, "message": i.message, "text": i.text} for i in items]
    for i in quality.gate(resume, master, confirmations, analysis, settings, job_skills, pages, page_limit):
        if i.area == "Evidence" or i.message.startswith("Numbers not found") or "location line" in i.message:
            continue  # the guard's checks 1, 2, 5 and 6 already cover these
        out.append({"severity": guard.SERIOUS if i.severity == quality.SERIOUS else guard.WARNING, "check": 0,
                    "check_name": i.area, "where": "", "message": i.message, "text": ""})
    return sorted(out, key=lambda d: (d["severity"] != guard.SERIOUS, d["check"]))


def _try_pdf(resume: dict, template: str, page: str, size: str) -> tuple[bytes | None, str]:
    try:
        return render.build_pdf(resume, template, page=page, size=size), ""
    except ImportError:
        return None, render.PDF_HINT
    except render.RenderError:
        return None, render.PDF_HINT
    except Exception as e:  # Playwright raises its own error types (browser crashed, sandbox refused...)
        return None, f"{render.PDF_HINT} (browser error: {str(e).splitlines()[0][:160]})"


def _page_count(pdf: bytes) -> int | None:
    try:
        return render.pdf_page_count(pdf)
    except Exception:  # pypdfium2 missing or the PDF unreadable: just don't report pages
        return None


def run(args: argparse.Namespace) -> dict:
    """Verify, render and score; returns the scorecard (also written to the out dir)."""
    master = read_profile(args.profile)
    bundle = read_bundle(args.resume_json)
    job_text = _text(_file(args.job, "--job", (".txt", ".md")), "--job").strip()
    if len(job_text.split()) < 5:
        raise InputError("--job is empty. Save the full job description in it.")

    raw_analysis = _json(_file(args.analysis, "--analysis", (".json",)), "--analysis") if args.analysis \
        else bundle.get("analysis")
    answers = read_answers(_json(_file(args.answers, "--answers", (".json",)), "--answers") if args.answers
                           else bundle.get("answers"))
    confirmations = read_confirmations(
        _json(_file(args.confirmations, "--confirmations", (".json",)), "--confirmations") if args.confirmations
        else bundle.get("confirmations"))
    letter_src = bundle.get("cover_letter")
    if args.cover_letter:
        p = _file(args.cover_letter, "--cover-letter", (".json", ".txt", ".md"))
        letter_src = _json(p, "--cover-letter") if p.suffix.lower() == ".json" else _text(p, "--cover-letter")
    try:
        letter = read_letter(letter_src)
    except core.TailorError:
        letter = None
    outreach = bundle.get("outreach_note") or bundle.get("outreach") or ""
    if args.outreach:
        outreach = _text(_file(args.outreach, "--outreach", (".txt", ".md")), "--outreach")
    outreach = render.clean_text(outreach if isinstance(outreach, str) else "", multiline=True)

    keywords = [str(k).strip() for k in bundle.get("job_keywords") or [] if str(k).strip()]
    analysis_title = raw_analysis.get("job_title", "") if isinstance(raw_analysis, dict) else ""
    title = core.clean_title(str(args.title or analysis_title or ""))
    analysis = make_analysis(raw_analysis, keywords, title)
    title = title or core.clean_title(analysis.get("job_title", ""))
    keywords = list(dict.fromkeys(keywords + [s["skill"] for s in analysis["skills"]]))
    job_skills = [k for k in keywords if guard.is_skill(k) and k.lower() != title.lower()]

    level = analysis.get("seniority_level", "")
    page_limit = args.pages or (1 if level in ("Entry-level", "Junior") else 2)
    settings = {"job_type": job_type(args.job_type), "timezone": args.timezone, "location": args.relocate_to,
                "visa": args.visa, "content_mode": "Strict", "page_limit": page_limit}

    # 1. Deterministic clean-up and source guard (the web app's polish())
    resume, fixes = review.fix_resume(bundle["resume"], job_skills, confirmations, master, "Strict", title)
    resume, guarded = guard.enforce(resume, master, answers, confirmations, settings, analysis, job_text)
    fixes += guarded
    resume, cut = ats.trim_to_length(resume, job_skills, ats.words_for_pages(page_limit)[1] - 40)

    # 2. Claims the sources don't back: stripped (default) or only reported
    stripped: list[dict] = []
    if not args.keep_flagged:
        for _ in range(3):  # removing one claim can change the others (e.g. a skills line)
            items = guard.checks(resume, master, answers, confirmations, settings, analysis, job_skills)
            resume, more = _strip_flagged(resume, items)
            stripped += more
            if not more:
                break

    # 3. Render: PDF when a browser is available, trimmed to the page limit
    pdf, pdf_hint = (None, "PDF skipped (--no-pdf).") if args.no_pdf else _try_pdf(resume, args.template,
                                                                                    args.page, args.size)
    pages = _page_count(pdf) if pdf else None
    for _ in range(4):
        if not pdf or not pages or pages <= page_limit:
            break
        resume, more = ats.trim_to_length(resume, job_skills, ats.count_words(ats.resume_text(resume)) - 50)
        if not more:
            break
        cut += more
        pdf, pdf_hint = _try_pdf(resume, args.template, args.page, args.size)
        pages = _page_count(pdf) if pdf else None
    if cut:
        fixes.append(f"Length: removed {cut} of the least relevant bullet{'s' if cut != 1 else ''} to stay within "
                     f"{page_limit} page{'s' if page_limit != 1 else ''}.")
    resume = render.sanitize(resume)

    # 4. Scores
    one_column = render.TEMPLATES[args.template]["ats"]
    if pdf:
        report = ats.check(resume, pdf, job_skills, title, job_text, one_column, page_limit)
        ats_source = "PDF text layer"
    else:
        report = ats.check_text(resume, render.build_text(resume), job_skills, title, job_text, one_column,
                                page_limit)
        ats_source = "plain-text layout (no PDF printed)"
    jm = match.job_match(resume, analysis, title, [], master, confirmations)
    review_items = _review_items(resume, master, answers, confirmations, settings, analysis, job_skills, pages,
                                 page_limit)

    # 5. Cover letter and outreach note: every sentence checked against the sources
    span = review.experience_years(resume["experience"])
    letter_removed: list[dict] = []
    if letter:
        paragraphs, letter_removed = guard.check_prose(letter["paragraphs"], master, answers, confirmations,
                                                       job_skills, job_text, span)
        letter = {**letter, "paragraphs": paragraphs} if paragraphs else None
    outreach_removed: list[dict] = []
    if outreach:
        kept, outreach_removed = guard.check_prose([outreach], master, answers, confirmations, job_skills,
                                                   job_text, span)
        outreach = " ".join(kept)

    # 6. Write the bundle
    out_dir = Path(args.out_dir)
    if out_dir.exists() and not out_dir.is_dir():
        raise InputError(f"--out-dir is a file, not a folder: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = core.output_stem(resume, args.label or title)
    files: dict[str, str] = {}

    def write(key: str, name: str, data) -> None:
        path = out_dir / name
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")
        files[key] = name

    if pdf:
        write("resume_pdf", f"{stem}.pdf", pdf)
    render.build_docx(resume, out_dir / f"{stem}.docx", args.template, page=args.page, size=args.size)
    files["resume_docx"] = f"{stem}.docx"
    write("resume_md", f"{stem}.md", render.build_markdown(resume))
    write("resume_json", f"{stem}.json", json.dumps(resume, indent=2, ensure_ascii=False))
    accent = render.TEMPLATES[args.template]["accent"]
    if letter:
        render.build_cover_docx(resume, letter, out_dir / f"{stem}-Cover-Letter.docx", args.template, accent,
                                page=args.page, size=args.size)
        files["cover_letter_docx"] = f"{stem}-Cover-Letter.docx"
        write("cover_letter_txt", f"{stem}-Cover-Letter.txt", render.build_cover_text(resume, letter))
        if pdf:
            try:
                write("cover_letter_pdf", f"{stem}-Cover-Letter.pdf",
                      render.build_cover_pdf(resume, letter, accent, page=args.page, size=args.size))
            except Exception:  # the resume PDF worked, so this is very unlikely; the .docx/.txt are there
                pass
    if outreach:
        write("outreach_txt", f"{stem}-Outreach.txt", outreach + "\n")

    serious = [i for i in review_items if i["severity"] == guard.SERIOUS]
    outreach_notes = []
    if outreach and len(outreach) > OUTREACH_SOFT_LIMIT:
        outreach_notes.append(f"{len(outreach)} characters: too long for a LinkedIn connection note "
                              f"({OUTREACH_SOFT_LIMIT}); fine for an email or InMail.")
    scorecard = {
        "tool": "resume-automator", "version": VERSION,
        "status": "needs_review" if serious else "ready",
        "candidate": resume["name"], "job_title": title, "company": analysis.get("company", ""),
        "template": args.template, "page_limit": page_limit,
        "files": files,
        "ats": {"score": report.score, "source": ats_source, "words": report.words,
                "failed_checks": [{"name": c.name, "detail": c.detail, "fix": c.fix} for c in report.failed],
                "keywords_matched": report.matched, "keywords_missing": report.missing},
        "job_match": {"score": jm.overall, "title_match": jm.title_match, "coverage_by_category": jm.coverage,
                      "counts_by_category": {k: list(v) for k, v in jm.counts.items()},
                      "exact_wording_pct": jm.exact_pct, "any_wording_pct": jm.synonym_pct},
        "skill_gaps": [{"skill": r.skill, "category": r.category, "weight": r.weight, "status": r.status or "unknown",
                        "advice": gap_advice(r)}
                       for r in sorted(jm.missing, key=lambda r: (-match.CATEGORY_FACTOR[r.category] * r.weight,
                                                                  r.skill.lower()))],
        "verification": {"auto_fixes": fixes, "stripped_claims": stripped,
                         "needs_review": serious,
                         "warnings": [i for i in review_items if i["severity"] != guard.SERIOUS]},
        "cover_letter": {"included": bool(letter), "stripped_sentences": letter_removed},
        "outreach": {"included": bool(outreach), "characters": len(outreach), "stripped_sentences": outreach_removed,
                     "notes": outreach_notes},
        "pdf": {"created": bool(pdf), "pages": pages, "hint": "" if pdf else pdf_hint},
        "disclaimer": match.DISCLAIMER,
    }
    write("scorecard_json", f"{stem}-Scorecard.json", json.dumps(scorecard, indent=2, ensure_ascii=False))
    write("scorecard_md", f"{stem}-Scorecard.md", scorecard_markdown(scorecard))
    scorecard["out_dir"] = str(out_dir.resolve())
    return scorecard


def scorecard_markdown(s: dict) -> str:
    """The scorecard as a short Markdown report for the candidate."""
    esc = lambda t: str(t).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    status = "✅ Ready to send" if s["status"] == "ready" else "⚠️ Needs your review before sending"
    lines = [f"# Application Scorecard — {esc(s['candidate'])}",
             f"**Role:** {esc(s['job_title'] or '(not given)')}" + (f" at {esc(s['company'])}" if s["company"] else ""),
             f"**Status:** {status}", "",
             "| Measure | Score |", "|---|---|",
             f"| ATS check ({esc(s['ats']['source'])}) | **{s['ats']['score']}/100** ({s['ats']['words']} words) |",
             f"| Weighted job match | **{s['job_match']['score']}/100** |",
             f"| Requirements in the job's exact wording | {s['job_match']['exact_wording_pct']}% |",
             f"| Requirements under any name (synonyms) | {s['job_match']['any_wording_pct']}% |"]
    for cat, pct in s["job_match"]["coverage_by_category"].items():
        found, total = s["job_match"]["counts_by_category"][cat]
        lines.append(f"| {match.CATEGORY_LABEL[cat]} requirements | {found}/{total} ({pct}% by weight) |")
    lines.append("")
    if s["skill_gaps"]:
        lines += ["## Skill gaps", ""]
        lines += [f"- **{esc(g['skill'])}** ({g['category']}, weight {g['weight']}): {esc(g['advice'])}"
                  for g in s["skill_gaps"]]
        lines.append("")
    v = s["verification"]
    if v["stripped_claims"] or s["cover_letter"]["stripped_sentences"] or s["outreach"]["stripped_sentences"]:
        lines += ["## Claims removed (not backed by your profile)", ""]
        lines += [f"- Resume{(' · ' + esc(c['where'])) if c['where'] else ''}: \"{esc(c['removed'])}\" — "
                  f"{esc(c['reason'])}" for c in v["stripped_claims"]]
        lines += [f"- Cover letter: \"{esc(c['text'])}\" — {esc(c['reason'])}"
                  for c in s["cover_letter"]["stripped_sentences"]]
        lines += [f"- Outreach note: \"{esc(c['text'])}\" — {esc(c['reason'])}"
                  for c in s["outreach"]["stripped_sentences"]]
        lines.append("")
    if v["needs_review"]:
        lines += ["## Needs your review", ""]
        lines += [f"- {esc(i['message'])}" + (f" — \"{esc(i['text'][:100])}\"" if i["text"] else "")
                  for i in v["needs_review"]]
        lines.append("")
    if s["ats"]["failed_checks"]:
        lines += ["## ATS fixes", ""]
        lines += [f"- **{esc(c['name'])}**: {esc(c['detail'])} {esc(c['fix'])}" for c in s["ats"]["failed_checks"]]
        lines.append("")
    if v["warnings"]:
        lines += ["## Suggestions", ""] + [f"- {esc(i['message'])}" for i in v["warnings"][:15]] + [""]
    if v["auto_fixes"]:
        lines += ["## Automatic fixes applied", ""] + [f"- {esc(f)}" for f in v["auto_fixes"]] + [""]
    lines += ["## Files", ""] + [f"- `{name}`" for name in s["files"].values()]
    if s["outreach"]["notes"]:
        lines += [""] + [f"> Outreach note: {esc(n)}" for n in s["outreach"]["notes"]]
    if s["pdf"]["hint"]:
        lines += ["", f"> {esc(s['pdf']['hint'])}"]
    lines += ["", f"_{s['disclaimer']}_"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# Schemas and rules for the agent
# --------------------------------------------------------------------------- #

def _skeleton(schema: dict):
    if schema["type"] == "object":
        return {k: _skeleton(v) for k, v in schema["properties"].items()}
    if schema["type"] == "array":
        return [_skeleton(schema["items"])]
    return 3 if schema["type"] == "integer" else ""


def schema_text(name: str) -> str:
    if name == "bundle":
        shape = {"resume": _skeleton(prompts.RESUME_SCHEMA), "job_keywords": [""],
                 "analysis": _skeleton(prompts.ANALYSIS_SCHEMA),
                 "cover_letter": _skeleton(prompts.COVER_LETTER_SCHEMA), "outreach_note": "",
                 "answers": [{"question": "", "answer": ""}], "confirmations": {"<skill>": "Strong|Basic|Learning|No"}}
        return json.dumps(shape, indent=2)
    schema = {"resume": prompts.RESUME_SCHEMA, "analysis": prompts.ANALYSIS_SCHEMA,
              "cover_letter": prompts.COVER_LETTER_SCHEMA}[name]
    return json.dumps(schema, indent=2)


def rules_text(name: str) -> str:
    return {"analysis": prompts.ANALYSIS_PROMPT, "tailor": prompts.tailor_prompt("Strict"),
            "cover_letter": prompts.COVER_LETTER_PROMPT, "recruiter": prompts.RECRUITER_PROMPT,
            "outreach": OUTREACH_RULES}[name]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="skill_runner.py",
        description="Verify and render an agent-written tailored resume, cover letter and outreach note. "
                    "Deterministic: no LLM call, no API key, no network.")
    p.add_argument("--profile", help="The candidate's master resume/profile (.json, .md, .txt, .pdf, .docx)")
    p.add_argument("--resume-json", help="The agent's output: a resume JSON or a bundle (see --schema bundle)")
    p.add_argument("--job", help="The job description (.txt or .md)")
    p.add_argument("--analysis", help="Optional job analysis JSON (else the bundle's \"analysis\" or job_keywords)")
    p.add_argument("--cover-letter", help="Optional cover letter (.json {greeting, paragraphs, closing} or .txt)")
    p.add_argument("--outreach", help="Optional recruiter outreach note (.txt)")
    p.add_argument("--answers", help="Optional saved answers JSON: [{question, answer}]")
    p.add_argument("--confirmations", help="Optional skill confirmations JSON: {skill: Strong|Basic|Learning|No}")
    p.add_argument("--template", default="classic", choices=list(render.TEMPLATES), help="Resume design")
    p.add_argument("--page", default="A4", choices=list(render.PAGE_SIZES), help="Page size")
    p.add_argument("--size", default="Normal", choices=list(render.TEXT_SIZES), help="Text size")
    p.add_argument("--title", default="", help="Exact job title (default: the analysis' job_title)")
    p.add_argument("--label", default="", help="Role for the file names (default: the job title)")
    p.add_argument("--job-type", default="Local", help="Remote, Relocation or Local (sets the location line)")
    p.add_argument("--timezone", default="", help="Remote jobs: the candidate's time zone, e.g. UTC+1")
    p.add_argument("--relocate-to", default="", help="Relocation jobs: city and country")
    p.add_argument("--visa", default="", help="Relocation jobs: visa name (default: that country's usual one)")
    p.add_argument("--pages", type=int, choices=[1, 2], help="Page limit (default: 1 for entry-level/junior, else 2)")
    p.add_argument("--out-dir", default="output", help="Folder for the application bundle (default: output)")
    p.add_argument("--no-pdf", action="store_true", help="Skip the PDF (no browser needed)")
    p.add_argument("--keep-flagged", action="store_true",
                   help="Only report unbacked claims instead of removing them")
    p.add_argument("--strict-exit", action="store_true", help="Exit with code 3 when items need review")
    p.add_argument("--json", action="store_true", help="Print the scorecard JSON to stdout")
    p.add_argument("--schema", choices=["bundle", "resume", "analysis", "cover_letter"],
                   help="Print the JSON shape the agent must write, then exit")
    p.add_argument("--rules", choices=["analysis", "tailor", "cover_letter", "outreach", "recruiter"],
                   help="Print the full writing and evidence rules, then exit")
    p.add_argument("--version", action="version", version=f"resume-automator skill {VERSION}")
    return p


def _print_summary(s: dict) -> None:
    print(f"Application bundle for {s['candidate']} — {s['job_title'] or 'job'}  [{s['status']}]")
    print(f"  ATS check: {s['ats']['score']}/100 ({s['ats']['source']})   "
          f"Job match: {s['job_match']['score']}/100")
    v = s["verification"]
    print(f"  Auto-fixes: {len(v['auto_fixes'])}   Claims removed: {len(v['stripped_claims'])}   "
          f"Needs review: {len(v['needs_review'])}   Gaps: {len(s['skill_gaps'])}")
    if s["pdf"]["hint"]:
        print(f"  {s['pdf']['hint']}")
    print(f"  Folder: {s['out_dir']}")
    for name in s["files"].values():
        print(f"    {name}")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a legacy code page
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args.schema:
        print(schema_text(args.schema))
        return EXIT_OK
    if args.rules:
        print(rules_text(args.rules))
        return EXIT_OK
    try:
        scorecard = run(args)
    except InputError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_INPUT
    if args.json:
        print(json.dumps(scorecard, indent=2, ensure_ascii=False))
    else:
        _print_summary(scorecard)
    return EXIT_REVIEW if args.strict_exit and scorecard["status"] != "ready" else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
