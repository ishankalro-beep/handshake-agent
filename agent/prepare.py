"""
prepare.py: after YOU approve a job, prepare everything for it. Nothing is sent.

For each approved job (status 'approved'):
  1. RESEARCH  find a recruiter / recruiting email (posting first, then web search) with its source link
  2. WRITE     one Claude call → tailored resume plan + full cover letter + short intro email
  3. CHECK     the tailored resume may only use your real bullets (by id), and no new numbers
  4. RENDER    resume + cover letter → PDFs in materials/<job_id>/
  5. DRAFT     a Gmail DRAFT in your personal inbox (resume attached). You read it and press Send.
Then the job moves to status 'ready' and its card on the dashboard shows all of it.

Run:  .venv\\Scripts\\python.exe -m agent.prepare               (all approved jobs, up to the per-run cap)
      .venv\\Scripts\\python.exe -m agent.prepare --job 12345   (one specific job, any status; for testing)
      add --no-draft to skip creating the Gmail draft
"""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright
from pypdf import PdfReader

from agent import db, gmail_api
from agent.browse import cover_filename, load_profile, resume_filename
from agent.claude_cli import ask, ClaudeError
from agent.login import ROOT

CONFIG = ROOT / "config"
MATERIALS = ROOT / "materials"
TEMPLATES = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
SECTIONS = ["experience", "projects", "leadership"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# ------------------------------------------------------------------ answer formats (JSON schemas)
RESEARCH_SCHEMA = {"type": "object", "required": ["email", "contact_name", "contact_title", "confidence", "source_url", "notes"],
    "properties": {"email": {"type": "string"}, "contact_name": {"type": "string"}, "contact_title": {"type": "string"},
                   "confidence": {"type": "string", "enum": ["found_on_posting", "published_recruiter", "company_inbox",
                                                             "inferred_pattern", "none"]},
                   "source_url": {"type": "string"}, "notes": {"type": "string"}}}
_ENTRY = {"type": "object", "required": ["id", "bullets"], "properties": {
    "id": {"type": "string"},
    "bullets": {"type": "array", "items": {"type": "object", "required": ["id", "text"],
                "properties": {"id": {"type": "string"}, "text": {"type": "string"}}}}}}
WRITE_SCHEMA = {"type": "object",
    "required": ["section_order", "experience", "projects", "leadership", "skills", "changes", "cover_letter", "email"],
    "properties": {
        "section_order": {"type": "array", "items": {"type": "string", "enum": SECTIONS}},
        "experience": {"type": "array", "items": _ENTRY}, "projects": {"type": "array", "items": _ENTRY},
        "leadership": {"type": "array", "items": _ENTRY},
        "skills": {"type": "array", "items": {"type": "string"}},
        "changes": {"type": "array", "items": {"type": "string"}},
        "cover_letter": {"type": "object", "required": ["greeting", "paragraphs"], "properties": {
            "greeting": {"type": "string"}, "paragraphs": {"type": "array", "items": {"type": "string"}}}},
        "email": {"type": "object", "required": ["subject", "body"], "properties": {
            "subject": {"type": "string"}, "body": {"type": "string"}}}}}
DRAFT_SCHEMA = {"type": "object", "required": ["draft_id", "view_url"],
                "properties": {"draft_id": {"type": "string"}, "view_url": {"type": "string"}}}


def job_text(job) -> str:
    return (f"{job['title']} at {job['company']} ({job['industry'] or ''})\nAt a glance: {job['glance']}\n"
            f"Requirements: {job['requirements']}\nListed recruiter: {job['recruiter_name'] or 'none'}"
            f"{', ' + job['recruiter_title'] if job['recruiter_title'] else ''}\n"
            f"Description:\n{(job['description'] or '')[:5000]}")


# ------------------------------------------------------------------ 1. research
def research(job) -> tuple[dict, float]:
    # Cheapest first: an address printed in the posting itself (skip obvious no-reply addresses).
    for addr in EMAIL_RE.findall(job["description"] or ""):
        if not re.search(r"no-?reply|donotreply", addr, re.I):
            return {"email": addr, "contact_name": job["recruiter_name"] or "", "contact_title": job["recruiter_title"] or "",
                    "confidence": "found_on_posting", "source_url": job["url"],
                    "notes": "Printed in the Handshake job posting."}, 0.0
    prompt = (f"Company: {job['company']}\nRole: {job['title']}\n"
              f"Recruiter listed on the posting: {job['recruiter_name'] or 'none'}"
              f"{' (' + job['recruiter_title'] + ')' if job['recruiter_title'] else ''}\n"
              f"Job location info: {job['glance']}\n\nFind the best email per your rules.")
    return ask(prompt, RESEARCH_SCHEMA, str(CONFIG / "research_prompt.md"), tools=["WebSearch", "WebFetch"])


# ------------------------------------------------------------------ 2. write
def write(job, resume: dict, prof: dict, contact: dict) -> tuple[dict, float]:
    to_name = contact.get("contact_name") or job["recruiter_name"] or ""
    prompt = (f"STUDENT PROFILE:\n{prof['name']}, {prof['class_standing']} at {prof['school']} ({prof['college']}), "
              f"{prof['degree']}, graduating {prof['grad_year']}, GPA {prof['gpa']}. Planned major: {prof['planned_major']}.\n\n"
              f"MASTER RESUME (YAML, bullet ids are what you must cite):\n{yaml.safe_dump(resume, allow_unicode=True, sort_keys=False)}\n\n"
              f"TODAY: {datetime.now():%B %d, %Y} (use this for any \"X years ago\" timing; check the resume dates).\n"
              f"RECRUITER TO ADDRESS: {to_name or 'unknown'}\n\nJOB:\n{job_text(job)}")
    return ask(prompt, WRITE_SCHEMA, str(CONFIG / "write_prompt.md"))


# ------------------------------------------------------------------ 3. check (honesty guard)
def numbers(s: str) -> set[str]:
    return set(re.findall(r"\d[\d,.]*", s))


def names(s: str) -> set[str]:
    """Proper nouns / named tools: capitalized words that aren't the first word (Excel, Salesforce, London...)."""
    words = re.findall(r"[A-Za-z][\w.&+-]*", s)
    return {w.lower() for w in words[1:] if w[0].isupper()}


def reword_problem(new: str, orig: str) -> str | None:
    """Why a reworded bullet can't be used (None = fine). Same numbers, no new names, about the same length."""
    if not numbers(new) <= numbers(orig):
        return "changed a number"
    extra = names(new) - names(orig)
    if extra:
        return "added " + ", ".join(sorted(extra))
    if len(new) > len(orig) * 1.25 + 5:
        return "made it too long"
    return None


def pick_skills(resume: dict, plan: dict) -> tuple[str, list[str]]:
    """Skills line: only names from skills_pool (case-insensitive). Falls back to the master line."""
    pool = {s.lower(): s for s in resume.get("skills_pool", [])}
    chosen, warnings = [], []
    for sk in plan.get("skills", []):
        real = pool.get(sk.strip().lower())
        if real and real not in chosen:
            chosen.append(real)
        elif not real:
            warnings.append(f"dropped skill not in your skills pool: '{sk}'")
    if len(chosen) < 3:
        return resume["skills"], warnings
    return ", ".join(chosen[:7]), warnings


def build_entries(resume: dict, plan: dict) -> tuple[dict, list[str]]:
    """Turn Claude's plan into resume entries, keeping ONLY real bullets. Returns (entries, warnings)."""
    entries, warnings = {}, []
    for section in SECTIONS:
        src = {e["id"]: e for e in resume[section]}
        out, used = [], set()
        for pe in plan.get(section, []):
            if pe["id"] not in src or pe["id"] in used:
                warnings.append(f"ignored unknown entry '{pe['id']}'")
                continue
            orig = {b["id"]: b["text"] for b in src[pe["id"]]["bullets"]}
            bullets = []
            for pb in pe["bullets"]:
                if pb["id"] not in orig:
                    warnings.append(f"ignored invented bullet '{pb['id']}'")
                    continue
                text = pb["text"].strip()
                why = reword_problem(text, orig[pb["id"]])
                if why:   # e.g. a number or a tool that isn't in your original bullet
                    warnings.append(f"kept original wording for {pb['id']} (reworded version {why})")
                    text = orig[pb["id"]]
                bullets.append(text)
            if not bullets:
                bullets = list(orig.values())
            out.append({**src[pe["id"]], "bullets": bullets})
            used.add(pe["id"])
        # Experience and projects must all appear; add back anything Claude left out.
        if section != "leadership":
            for eid, e in src.items():
                if eid not in used:
                    out.append({**e, "bullets": [b["text"] for b in e["bullets"]]})
        entries[section] = out
    return entries, warnings


# ------------------------------------------------------------------ 4. render PDFs
def html_to_pdf(html: str, path: Path) -> int:
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        page.set_content(html, wait_until="load")
        page.pdf(path=str(path), format="Letter", print_background=True, prefer_css_page_size=True)
        b.close()
    return len(PdfReader(path).pages)


def strip_signoff(paras: list[str], name: str) -> list[str]:
    paras = [x for x in paras if x.strip()]
    full = name.strip().lower()
    first = full.split()[0] if full else ""
    names = {n for n in (full, first) if n}
    who = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) or "(?!)"
    while paras and re.match(rf"^\s*(sincerely|best|regards|best regards|warm regards|thank you|thanks)\s*,?\s*(\n\s*)?({who})?\s*$",
                             paras[-1], re.I) or (paras and paras[-1].strip().lower() in names):
        paras.pop()
    return paras


