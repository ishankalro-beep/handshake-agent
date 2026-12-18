"""
dashboard/app.py: your review queue, served only on your own computer.

HOW IT WORKS
FastAPI is a small web framework: each function below handles one URL.
  GET  /tab/queue            → show a list of jobs (Jinja2 fills an HTML template with database rows)
  POST /job/<id>/approve     → change that job's status in the database, then send you back
The page and the agent never talk directly; they share jobs.db, just like every other script.

Your clicks are recorded in user_decision, so the Stats tab can show how often you agree with
the agent's scores. That's the evidence for turning on auto-apply later.

Run (from the handshake-agent folder):
    .venv\\Scripts\\uvicorn.exe dashboard.app:app --host 127.0.0.1 --port 8000
Then open http://localhost:8000
"""
import json
import re
from urllib.parse import parse_qs, urlencode
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from agent import db
from agent.browse import cover_filename, load_profile, resume_filename
from agent.login import ROOT

app = FastAPI(title="Handshake Agent")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.globals.update(resume_file=resume_filename, cover_file=cover_filename)

# Prepared PDFs (tailored resume, cover letter) are served read-only from materials/<job_id>/.
(ROOT / "materials").mkdir(exist_ok=True)
app.mount("/materials", StaticFiles(directory=ROOT / "materials", check_dir=False), name="materials")

# How confident the recruiter-email research was, in plain words.
CONFIDENCE_LABELS = {
    "found_on_posting": "Printed in the job posting",
    "published_recruiter": "Published by the company/recruiter",
    "company_inbox": "Company recruiting inbox",
    "inferred_pattern": "⚠ Inferred from company email format, verify before sending",
    "none": "Not found",
    "user": "Added by you",
}

# tab name → (label, SQL filter, sort order)
TABS = {
    "queue":    ("To review", "status = 'scored'", "score DESC, deadline"),
    "approved": ("Approved", "status = 'approved'", "decided_at DESC"),
    "ready":    ("Ready to send", "status = 'ready'", "decided_at DESC"),
    "applied":  ("Applied", "status = 'submitted'", "submitted_at DESC"),
    "problems": ("Apply yourself", "status IN ('failed','flagged','external')", "score DESC, deadline"),
    "skipped":  ("Skipped", "status = 'skipped'", "score IS NULL, score DESC"),
}
# Sub-filters for the Skipped tab, based on why it was skipped.
SKIP_KINDS = {
    "eligibility": ("Not eligible", "status_note LIKE 'not eligible%'"),
    "notjob":      ("Not a job", "status_note LIKE 'not a job%'"),
    "lowfit":      ("Low fit", "status_note LIKE 'low fit%'"),
    "you":         ("Skipped by you", "user_decision = 'skipped'"),
    "other":       ("Other", "IFNULL(status_note,'') NOT LIKE 'not eligible%' AND IFNULL(status_note,'') NOT LIKE 'low fit%' "
                             "AND IFNULL(status_note,'') NOT LIKE 'not a job%' AND IFNULL(user_decision,'') != 'skipped'"),
}


def prepare(row, conn=None) -> dict:
    """Turn a database row into something easy for the template to display."""
    job = dict(row)
    # Jobs found but not opened yet only have the search card ("Company\nTitle\nPay · Type..."): use it.
    card = [l.strip() for l in (job.get("card_text") or "").splitlines() if l.strip()]
    if not job.get("company") and card:
        job["company"] = card[0]
    if not job.get("title") and len(card) > 1:
        job["title"] = card[1]
    # Prepared materials (from agent/prepare.py): what was tailored + the recruiter outreach row.
    try:
        job["change_list"] = json.loads(job["changes"]) if job.get("changes") else []
    except (json.JSONDecodeError, TypeError):
        job["change_list"] = []
    job["outreach"] = None
    if conn is not None:
        o = conn.execute("SELECT * FROM outreach WHERE job_id = ?", (job["id"],)).fetchone()
        if o:
            job["outreach"] = dict(o)
            job["outreach"]["confidence_label"] = CONFIDENCE_LABELS.get(o["confidence"] or "", o["confidence"] or "")
    r = json.loads(job["reasons"]) if job.get("reasons") else {}
    job["why"] = r.get("reasons", [])
    job["concerns"] = r.get("concerns", [])
    job["glance_items"] = [l.strip() for l in (job.get("glance") or "").splitlines() if l.strip()]
    job["req_items"] = [l.strip() for l in (job.get("requirements") or "").splitlines()
                        if l.strip() and not l.startswith("You match")]
    return job


