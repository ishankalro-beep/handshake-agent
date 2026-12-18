"""
run.py: the conductor. Windows Task Scheduler runs this at 14, 17, 20 and 23 (2, 5, 8, 11 PM).

One run = these steps, in order, each as its own process (python -m agent.<step>):
    1. browse  find new postings on Handshake (only on the FIRST run of each day)
    2. fetch   read up to max_page_views_per_run new job pages
    3. score   eligibility rules + Claude scoring → good fits land in your dashboard queue
    4. prepare for jobs YOU approved: tailored resume + cover letter PDFs, recruiter-email research,
               and a Gmail DRAFT (never sent automatically) → job moves to 'Ready to send'
    5. submit  apply on Handshake to 'ready' jobs (rehearse mode fills the form but never submits)

If a step stops for safety (STOP file, login prompt, CAPTCHA), the later steps are skipped
and the reason shows on the dashboard's Overview → Agent activity.

Run by hand:  .venv\\Scripts\\python.exe -m agent.run            (normal run)
              .venv\\Scripts\\python.exe -m agent.run --browse   (force the browse step)
"""
import argparse
import subprocess
import sys
from datetime import datetime

from agent import db
from agent.browse import load_profile
from agent.login import ROOT

PY = str(ROOT / ".venv" / "Scripts" / "python.exe")


def browsed_today(conn) -> bool:
    return conn.execute(
        "SELECT COUNT(*) FROM runs WHERE script='browse' AND status='ok' AND date(at) = date('now','localtime')"
    ).fetchone()[0] > 0


def step(name: str, *args: str) -> bool:
    """Run one step. Returns False if it stopped or failed (so later steps are skipped)."""
    print(f"\n=== {name} {' '.join(args)}  ({datetime.now():%H:%M:%S})", flush=True)
    r = subprocess.run([PY, "-u", "-m", f"agent.{name}", *args], cwd=ROOT)
    return r.returncode == 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--browse", action="store_true", help="run the browse step even if it already ran today")
    args = ap.parse_args()

    prof = load_profile()
    conn = db.connect()

    if (ROOT / "STOP").exists():
        db.log_run(conn, "run", "stopped", "STOP file present; nothing done")
        print("STOP file present; exiting.")
        return
    start, end = prof["limits"]["active_hours"]
    if not (start <= datetime.now().hour < end):
        print(f"Outside active hours ({start}:00-{end}:00); exiting.")
        return

    # LOCK: only one run at a time (two runs can't share the logged-in browser profile).
    lock = ROOT / ".run.lock"
    if lock.exists() and (datetime.now().timestamp() - lock.stat().st_mtime) < 6 * 3600:  # deep browse can take ~4 h
        db.log_run(conn, "run", "stopped", "Skipped: the previous run was still going")
        print("Another run is in progress; exiting.")
        return
    lock.write_text(str(datetime.now()))
    try:
        # 1) Morning-critical work FIRST, so drafts/applications are ready by ~8:15 even though
        #    the day's first browse can take hours: prepare what you approved, then apply.
        step("prepare")
        step("submit")     # applies to 'ready' jobs; config submit.mode = rehearse (never clicks Submit) or live
        step("schedule_send")   # approved emails of submitted jobs → Google sends them next weekday 9:00-9:30
        # 2) Discovery: find, read and score new postings.
        if args.browse or not browsed_today(conn):
            if not step("browse"):
                print("browse stopped; skipping the rest of this run.")
                return
        if not step("fetch"):
            print("fetch stopped; skipping scoring this run.")
            return
        step("score")
        # 3) Anything approved meanwhile (incl. auto-approved 80+ from this run's scoring).
        step("prepare")
        step("submit")
        step("schedule_send")
        print("\nRun complete.")
    finally:
        lock.unlink(missing_ok=True)
        step("report")     # emails you the day's summary once a run finishes after 10 PM (or catches up a missed day)


if __name__ == "__main__":
    sys.exit(main())
