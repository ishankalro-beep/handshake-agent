"""
schedule_send.py: give each email YOU approved a send time, and hand it to Google to send.

Your PC sleeps in the mornings, so sending from here doesn't work. Instead:
  1. This step (run at the start and end of every agent run) picks, for every approved email whose
     application is SUBMITTED, a random non-round time on the next weekday between 9:00 and 9:30
     (e.g. 9:07:41; several emails go out 1-3 minutes apart) → status 'scheduled'.
  2. It writes the list into ONE special Gmail draft with no recipient:
        "Handshake agent send schedule (do not send or delete)"
     one line per email:  <gmail draft id>|<send time>
  3. The Google Apps Script in google-apps-script/send_scheduled.gs (runs on Google's servers every
     5 minutes, in your own account) sends each listed draft when its time comes, exactly as the
     draft looks in Gmail then (your edits are kept). It never sends anything not on the list.

Each run also checks on earlier ones:
  - draft gone after its time  → 'sent'
  - draft gone before its time → 'sent?' (you deleted or sent it yourself)
  - draft still there 3+ hours after its time → Google didn't send it: back to 'approved' (rescheduled)

Run:  .venv\\Scripts\\python.exe -m agent.schedule_send            (normal)
      .venv\\Scripts\\python.exe -m agent.schedule_send --dry-run  (show, change nothing)
      .venv\\Scripts\\python.exe -m agent.schedule_send --test-to you@example.com --in 6
            (send yourself a test email through Google in 6 minutes, to check the script works)
"""
import argparse
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

from agent import db, gmail_api
from agent.login import ROOT

SCHEDULE_SUBJECT = "Handshake agent send schedule (do not send or delete)"
SCHEDULE_ID_FILE = ROOT / "schedule_draft_id.txt"
MISSED_AFTER = timedelta(hours=3)


def next_morning(now: datetime) -> datetime:
    """The next weekday 9:00 that's still ahead (today if it's a weekday before 9)."""
    day = now.replace(hour=9, minute=0, second=0, microsecond=0)
    if now >= day:
        day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def pick_times(n: int, morning: datetime, taken: set[datetime]) -> list[datetime]:
    """n send times: first at a random non-round minute 9:01-9:29, then 1-3 minutes apart."""
    t = morning.replace(minute=random.choice([m for m in range(1, 30) if m % 5]), second=random.randint(0, 59))
    out = []
    for _ in range(n):
        while t in taken or t.minute % 5 == 0:
            t += timedelta(seconds=random.randint(37, 97))
        out.append(t)
        taken.add(t)
        t += timedelta(seconds=random.randint(60, 180))
    return out


def iso(t: datetime) -> str:
    return t.astimezone().isoformat(timespec="seconds")        # with your UTC offset, e.g. -05:00


