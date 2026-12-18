"""
report.py: email you a summary of everything the agent did in a day.

Sent once per day, to you only (the address in resume.yaml), through your Gmail:
  - at the end of the last run of the day (any run that finishes after 10 PM), and
  - if a day's report was missed (PC asleep / run skipped), at the next run.

Contents: applications submitted, recruiter emails sent / scheduled, what needs YOU (emails to
approve, jobs the bot couldn't finish, errors), why jobs were skipped, the work queue, and the run log.

Run:  .venv\\Scripts\\python.exe -m agent.report                 (send if due; normal use)
      .venv\\Scripts\\python.exe -m agent.report --now           (send today's report right now)
      .venv\\Scripts\\python.exe -m agent.report --preview       (write it to logs\\report-preview.html, send nothing)
      .venv\\Scripts\\python.exe -m agent.report --date 2026-12-17 --now
"""
import argparse
import base64
import html
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from email.message import EmailMessage

import yaml

from agent import db, gmail_api
from agent.login import ROOT

SEND_AFTER_HOUR = 22          # a run finishing after 10 PM sends that day's report


def my_address() -> str:
    resume = yaml.safe_load((ROOT / "config" / "resume.yaml").read_text(encoding="utf-8"))
    return next(c for c in resume["header"]["contact"] if "@" in c)


def already_sent(conn, day: str) -> bool:
    return conn.execute("SELECT 1 FROM runs WHERE script='report' AND status='ok' AND summary LIKE ?",
                        (f"%{day}%",)).fetchone() is not None


def esc(s) -> str:
    return html.escape(str(s or ""))


def table(rows: list[list], head: list[str]) -> str:
    if not rows:
        return "<p style='color:#777;margin:4px 0 12px'>None.</p>"
    th = "".join(f"<th style='text-align:left;padding:4px 10px 4px 0;border-bottom:1px solid #ddd'>{h}</th>" for h in head)
    trs = "".join("<tr>" + "".join(f"<td style='padding:4px 10px 4px 0;vertical-align:top'>{c}</td>" for c in r) + "</tr>"
                  for r in rows)
    return f"<table style='border-collapse:collapse;font-size:14px;margin:4px 0 14px'><tr>{th}</tr>{trs}</table>"


def job_link(j) -> str:
    jid = j["jid"] if "jid" in j.keys() else j["id"]
    return f"<a href='https://app.joinhandshake.com/jobs/{jid}'>{esc(j['company'])}</a>"


def skip_reason(note: str) -> str:
    """Group skip reasons: 'not eligible: requires Junior/Senior' → 'not eligible (class year)'."""
    n = (note or "").lower()
    for key, label in [("external", "external application (company site)"), ("location", "location"),
                       ("training program", "training / educational program"), ("handshake type", "not a job (fellowship, volunteer, ...)"),
                       ("full-time job", "full-time graduate job"), ("requires", "not eligible (class year / degree)"),
                       ("graduate", "not eligible (graduation year)"), ("closed", "posting closed"),
                       ("already applied", "already applied"), ("didn't load", "page didn't load"), ("low fit", "low fit (old scoring)")]:
        if key in n:
            return label
    return note[:60] or "other"


