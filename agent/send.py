"""
send.py: send the recruiter emails YOU approved on the dashboard. Runs at 9:00 AM on weekdays
(Windows Task Scheduler task "HandshakeSend"), separately from the main agent, so a long 8 AM
browse can never delay it.

ONLY emails with outreach.status = 'approved' are sent: you clicked "Approve – send at 9".
Nothing else is ever sent.

For each one, right before sending, it re-reads the draft as it is NOW in Gmail (so your edits
are kept) and refuses to send if:
  - the draft is gone (you deleted it or sent it yourself) → marked 'sent?' for you to check
  - it has no recipient, or no PDF attached                 → stays approved, flagged on the dashboard
Sends are spaced 1-3 minutes apart, like a person working through their outbox.

Run:  .venv\\Scripts\\python.exe -m agent.send              (only on weekdays 9:00-11:59)
      .venv\\Scripts\\python.exe -m agent.send --now        (send approved emails right now)
      .venv\\Scripts\\python.exe -m agent.send --dry-run    (show what would be sent)
"""
import argparse
import random
import sys
import time
from datetime import datetime

from agent import db, gmail_api


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="ignore the weekday 9-12 window")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now = datetime.now()
    if not args.now and not args.dry_run and (now.weekday() >= 5 or not 9 <= now.hour < 12):
        print("Outside the weekday 9:00-12:00 send window; nothing sent.")
        return
    conn = db.connect()
    todo = conn.execute("""SELECT o.*, j.company, j.title, j.status AS job_status FROM outreach o JOIN jobs j ON j.id = o.job_id
                           WHERE o.status = 'approved' AND IFNULL(o.draft_id,'') != ''""").fetchall()
    print(f"{len(todo)} approved email(s) to send")
    if not todo:
        return
    if not gmail_api.available():
        if not args.dry_run:
            db.log_run(conn, "outreach", "error", "Gmail not connected; approved emails were NOT sent")
        print("Gmail not connected (no token.json). Run: python -m agent.gmail_api --setup")
        sys.exit(1)

    if not args.now and not args.dry_run:
        # Don't send at 9:00 sharp: wait until a random, non-round time between 9:00 and 9:30
        # (a minute that isn't a multiple of 5, e.g. 9:07:41 or 9:23:12).
        minute = random.choice([m for m in range(1, 30) if m % 5])
        target = now.replace(hour=9, minute=minute, second=random.randint(0, 59), microsecond=0)
        wait = (target - datetime.now()).total_seconds()
        if wait > 0:
            print(f"Waiting until {target:%H:%M:%S} to send")
            sys.stdout.flush()
            time.sleep(wait)

    sent = held = 0
    for i, o in enumerate(todo):
        label = f"{o['company']} | {o['title']}"
        info = gmail_api.draft_info(o["draft_id"])
        if info is None:
            if not args.dry_run:
                conn.execute("UPDATE outreach SET status='sent?', followup_sent_at=NULL WHERE job_id=?", (o["job_id"],))
            print(f"  {label}: draft no longer in Gmail (deleted or sent by you); marked 'sent?'")
            held += 1
        elif o["job_status"] != "submitted":
            # The email talks about an application, so it waits until the application is actually in.
            # (the dashboard card already says it's waiting; research notes are left alone)
            print(f"  {label}: held, application not submitted yet ({o['job_status']})")
            held += 1
        elif not info["to"].strip() or not any(f.lower().endswith(".pdf") for f in info["attachments"]):
            why = "no recipient" if not info["to"].strip() else "no PDF attached"
            if not args.dry_run:
              conn.execute("UPDATE outreach SET research_notes = ? WHERE job_id=?",
                         (f"NOT SENT at {now:%b %d %H:%M}: {why}. Fix the draft in Gmail; it stays approved.", o["job_id"]))
            print(f"  {label}: NOT sent ({why})")
            held += 1
        elif args.dry_run:
            print(f"  {label}: would send to {info['to']} with {info['attachments']}")
        else:
            m = gmail_api.send_draft(o["draft_id"])
            conn.execute("UPDATE outreach SET status='sent', sent_at=datetime('now'), gmail_thread_id=?, recruiter_email=? "
                         "WHERE job_id=?", (m["thread_id"], info["to"], o["job_id"]))
            print(f"  {label}: sent to {info['to']}")
            sent += 1
            if i < len(todo) - 1:
                time.sleep(random.uniform(60, 180))
        conn.commit()
    if not args.dry_run:
        db.log_run(conn, "outreach", "ok", f"Sent {sent} recruiter email(s)" + (f", {held} held back" if held else ""))


if __name__ == "__main__":
    sys.exit(main())