def write_schedule(rows: list[tuple[str, str]], dry_run: bool) -> None:
    """Replace the schedule draft with the current list (or remove it when empty)."""
    body = "Do not send or delete. The Handshake agent's Google script reads this list.\n\n" + \
           "\n".join(f"{did}|{when}" for did, when in rows) + "\n"
    old = SCHEDULE_ID_FILE.read_text().strip() if SCHEDULE_ID_FILE.exists() else ""
    if dry_run:
        print("Schedule draft would contain:\n" + body)
        return
    svc = gmail_api.service(False)
    if old:
        try:
            svc.users().drafts().delete(userId="me", id=old).execute()
        except Exception:
            pass
    if rows:
        d = gmail_api.create_draft("", SCHEDULE_SUBJECT, body, None)
        SCHEDULE_ID_FILE.write_text(d["draft_id"])
    else:
        SCHEDULE_ID_FILE.unlink(missing_ok=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-to", help="send a test email to this address through the Google script")
    ap.add_argument("--in", dest="minutes", type=int, default=6, help="minutes from now for --test-to")
    args = ap.parse_args()

    if not gmail_api.available():
        print("Gmail not connected (no token.json). Run: python -m agent.gmail_api --setup")
        sys.exit(1)
    conn = db.connect()
    now = datetime.now()
    changed = False
    notes = []

    # 1) Check on emails scheduled earlier.
    for o in conn.execute("""SELECT o.*, j.company FROM outreach o JOIN jobs j ON j.id = o.job_id
                             WHERE o.status = 'scheduled'""").fetchall():
        when = datetime.fromisoformat(o["send_at"]).replace(tzinfo=None) if o["send_at"] else now
        info = gmail_api.draft_info(o["draft_id"])
        if info is None:
            new = "sent" if when <= now else "sent?"
            print(f"  {o['company']}: draft gone {'after' if new == 'sent' else 'BEFORE'} its time → {new}")
            if not args.dry_run:
                conn.execute("UPDATE outreach SET status=?, sent_at=? WHERE job_id=?",
                             (new, o["send_at"] if new == "sent" else None, o["job_id"]))
            changed = True
            notes.append(f"{o['company']}: {new}")
        elif now - when > MISSED_AFTER:
            print(f"  {o['company']}: NOT sent by Google at {when:%a %H:%M} → rescheduling")
            if not args.dry_run:
                conn.execute("UPDATE outreach SET status='approved', send_at=NULL WHERE job_id=?", (o["job_id"],))
                db.log_run(conn, "outreach", "error",
                           f"Google script didn't send {o['company']} at {when:%a %H:%M}; rescheduled. Is the script's trigger installed?")
            changed = True

    # 2) Schedule approved emails whose application is in.
    todo = conn.execute("""SELECT o.*, j.company, j.status AS job_status FROM outreach o JOIN jobs j ON j.id = o.job_id
                           WHERE o.status = 'approved' AND IFNULL(o.draft_id,'') != ''""").fetchall()
    ready = []
    for o in todo:
        if o["job_status"] != "submitted":
            print(f"  {o['company']}: waiting, application not submitted yet ({o['job_status']})")
            continue
        info = gmail_api.draft_info(o["draft_id"])
        if info is None:
            print(f"  {o['company']}: draft is gone from Gmail → 'sent?'")
            if not args.dry_run:
                conn.execute("UPDATE outreach SET status='sent?' WHERE job_id=?", (o["job_id"],))
            continue
        if not info["to"].strip() or not any(f.lower().endswith(".pdf") for f in info["attachments"]):
            why = "no recipient" if not info["to"].strip() else "no PDF attached"
            print(f"  {o['company']}: NOT scheduled ({why}); add the address on the dashboard")
            if not args.dry_run:
                conn.execute("UPDATE outreach SET research_notes=? WHERE job_id=?",
                             (f"NOT SCHEDULED ({now:%b %d %H:%M}): {why}. Add the address on the dashboard (or attach the PDF in Gmail); it stays approved.", o["job_id"]))
            continue
        ready.append(o)

    if ready or args.test_to:
        morning = next_morning(now)
        taken = {datetime.fromisoformat(r["send_at"]).replace(tzinfo=None) for r in
                 conn.execute("SELECT send_at FROM outreach WHERE status='scheduled' AND send_at IS NOT NULL")}
        for o, t in zip(ready, pick_times(len(ready), morning, taken)):
            print(f"  {o['company']}: scheduled for {t:%a %b %d %H:%M:%S}")
            if not args.dry_run:
                conn.execute("UPDATE outreach SET status='scheduled', send_at=? WHERE job_id=?", (iso(t), o["job_id"]))
            changed = True
            notes.append(f"{o['company']} → {t:%a %H:%M}")

    # Optional self-test: a draft to yourself, due in a few minutes (not stored in the database).
    test_row = []
    if args.test_to:
        t = now + timedelta(minutes=args.minutes)
        d = gmail_api.create_draft(args.test_to, "Handshake agent: scheduled-send test",
                                   f"If you got this at about {t:%H:%M}, the Google script works.", None)
        test_row = [(d["draft_id"], iso(t))]
        print(f"  test email to {args.test_to}: due at {t:%H:%M:%S}")
        changed = True

    if not args.dry_run:
        conn.commit()
    if changed or args.dry_run or not SCHEDULE_ID_FILE.exists():
        rows = [(r["draft_id"], r["send_at"]) for r in
                conn.execute("SELECT draft_id, send_at FROM outreach WHERE status='scheduled' ORDER BY send_at")]
        write_schedule(rows + test_row, args.dry_run)
        print(f"Schedule: {len(rows) + len(test_row)} email(s) waiting for Google to send")
    if notes and not args.dry_run:
        db.log_run(conn, "outreach", "ok", "; ".join(notes))


if __name__ == "__main__":
    sys.exit(main())