def build(conn, day: str) -> tuple[str, str, str]:
    """(subject, html, plain-text summary) for one day (YYYY-MM-DD, local time)."""
    q = lambda sql, *a: conn.execute(sql, a).fetchall()
    submitted = q("SELECT *, datetime(submitted_at,'localtime') AS sub_local FROM jobs "
                  "WHERE status='submitted' AND date(submitted_at,'localtime')=? ORDER BY submitted_at", day)
    changed = q("SELECT * FROM jobs WHERE date(status_at)=?", day)
    skipped = [j for j in changed if j["status"] == "skipped"]
    flagged = [j for j in changed if j["status"] == "flagged"]
    sent = q("""SELECT o.*, j.company, j.title FROM outreach o JOIN jobs j ON j.id=o.job_id
                WHERE o.status='sent' AND (date(o.sent_at,'localtime')=? OR substr(o.send_at,1,10)=?)""", day, day)
    scheduled = q("""SELECT o.*, j.company, j.title FROM outreach o JOIN jobs j ON j.id=o.job_id
                     WHERE o.status='scheduled' ORDER BY o.send_at""")
    to_approve = q("""SELECT o.*, j.company, j.title, j.id AS jid FROM outreach o JOIN jobs j ON j.id=o.job_id
                      WHERE o.status='drafted' AND j.status='submitted' AND IFNULL(o.recruiter_email,'')!=''
                      ORDER BY j.submitted_at DESC""")
    no_address = q("""SELECT COUNT(*) FROM outreach o JOIN jobs j ON j.id=o.job_id
                      WHERE o.status='drafted' AND j.status='submitted' AND IFNULL(o.recruiter_email,'')=''""")[0][0]
    all_flagged = q("SELECT * FROM jobs WHERE status='flagged' ORDER BY status_at DESC")
    manual = q("SELECT * FROM jobs WHERE status='external' ORDER BY score DESC")
    runs = q("SELECT * FROM runs WHERE date(at)=? AND script!='report' ORDER BY id", day)
    problems = [r for r in runs if r["status"] in ("error", "stopped")]
    counts = dict(q("SELECT status, COUNT(*) FROM jobs GROUP BY status"))

    def run_total(script: str, pattern: str) -> int:
        return sum(int(m.group(1)) for r in runs if r["script"] == script and r["status"] == "ok"
                   for m in [re.search(pattern, r["summary"] or "")] if m)
    found = run_total("browse", r"(\d+) new jobs")
    read = run_total("fetch", r"Read (\d+) job page")
    approved = run_total("score", r"(\d+) approved")

    d = datetime.strptime(day, "%Y-%m-%d")
    needs = len(to_approve) + len(all_flagged) + len(problems)
    subject = (f"Handshake bot, {d:%a %b} {d.day}: {len(submitted)} applied, {len(sent)} emails sent"
               + (f", {needs} need you" if needs else ""))

    h = [f"<div style='font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#222;max-width:760px'>",
         f"<h2 style='margin:0 0 4px'>Handshake bot: {d:%A, %B} {d.day}</h2>",
         f"<p style='margin:0 0 16px;color:#555'><b>{len(submitted)}</b> applications submitted · "
         f"<b>{len(sent)}</b> recruiter emails sent · <b>{len(scheduled)}</b> scheduled · "
         f"<b>{found}</b> new postings found · <b>{read}</b> read · <b>{approved}</b> approved by the rules · "
         f"<b>{len(skipped)}</b> skipped</p>"]

    # Needs you
    h.append("<h3 style='margin:18px 0 4px'>Needs you</h3>")
    if not needs and not manual:
        h.append("<p style='color:#777'>Nothing. 🎉</p>")
    if to_approve:
        h.append(f"<p style='margin:6px 0 2px'><b>{len(to_approve)} recruiter email(s) to approve</b> (applied; draft ready in Gmail). "
                 "Approve on the dashboard, or reply to me in Claude, and they go out the next weekday 9:00-9:30.</p>")
        h.append(table([[job_link(o), esc(o["title"]), esc(o["recruiter_email"]),
                         f"<a href='{esc(o['draft_url'])}'>read draft</a>"] for o in to_approve],
                       ["Company", "Role", "To", ""]))
    if all_flagged:
        h.append(f"<p style='margin:6px 0 2px'><b>{len(all_flagged)} application(s) the bot couldn't finish</b></p>")
        h.append(table([[job_link(j), esc(j["title"]), esc((j["status_note"] or "")[:160])] for j in all_flagged],
                       ["Company", "Role", "Why"]))
    if problems:
        h.append("<p style='margin:6px 0 2px'><b>Run problems</b></p>")
        h.append(table([[esc(r["at"][11:16]), esc(r["script"]), esc(r["status"]), esc(r["summary"])] for r in problems],
                       ["Time", "Step", "", "What happened"]))
    if manual:
        h.append(f"<p style='margin:6px 0 2px;color:#555'>Still on your 'Apply yourself' list: {len(manual)} job(s) "
                 f"({', '.join(esc(j['company']) for j in manual[:6])}{'…' if len(manual) > 6 else ''}).</p>")

    # Applications
    h.append(f"<h3 style='margin:18px 0 4px'>Applications submitted ({len(submitted)})</h3>")
    h.append(table([[esc(datetime.fromisoformat(j["sub_local"]).strftime("%I:%M %p").lstrip("0")),
                     job_link(j), esc(j["title"]), esc((j["status_note"] or "").replace("submitted on Handshake ", ""))]
                    for j in submitted], ["Time", "Company", "Role", "Attached"]))

    # Emails
    h.append(f"<h3 style='margin:18px 0 4px'>Recruiter emails</h3>")
    h.append(f"<p style='margin:4px 0 2px'>Sent ({len(sent)})</p>")
    h.append(table([[esc(o["company"]), esc(o["recruiter_email"]), esc(o["subject"])] for o in sent], ["Company", "To", "Subject"]))
    h.append(f"<p style='margin:4px 0 2px'>Scheduled ({len(scheduled)}): Google sends these from your Gmail</p>")
    h.append(table([[esc((o["send_at"] or "")[:16].replace("T", " ")), esc(o["company"]), esc(o["recruiter_email"])]
                    for o in scheduled], ["When", "Company", "To"]))
    if no_address:
        h.append(f"<p style='color:#777;margin:0 0 12px'>{no_address} applied job(s) have a draft but no recruiter address was found.</p>")

    # Skipped
    reasons = Counter(skip_reason(j["status_note"]) for j in skipped)
    h.append(f"<h3 style='margin:18px 0 4px'>Skipped today ({len(skipped)})</h3>")
    h.append(table([[esc(r), n] for r, n in reasons.most_common()], ["Reason", "Jobs"]))

    # Queue
    h.append("<h3 style='margin:18px 0 4px'>Queue</h3>")
    h.append(table([["Approved, being prepared", counts.get("approved", 0)],
                    ["Prepared, waiting to apply (max 25/day)", counts.get("ready", 0)],
                    ["Found, not read yet", counts.get("new", 0)],
                    ["Applied in total", counts.get("submitted", 0)]], ["", "Jobs"]))

    # Run log
    h.append("<h3 style='margin:18px 0 4px'>Run log</h3>")
    h.append(table([[esc(r["at"][11:16]), esc(r["script"]), esc(r["summary"])] for r in runs], ["Time", "Step", "Result"]))
    h.append("<p style='color:#999;font-size:12px'>Sent by your Handshake agent. Details: dashboard at http://localhost:8000 "
             "(when your PC is on).</p></div>")

    text = (f"{subject}\n\nApplications submitted: {len(submitted)}\n"
            + "".join(f"  - {j['company']}: {j['title']}\n" for j in submitted)
            + f"\nEmails to approve: {len(to_approve)}; couldn't finish: {len(all_flagged)}; run problems: {len(problems)}\n")
    return subject, "".join(h), text