def tab_counts(conn) -> dict:
    counts = {}
    for key, (_, where, _) in TABS.items():
        counts[key] = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}").fetchone()[0]
    return counts


def back(request: Request) -> RedirectResponse:
    """After a button click, return to the page you were on (303 = 'go GET this page')."""
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


# ------------------------------------------------------------------ pages
@app.get("/")
def home():
    return RedirectResponse("/overview")


def days_left(deadline: str | None) -> int | None:
    """'January 1, 2027 at 11:59 PM' → whole days from now (None if missing or unparseable)."""
    if not deadline:
        return None
    try:
        d = datetime.strptime(deadline.strip(), "%B %d, %Y at %I:%M %p")
    except ValueError:
        return None
    return (d - datetime.now()).days


def skip_reason_group(note: str | None, decision: str | None) -> str:
    """Collapse the many specific skip notes into a few readable reasons."""
    n = note or ""
    if decision == "skipped":
        return "Skipped by you"
    if n.startswith("not a job"):
        return "Training program, not a job"
    if n.startswith("not eligible: requires") and any(y in n for y in ("Sophomore", "Junior", "Senior")):
        return "Class year: needs sophomore or older"
    if n.startswith("not eligible: must graduate"):
        return "Graduation year too early"
    if n.startswith("not eligible: requires"):
        return "Graduate degree required"
    if n.startswith("low fit"):
        return "Low fit (scored under 60)"
    if n == "posting closed":
        return "Posting closed"
    if n == "you already applied":
        return "Already applied"
    return "Other"


@app.get("/overview", response_class=HTMLResponse)
def overview(request: Request):
    conn = db.connect()
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]

    # Funnel: how many jobs reach each stage.
    found = q("SELECT COUNT(*) FROM jobs")
    read = q("SELECT COUNT(*) FROM jobs WHERE description IS NOT NULL")
    eligible = q("SELECT COUNT(*) FROM jobs WHERE description IS NOT NULL "
                 "AND IFNULL(status_note,'') NOT LIKE 'not eligible%' AND status NOT IN ('fetched','failed')")
    good = q("SELECT COUNT(*) FROM jobs WHERE score >= 60")
    approved = q("SELECT COUNT(*) FROM jobs WHERE status IN ('approved','submitted')")
    applied = q("SELECT COUNT(*) FROM jobs WHERE status = 'submitted'")
    funnel = [("Found on Handshake", found, "jobs the agent has seen in your searches"),
              ("Read", read, "job pages opened and read in full"),
              ("Eligible", eligible, "open to your class year (passed the class-year/graduation rules)"),
              ("Good fit (60+, old scoring)", good, "scored 60+ before AI scoring was turned off"),
              ("Approved", approved, "passed the rules or approved by you"),
              ("Applied", applied, "submitted on Handshake")]

    # Per-search performance.
    searches = conn.execute("""
        SELECT IFNULL(source,'?') AS source, COUNT(*) AS found,
               SUM(description IS NOT NULL) AS read,
               SUM(description IS NOT NULL AND IFNULL(status_note,'') NOT LIKE 'not eligible%'
                   AND status NOT IN ('fetched','failed')) AS eligible,
               SUM(score >= 60) AS good
        FROM jobs GROUP BY source ORDER BY good DESC, found DESC""").fetchall()

    # Why jobs were skipped.
    reasons: dict[str, int] = {}
    for r in conn.execute("SELECT status_note, user_decision FROM jobs WHERE status='skipped'"):
        g = skip_reason_group(r["status_note"], r["user_decision"])
        reasons[g] = reasons.get(g, 0) + 1
    reasons = sorted(reasons.items(), key=lambda kv: -kv[1])

    # Deadlines for jobs you might still act on.
    upcoming = []
    for r in conn.execute("SELECT id, title, company, deadline, status, score, url FROM jobs "
                          "WHERE status IN ('scored','approved')"):
        upcoming.append({**dict(r), "days": days_left(r["deadline"])})
    upcoming.sort(key=lambda j: (j["days"] is None, j["days"] if j["days"] is not None else 0))

    runs = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 15").fetchall()
    last_run = runs[0]["at"] if runs else None

    return templates.TemplateResponse(request, "overview.html", {
        "tab": "overview", "tabs": TABS, "counts": tab_counts(conn), "totals": db.status_counts(conn),
        "found": found, "waiting": q("SELECT COUNT(*) FROM jobs WHERE status IN ('new','fetched')"),
        "queue": q("SELECT COUNT(*) FROM jobs WHERE status='scored'"),
        "approved": approved, "applied": applied,
        "funnel": funnel, "funnel_max": max(found, 1),
        "searches": searches, "reasons": reasons, "reasons_max": max([n for _, n in reasons] or [1]),
        "upcoming": upcoming, "runs": runs, "last_run": last_run,
    })


