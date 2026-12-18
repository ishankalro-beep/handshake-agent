"""
score.py: decide which fetched jobs are worth your time.

TWO STAGES
1. ELIGIBILITY RULES (plain Python, free, instant)
   Reads the "What they're looking for" text that fetch.py saved, e.g.
       "Graduates by May 2028 / Junior / Senior"
   If a job lists class years and yours isn't one, or needs you to graduate before 2030,
   it's skipped with the reason. No AI used, so none of your Pro usage is spent on these.

2. AI FIT SCORING (Claude, through your Pro subscription via `claude -p`)
   Eligible jobs go to Claude in batches (~10 per call) with your profile + resume.
   Claude returns, per job: score 0-100, track (finance/tech/other), reasons, concerns.
   Keeping usage low:
     --system-prompt-file replaces Claude Code's large built-in coding instructions with a short one
     --tools ""       no tools: Claude can only read and answer (can't run commands or touch files)
     --json-schema    forces the exact answer format, so the code can rely on it

   Score ≥ queue_min_score → status 'scored' (goes to your approval list)
   Score <  queue_min_score → status 'skipped' (still viewable, with Claude's reasons)

Run:  .venv\\Scripts\\python.exe -m agent.score
"""
import json
import re
import shutil
import subprocess
import sys

from pypdf import PdfReader

from agent import db
from agent.browse import load_profile
from agent.login import ROOT

CLASS_YEARS = ["Freshman", "Sophomore", "Junior", "Senior"]
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"


# ---------------------------------------------------------------- stage 1: rules
STANDING = {"first-year": "Freshman", "freshman": "Freshman", "second-year": "Sophomore",
            "sophomore": "Sophomore", "third-year": "Junior", "junior": "Junior",
            "fourth-year": "Senior", "senior": "Senior"}


def my_class_year(prof: dict) -> str:
    """Handshake's word for your class year, from profile.yaml class_standing."""
    return STANDING.get(str(prof.get("class_standing", "")).strip().lower(), "Freshman")


def rule_locations(prof: dict) -> list[str]:
    """Cities a job may be in (lowercase), from profile.yaml rule_locations."""
    return [str(x).lower() for x in prof.get("rule_locations") or []]


def eligibility_problem(requirements: str, grad_year: int, class_year: str = "Freshman") -> str | None:
    """Return a reason string if the job clearly excludes you, else None."""
    req = requirements or ""
    lines = {l.strip() for l in req.splitlines()}

    # Class standing: if the job lists any class years, yours must be among them.
    listed = [y for y in CLASS_YEARS if y in lines]
    if listed and class_year not in listed:
        return "requires " + "/".join(listed)

    # "Graduates by May 2028" → you (2030) graduate too late.
    m = re.search(rf"Graduates by (?:{MONTHS})? ?(\d{{4}})", req)
    if m and int(m.group(1)) < grad_year:
        return f"must graduate by {m.group(1)}"

    # "Graduates between May 2026 and May 2027"
    m = re.search(rf"Graduates between (?:{MONTHS})? ?(\d{{4}}) and (?:{MONTHS})? ?(\d{{4}})", req)
    if m and not (int(m.group(1)) <= grad_year <= int(m.group(2))):
        return f"must graduate between {m.group(1)} and {m.group(2)}"

    # Graduate-degree-only roles.
    degrees = {"Bachelors", "Masters", "Doctorate", "MBA"} & lines
    if degrees and "Bachelors" not in degrees:
        return "requires " + "/".join(sorted(degrees))
    return None


TRAINING_TITLE = re.compile(
    r"\b(academy|boot ?camp|training program|course|certificate|certification program|workshop|"
    r"insight (?:program|day|week|series)|discovery (?:day|program)|spring week|externship|"
    r"info(?:rmation)? session|case competition|competition|challenge|hackathon|webinar|masterclass|"
    r"fellowship|fellows? program|scholarship|summit|conference|mentorship program|leadership program|"
    r"pre-?college|volunteer|career fair|networking event|open house)\b", re.I)
TRAINING_TEXT = re.compile(r"\b(tuition|program fee|enrollment fee|registration fee|cost to attend)\b", re.I)


def training_program(job) -> str | None:
    """Return a reason if this posting is a training program / event rather than an actual job."""
    m = TRAINING_TITLE.search(job["title"] or "")
    if m:
        return f"title says '{m.group(1)}'"
    m = TRAINING_TEXT.search(job["description"] or "")
    if m:
        return f"description mentions '{m.group(1)}'"
    return None


JOB_TYPES = {"internship", "job", "on campus"}            # Handshake's employment types that are real jobs
NOT_JOB_TYPES = {"fellowship", "experiential", "volunteer", "cooperative education", "graduate school"}


def glance_lines(job) -> list[str]:
    return [l.strip() for l in (job["glance"] or "").splitlines() if l.strip()]