def send(to: str, subject: str, html_body: str, text: str) -> None:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    gmail_api.service(False).users().messages().send(userId="me", body={"raw": raw}).execute()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="send the report now (even if early or already sent)")
    ap.add_argument("--preview", action="store_true", help="write logs/report-preview.html, send nothing")
    ap.add_argument("--date", help="YYYY-MM-DD (default: today)")
    args = ap.parse_args()

    conn = db.connect()
    today = date.today().isoformat()
    if args.preview or args.now:
        days = [args.date or today]
    else:
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        days = [d for d in (yesterday, today) if not already_sent(conn, d)
                and (d != today or datetime.now().hour >= SEND_AFTER_HOUR)]
        # only catch up on yesterday if anything happened then
        days = [d for d in days if d == today or conn.execute("SELECT 1 FROM runs WHERE date(at)=?", (d,)).fetchone()]
    if not days:
        print("No report due.")
        return
    for day in days:
        subject, body, text = build(conn, day)
        if args.preview:
            out = ROOT / "logs" / "report-preview.html"
            out.write_text(body, encoding="utf-8")
            print(f"{subject}\nPreview written to {out}")
            continue
        if not gmail_api.available():
            print("Gmail not connected; report not sent.")
            sys.exit(1)
        send(my_address(), subject, body, text)
        db.log_run(conn, "report", "ok", f"Daily report for {day} emailed")
        print(f"Sent: {subject}")


if __name__ == "__main__":
    sys.exit(main())