@app.get("/tab/{tab}", response_class=HTMLResponse)
def show_tab(request: Request, tab: str, kind: str | None = None):
    if tab not in TABS:
        tab = "queue"
    label, where, order = TABS[tab]
    if tab == "skipped" and kind in SKIP_KINDS:
        where += " AND " + SKIP_KINDS[kind][1]
    conn = db.connect()
    rows = conn.execute(f"SELECT * FROM jobs WHERE {where} ORDER BY {order}").fetchall()
    skip_counts = {k: conn.execute(f"SELECT COUNT(*) FROM jobs WHERE status='skipped' AND {w}").fetchone()[0]
                   for k, (_, w) in SKIP_KINDS.items()}
    return templates.TemplateResponse(request, "jobs.html", {
        "tab": tab, "label": label, "jobs": [prepare(r, conn) for r in rows], "tabs": TABS,
        "counts": tab_counts(conn), "totals": db.status_counts(conn),
        "kind": kind, "skip_kinds": SKIP_KINDS, "skip_counts": skip_counts,
    })


SEARCH_LIMIT = 50
# Plain-English stage for every status, including ones no tab shows (new/fetched).
STAGE_HELP = {
    "new": "Found in a search, not read yet: the bot reads it on a coming run",
    "fetched": "Read, waiting to be checked against your rules",
}


@app.get("/search", response_class=HTMLResponse)
def search(request: Request, q: str = ""):
    """Find one job: by Handshake link or job id, or by words in its title/company."""
    q = q.strip()
    conn = db.connect()
    rows, total = [], 0
    if q:
        m = re.search(r"/jobs/(\d+)", q) or re.fullmatch(r"\d{5,}", q)
        if m:   # a pasted Handshake link or a bare job id → that one job
            job_id = m.group(1) if m.re.groups else m.group(0)
            rows = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchall()
            total = len(rows)
        else:   # every word must appear somewhere in title, company or the search-card text
            words = q.split()[:8]
            where = " AND ".join(["(IFNULL(title,'') || ' ' || IFNULL(company,'') || ' ' || IFNULL(card_text,'')) LIKE ?"] * len(words))
            params = [f"%{w}%" for w in words]
            total = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}", params).fetchone()[0]
            # Jobs you've acted on come first, then the most recently found.
            rows = conn.execute(
                f"""SELECT * FROM jobs WHERE {where}
                    ORDER BY CASE status WHEN 'new' THEN 2 WHEN 'fetched' THEN 1 ELSE 0 END,
                             created_at DESC LIMIT {SEARCH_LIMIT}""", params).fetchall()
    return templates.TemplateResponse(request, "jobs.html", {
        "tab": "search", "label": f"Search: “{q}”" if q else "Search", "q": q,
        "jobs": [prepare(r, conn) for r in rows], "total": total, "limit": SEARCH_LIMIT,
        "stage_help": STAGE_HELP, "tabs": TABS, "counts": tab_counts(conn), "totals": db.status_counts(conn),
        "kind": None, "skip_kinds": SKIP_KINDS, "skip_counts": {},
    })