def render(job, resume, prof, plan, entries, folder: Path) -> tuple[Path, Path]:
    order = plan["section_order"] if sorted(plan["section_order"]) == sorted(SECTIONS) else SECTIONS
    resume_pdf = folder / resume_filename(prof)
    tmpl = TEMPLATES.get_template("resume.html")
    skills, _ = pick_skills(resume, plan)
    r = {**resume, "skills": skills}
    pages = html_to_pdf(tmpl.render(r=r, order=order, entries=entries), resume_pdf)
    while pages > 1 and len(entries["leadership"]) > 2:          # keep it to one page
        entries["leadership"].pop()
        pages = html_to_pdf(tmpl.render(r=r, order=order, entries=entries), resume_pdf)

    letter_pdf = folder / cover_filename(prof)
    # The template adds "Sincerely, <name>"; drop a sign-off the writer included, so it isn't signed twice.
    plan["cover_letter"]["paragraphs"] = strip_signoff(plan["cover_letter"]["paragraphs"], resume["header"]["name"])
    html_to_pdf(TEMPLATES.get_template("cover_letter.html").render(
        name=resume["header"]["name"], contact=resume["header"]["contact"],
        date=datetime.now().strftime("%B %d, %Y").replace(" 0", " "), company=job["company"], title=job["title"],
        greeting=plan["cover_letter"]["greeting"], paragraphs=plan["cover_letter"]["paragraphs"]), letter_pdf)
    (folder / "cover_letter.txt").write_text(
        plan["cover_letter"]["greeting"] + "\n\n" + "\n\n".join(plan["cover_letter"]["paragraphs"]), encoding="utf-8")
    return resume_pdf, letter_pdf