def job_type_problem(job) -> str | None:
    """Handshake labels every posting Internship / Job / On campus / Fellowship / Experiential / ..."""
    lines = [l.lower() for l in glance_lines(job)]
    bad = [l for l in lines if l in NOT_JOB_TYPES]
    if bad:
        return f"Handshake type '{bad[0]}'"
    # Full-time "Job" (not internship, not on campus) = a post-graduation career job.
    if "job" in lines and "internship" not in lines and "on campus" not in lines \
            and any(l.startswith("full-time") for l in lines):
        return "full-time job (for graduates), not an internship"
    return None


def location_problem(job, allowed: list[str]) -> str | None:
    """OK if remote, or onsite/hybrid in one of your cities; else the job's place."""
    places = [l for l in glance_lines(job) if re.match(r"(onsite|hybrid|remote)", l, re.I)]
    if not places or any(l.lower().startswith("remote") for l in places):
        return None
    text = " ".join(places).lower()
    if any(a.lower() in text for a in allowed):
        return None
    return "location: " + places[0].replace("∙", " ")


def rules_problem(job, prof: dict) -> str | None:
    """All the plain (no-AI) checks in one place. None = an actual job you can apply to on Handshake."""
    if job["source"] == "manual":
        return None
    if (job["title"] or "").strip().lower() in ("", "jobs") or (job["company"] or "").lower() == "skip to content":
        return "page didn't load properly (no real job title)"
    if job["apply_type"] == "external":
        return "external application (company site)"
    reason = training_program(job)
    if reason:
        return f"not a job (training program): {reason}"
    reason = job_type_problem(job)
    if reason:
        return f"not a job: {reason}"
    reason = eligibility_problem(job["requirements"], prof["grad_year"], my_class_year(prof))
    if reason:
        return f"not eligible: {reason}"
    return location_problem(job, rule_locations(prof))


def main_rules_only(prof: dict) -> None:
    """approval.use_ai_scoring: false → no fit scores. Every job that passes the rules is approved
    straight away (user_decision 'rules'); everything else is skipped with the reason."""
    conn = db.connect()
    todo = db.jobs_with_status(conn, "fetched")
    print(f"{len(todo)} fetched job(s) to check (rules only, no AI scoring)\n")
    ok = 0
    for job in todo:
        reason = rules_problem(job, prof)
        if reason:
            db.set_status(conn, job["id"], "skipped", reason)
            print(f"  skip  {job['company'][:28]:28} | {job['title'][:40]:40} | {reason}")
        else:
            conn.execute("UPDATE jobs SET status='approved', user_decision='rules', decided_at=datetime('now'), "
                         "status_note='approved: passed the rules (actual Handshake job you can apply to)' WHERE id=?",
                         (job["id"],))
            conn.commit()
            ok += 1
            print(f"  APPLY {job['company'][:28]:28} | {job['title'][:40]}")
    if todo:
        db.log_run(conn, "score", "ok", f"Rules only: {ok} approved to apply, {len(todo) - ok} skipped")
    print(f"\nDone. {ok} approved. Totals: {db.status_counts(conn)}")


# ---------------------------------------------------------------- stage 2: Claude
# The scoring instructions live in an editable file. It's passed with --system-prompt-file because
# on Windows `claude` is a .CMD script, and .CMD scripts cut off arguments that contain line breaks.
PROMPT_FILE = ROOT / "config" / "score_prompt.md"

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "track": {"type": "string", "enum": ["finance", "tech", "other"]},
                    "reasons": {"type": "array", "items": {"type": "string"}},
                    "concerns": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "score", "track", "reasons", "concerns"],
            },
        }
    },
    "required": ["results"],
}


def student_summary(prof: dict) -> str:
    avail = prof["availability"]
    return (
        f"{prof['name']}, {prof['class_standing']} at {prof['school']} ({prof['college']}), "
        f"{prof['degree']}, graduating {prof['grad_year']}, GPA {prof['gpa']}. "
        f"Planned major: {prof['planned_major']}. Work authorization: {prof['work_authorization']}.\n"
        f"Goals: finance roles (banking, PE/VC, corporate finance, FP&A, consulting) and tech roles "
        f"(software, data, ML, quant).\n"
        f"Summer: full-time, in {', '.join(avail['summer']['locations'])}.\n"
        f"During semester: part-time up to {avail['during_semester']['max_hours_per_week']} hrs/week, "
        f"only {', '.join(avail['during_semester']['locations'])}."
    )


def resume_text(prof: dict) -> str:
    pdf = ROOT / prof["master_resume"]
    return "\n".join(p.extract_text() for p in PdfReader(pdf).pages)