@app.get("/stats", response_class=HTMLResponse)
def stats(request: Request):
    conn = db.connect()
    prof = load_profile()
    auto_min = prof["approval"]["auto_approve_min_score"]
    bands = []
    for lo, hi, name in [(auto_min, 101, f"{auto_min}+ (auto-apply candidates)"),
                         (prof["approval"]["queue_min_score"], auto_min, "Queue range")]:
        rows = conn.execute(
            "SELECT user_decision, COUNT(*) n FROM jobs WHERE user_decision IS NOT NULL "
            "AND score >= ? AND score < ? GROUP BY user_decision", (lo, hi)).fetchall()
        d = {r["user_decision"]: r["n"] for r in rows}
        total = sum(d.values())
        bands.append({"name": name, "approved": d.get("approved", 0), "skipped": d.get("skipped", 0),
                      "total": total, "rate": round(100 * d.get("approved", 0) / total) if total else None})
    rescued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status_note LIKE 'moved to queue by you%'").fetchone()[0]
    top = bands[0]
    ready = top["total"] >= 20 and (top["rate"] or 0) >= 95
    return templates.TemplateResponse(request, "stats.html", {
        "tab": "stats", "tabs": TABS, "counts": tab_counts(conn), "totals": db.status_counts(conn),
        "bands": bands, "rescued": rescued, "ready": ready, "auto_min": auto_min,
        "auto_on": prof["approval"]["auto_approve"],
    })


# ------------------------------------------------------------------ actions (buttons)
def decide(job_id: str, status: str, decision: str | None, note: str | None, only_from: tuple):
    conn = db.connect()
    placeholders = ",".join("?" * len(only_from))
    conn.execute(
        f"""UPDATE jobs SET status = ?, user_decision = ?, status_note = ?,
               decided_at = CASE WHEN ? IS NULL THEN NULL ELSE datetime('now') END
            WHERE id = ? AND status IN ({placeholders})""",
        (status, decision, note, decision, job_id, *only_from),
    )
    conn.commit()


@app.post("/job/{job_id}/approve")
def approve(request: Request, job_id: str):
    decide(job_id, "approved", "approved", None, ("scored", "skipped"))
    return back(request)


@app.post("/job/{job_id}/skip")
def skip(request: Request, job_id: str):
    decide(job_id, "skipped", "skipped", "skipped by you", ("scored", "approved"))
    return back(request)


@app.post("/job/{job_id}/undo")
def undo(request: Request, job_id: str):
    """Put a job you approved or skipped back in the queue (only before it's submitted)."""
    decide(job_id, "scored", None, None, ("approved", "skipped"))
    return back(request)


@app.post("/job/{job_id}/requeue")
def requeue(request: Request, job_id: str):
    """You disagree with the agent's skip: move it into your queue. Counted in Stats."""
    decide(job_id, "scored", None, "moved to queue by you (agent had skipped)", ("skipped",))
    return back(request)


@app.post("/job/{job_id}/sent")
def mark_sent(request: Request, job_id: str):
    """You sent the Gmail draft yourself: record it."""
    conn = db.connect()
    conn.execute("UPDATE outreach SET status='sent', sent_at=datetime('now') WHERE job_id = ?", (job_id,))
    conn.commit()
    return back(request)