# ------------------------------------------------------------------ 5. Gmail draft
# The Gmail connector can't attach local files when called from background `claude -p` runs
# ("attachment could not be resolved"), so for now drafts are created WITHOUT the resume and the
# dashboard reminds you to attach it. Once Gmail is connected directly (credentials.json), drafts
# will be created by our own code with the PDF attached and this flag goes away.
CONNECTOR_CAN_ATTACH = False


def make_draft(to: str, subject: str, body: str, attachment: Path) -> tuple[dict, float]:
    fields = {"to": [to] if to else [], "subject": subject, "body": body}
    if CONNECTOR_CAN_ATTACH and to:   # file attachments also require a recipient
        sha = hashlib.sha256(attachment.read_bytes()).hexdigest()
        fields["attachments"] = [{"content": f"sha256:{sha}:{attachment.resolve().as_posix()}",
                                  "filename": attachment.name, "mimeType": "application/pdf"}]
    prompt = "Create exactly this Gmail draft (JSON fields for create_draft):\n" + json.dumps(fields, ensure_ascii=False)
    return ask(prompt, DRAFT_SCHEMA, str(CONFIG / "draft_prompt.md"), tools=["mcp__claude_ai_Gmail__create_draft"])


# ------------------------------------------------------------------ main
def prepare_job(conn, job, resume, prof, make_gmail_draft=True) -> str:
    folder = MATERIALS / job["id"]
    folder.mkdir(parents=True, exist_ok=True)
    usage = 0.0

    contact, c = research(job); usage += c
    print(f"  email: {contact['email'] or '(none found)'} [{contact['confidence']}] {contact['source_url']}")

    plan, c = write(job, resume, prof, contact); usage += c
    entries, warnings = build_entries(resume, plan)
    warnings += pick_skills(resume, plan)[1]
    for w in warnings:
        print(f"  honesty check: {w}")
    resume_pdf, _ = render(job, resume, prof, plan, entries, folder)
    (folder / "plan.json").write_text(json.dumps({"plan": plan, "warnings": warnings, "contact": contact}, indent=2), encoding="utf-8")
    print(f"  materials: {folder}")

    draft = {"draft_id": "", "view_url": ""}
    attached = 0
    if make_gmail_draft:
        email = contact["email"] if contact["confidence"] != "none" else ""
        if gmail_api.available():
            # Direct Gmail API: the resume is always attached (with or without a recipient).
            draft = gmail_api.create_draft(email, plan["email"]["subject"], plan["email"]["body"], resume_pdf)
            attached = 1
        else:
            draft, c = make_draft(email, plan["email"]["subject"], plan["email"]["body"], resume_pdf); usage += c
            attached = int(CONNECTOR_CAN_ATTACH and bool(email))
        if not draft["draft_id"] or draft["draft_id"].startswith("NOT_CREATED"):
            raise ClaudeError(f"Gmail draft not created: {draft['draft_id']}")
        print(f"  Gmail draft created{' (resume attached)' if attached else ' (attach resume before sending)'}: {draft['view_url']}")

    conn.execute("""INSERT OR REPLACE INTO outreach (job_id, recruiter_name, recruiter_email, email_source, subject, body,
                    status, contact_title, source_url, confidence, research_notes, draft_id, draft_url, attached)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (job["id"], contact["contact_name"] or job["recruiter_name"], contact["email"], "research",
                  plan["email"]["subject"], plan["email"]["body"], "drafted" if draft["draft_id"] else "not_drafted",
                  contact["contact_title"], contact["source_url"], contact["confidence"], contact["notes"],
                  draft["draft_id"], draft["view_url"], attached))
    conn.execute("UPDATE jobs SET materials_path=?, changes=? WHERE id=?",
                 (str(folder), json.dumps(plan["changes"] + warnings), job["id"]))
    conn.commit()
    return f"{usage:.2f}"


def route_external(conn) -> None:
    """The bot only applies through Handshake. Good-fit jobs whose Apply button says "Apply externally"
    (company site) go to the dashboard's 'Apply yourself' list instead of the queue / auto-approval."""
    # Approved by the rules (no fit score) → you only want Handshake applications: skip, don't list.
    conn.execute("UPDATE jobs SET status='skipped', status_note='external application (company site)' "
                 "WHERE apply_type='external' AND score IS NULL AND status IN ('approved','ready')")
    n = conn.execute(
        "UPDATE jobs SET status='external', status_note='apply on the company site (Handshake says Apply externally)' "
        "WHERE apply_type='external' AND status IN ('scored','approved','ready')").rowcount
    conn.commit()
    if n:
        print(f"Moved {n} external-application job(s) to your 'Apply yourself' list")
        db.log_run(conn, "prepare", "ok", f"{n} external-application job(s) moved to 'Apply yourself'")


def auto_approve(conn, prof: dict) -> None:
    """approval.auto_approve: move queued jobs scoring >= auto_approve_min_score to 'approved'.
    user_decision = 'auto' (not 'approved'), so the dashboard's approval-rate stats only count YOUR clicks."""
    ap = prof.get("approval", {})
    if not ap.get("auto_approve"):
        return
    n = conn.execute(
        "UPDATE jobs SET status='approved', user_decision='auto', decided_at=datetime('now'), "
        "status_note='auto-approved (score >= ' || ? || ')' WHERE status='scored' AND score >= ?",
        (ap["auto_approve_min_score"], ap["auto_approve_min_score"])).rowcount
    conn.commit()
    if n:
        print(f"Auto-approved {n} job(s) scoring {ap['auto_approve_min_score']}+")
        db.log_run(conn, "prepare", "ok", f"Auto-approved {n} job(s) scoring {ap['auto_approve_min_score']}+")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", help="prepare this one job id (any status), for testing")
    ap.add_argument("--no-draft", action="store_true", help="skip creating the Gmail draft")
    args = ap.parse_args()

    prof = load_profile()
    resume = yaml.safe_load((CONFIG / "resume.yaml").read_text(encoding="utf-8"))
    conn = db.connect()
    if not args.job:
        route_external(conn)
        auto_approve(conn, prof)
    if args.job:
        todo = conn.execute("SELECT * FROM jobs WHERE id = ?", (args.job,)).fetchall()
    else:
        todo = db.jobs_by_deadline(conn, "approved")[: prof["llm"].get("max_prepare_per_run", 5)]
    print(f"{len(todo)} job(s) to prepare")

    done = failed = 0
    for job in todo:
        print(f"\n{job['company']} | {job['title']}")
        try:
            usage = prepare_job(conn, job, resume, prof, make_gmail_draft=not args.no_draft)
            if not args.job:
                db.set_status(conn, job["id"], "ready")
            done += 1
            print(f"  done (≈${usage} API-equivalent on Pro)")
        except (ClaudeError, Exception) as e:
            failed += 1
            print(f"  FAILED: {str(e).splitlines()[0][:200]}")
            if not args.job:
                db.set_status(conn, job["id"], "approved", f"prepare failed, will retry: {str(e)[:120]}")
    if todo:
        db.log_run(conn, "prepare", "error" if failed and not done else "ok",
                   f"Prepared {done} application(s)" + (f", {failed} failed (will retry)" if failed else ""))


if __name__ == "__main__":
    sys.exit(main())