def job_block(job) -> str:
    return (
        f"<job id=\"{job['id']}\">\n{job['title']} at {job['company']} ({job['industry'] or ''})\n"
        f"Deadline: {job['deadline']}\nAt a glance: {job['glance']}\n"
        f"Requirements: {job['requirements']}\n"
        f"Description: {(job['description'] or '')[:2500]}\n</job>"
    )


def ask_claude(prof: dict, resume: str, jobs: list) -> tuple[list[dict], float]:
    """One `claude -p` call for a batch of jobs. Returns (results, usage-equivalent in USD)."""
    prompt = (
        f"STUDENT:\n{student_summary(prof)}\n\nRESUME:\n{resume}\n\n"
        f"Score each of these {len(jobs)} jobs. Return one result per job id.\n\n"
        + "\n\n".join(job_block(j) for j in jobs)
    )
    cmd = [shutil.which("claude"), "-p", "--tools", "", "--model", prof["llm"]["model"],
           "--system-prompt-file", str(PROMPT_FILE), "--output-format", "json",
           "--json-schema", json.dumps(RESULT_SCHEMA)]
    # The prompt goes in via stdin (it's long; command lines have length limits on Windows).
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"claude exited {r.returncode}: {(r.stderr or r.stdout)[:300]}")
    out = json.loads(r.stdout)
    if out.get("is_error") or not out.get("structured_output"):
        raise RuntimeError(f"claude returned no structured result: {str(out.get('result'))[:300]}")
    return out["structured_output"]["results"], float(out.get("total_cost_usd") or 0)


# ---------------------------------------------------------------- main
def main() -> None:
    prof = load_profile()
    if not prof["approval"].get("use_ai_scoring", True):
        return main_rules_only(prof)
    min_score = prof["approval"]["queue_min_score"]
    per_call = prof["llm"]["jobs_per_call"]
    max_calls = prof["llm"]["max_calls_per_run"]

    conn = db.connect()
    todo = db.jobs_with_status(conn, "fetched")
    print(f"{len(todo)} fetched job(s) to score\n")

    # Stage 1: eligibility rules.
    eligible = []
    for job in todo:
        not_job = training_program(job)
        if not_job and job["source"] != "manual":
            db.set_status(conn, job["id"], "skipped", f"not a job (training program): {not_job}")
            print(f"  skip  {job['company'][:28]:28} | {job['title'][:40]:40} | training program: {not_job}")
            continue
        problem = eligibility_problem(job["requirements"], prof["grad_year"], my_class_year(prof))
        if problem and job["source"] != "manual":
            db.set_status(conn, job["id"], "skipped", f"not eligible: {problem}")
            print(f"  skip  {job['company'][:28]:28} | {job['title'][:40]:40} | {problem}")
        else:
            eligible.append(job)
    print(f"\n{len(eligible)} eligible job(s) → Claude\n")

    # Stage 2: Claude, in batches.
    resume = resume_text(prof) if eligible else ""
    by_id = {j["id"]: j for j in eligible}
    usage = 0.0
    queued = low = call_errors = 0
    for i in range(0, len(eligible), per_call):
        if i // per_call >= max_calls:
            print(f"Reached max_calls_per_run ({max_calls}); the rest wait for the next run.")
            break
        batch = eligible[i:i + per_call]
        try:
            results, cost = ask_claude(prof, resume, batch)
        except Exception as e:
            print(f"  Claude call failed, batch left for next run: {e}")
            call_errors += 1
            continue
        usage += cost
        for res in results:
            job = by_id.get(res["id"])
            if not job:
                continue
            manual = job["source"] == "manual"
            status = "scored" if res["score"] >= min_score or manual else "skipped"
            conn.execute("UPDATE jobs SET score=?, track=?, reasons=? WHERE id=?",
                         (res["score"], res["track"], json.dumps(res), job["id"]))
            conn.commit()
            db.set_status(conn, job["id"], status,
                          None if status == "scored" else "low fit: " + "; ".join(res["concerns"][:2]))
            queued += status == "scored"
            low += status == "skipped"
            mark = "QUEUE" if status == "scored" else "skip "
            print(f"  {mark} {res['score']:3} {res['track']:7} | {job['company'][:26]:26} | {job['title'][:38]}")
            print(f"        + {'; '.join(res['reasons'])}")
            if res["concerns"]:
                print(f"        - {'; '.join(res['concerns'])}")

    summary = (f"{len(todo) - len(eligible)} filtered by rules (eligibility / training programs), "
               f"{queued} added to your queue, {low} low fit"
               + (f", {call_errors} Claude call(s) failed" if call_errors else ""))
    if todo:
        db.log_run(conn, "score", "error" if call_errors and not (queued or low) else "ok", summary)
    print(f"\nDone. Pro usage this run ≈ ${usage:.2f} API-equivalent (not billed on Pro).")
    print(f"Totals: {db.status_counts(conn)}")


if __name__ == "__main__":
    sys.exit(main())