@app.post("/job/{job_id}/applied-myself")
def applied_myself(request: Request, job_id: str):
    """You applied yourself (company site / Handshake) for a job the bot couldn't finish."""
    conn = db.connect()
    conn.execute("UPDATE jobs SET status='submitted', submitted_at=datetime('now'), status_note='applied by you' "
                 "WHERE id = ? AND status IN ('external','flagged')", (job_id,))
    conn.commit()
    return back(request)


EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[A-Za-z]{2,}$")


def back_with(request: Request, job_id: str, msg: str) -> RedirectResponse:
    """Back to the same page with a one-line message shown on that job's card."""
    full = (request.headers.get("referer") or "/").split("#")[0]
    ref, _, query = full.partition("?")
    keep = {k: v[0] for k, v in parse_qs(query).items() if k in ("q", "kind")}   # stay on the same search / filter
    return RedirectResponse(f"{ref}?{urlencode({**keep, 'msg': msg, 'job': job_id})}#job-{job_id}", status_code=303)


@app.post("/job/{job_id}/email-approve")
async def email_approve(request: Request, job_id: str):
    """Approve the email from the dashboard. If you typed an address, it goes into the Gmail draft's To
    field first. The scheduler then sends it the next weekday morning, after the application is in."""
    form = parse_qs((await request.body()).decode())
    to = (form.get("to") or [""])[0].strip()
    conn = db.connect()
    o = conn.execute("SELECT * FROM outreach WHERE job_id = ?", (job_id,)).fetchone()
    if not o or not o["draft_id"]:
        return back_with(request, job_id, "There's no email draft for this job yet.")
    to = to or (o["recruiter_email"] or "").strip()
    if not to:
        return back_with(request, job_id, "Type the recipient's email address first, then approve.")
    if not EMAIL_RE.match(to):
        return back_with(request, job_id, f"“{to}” doesn't look like an email address. Check it and try again.")
    if to != (o["recruiter_email"] or "").strip():
        try:
            from agent import gmail_api
            gmail_api.set_draft_to(o["draft_id"], to)
        except Exception as e:
            return back_with(request, job_id, f"Couldn't update the draft's address ({type(e).__name__}). Nothing was approved.")
        conn.execute("UPDATE outreach SET recruiter_email=?, confidence='user', "
                     "source_url=NULL, research_notes='Address added by you on the dashboard.' WHERE job_id=?", (to, job_id))
    conn.execute("UPDATE outreach SET status='approved' WHERE job_id = ? AND status IN ('drafted','approved')", (job_id,))
    conn.commit()
    return back_with(request, job_id, f"Approved. It goes to {to} the next weekday morning, after the application is in.")


@app.post("/job/{job_id}/email-unapprove")
def email_unapprove(request: Request, job_id: str):
    conn = db.connect()
    was = conn.execute("SELECT status FROM outreach WHERE job_id = ?", (job_id,)).fetchone()
    conn.execute("UPDATE outreach SET status='drafted', send_at=NULL WHERE job_id = ? AND status IN ('approved','scheduled')", (job_id,))
    conn.commit()
    if was and was["status"] == "scheduled":   # take it off the list Google reads, right now
        from agent import schedule_send
        rows = [(r["draft_id"], r["send_at"]) for r in
                conn.execute("SELECT draft_id, send_at FROM outreach WHERE status='scheduled' ORDER BY send_at")]
        schedule_send.write_schedule(rows, dry_run=False)
    return back(request)


@app.post("/job/{job_id}/reprepare")
def reprepare(request: Request, job_id: str):
    """Send a prepared job back to 'approved' so the agent regenerates its materials next run."""
    decide(job_id, "approved", "approved", None, ("ready",))
    return back(request)


@app.post("/approve-all")
def approve_all(request: Request, min_score: int = 80):
    conn = db.connect()
    conn.execute(
        "UPDATE jobs SET status='approved', user_decision='approved', decided_at=datetime('now') "
        "WHERE status='scored' AND score >= ?", (min_score,))
    conn.commit()
    return back(request)
