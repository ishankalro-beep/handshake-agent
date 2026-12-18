"""
add.py: hand the agent a job you found yourself.

Paste any Handshake job link (from /jobs/<id> or /job-search/<id>?...). The job enters the
same pipeline as discovered jobs, marked source='manual'. Manual picks are never auto-skipped
for a low score: at worst they wait in your dashboard queue.

Run:  .venv\\Scripts\\python.exe -m agent.add "https://app.joinhandshake.com/jobs/12345678" [more links...]
"""
import re
import sys

from agent import db

JOB_ID = re.compile(r"joinhandshake\.com/(?:jobs|job-search)/(\d+)")


def main() -> None:
    links = sys.argv[1:]
    if not links:
        print(__doc__)
        sys.exit(1)
    conn = db.connect()
    for link in links:
        m = JOB_ID.search(link)
        if not m:
            print(f"  not a Handshake job link: {link}")
            continue
        jid = m.group(1)
        if db.add_job(conn, jid, f"https://app.joinhandshake.com/jobs/{jid}", "manual"):
            print(f"  added job {jid}")
        else:
            # Already known (e.g. a search found it first). Mark it as your pick anyway.
            conn.execute("UPDATE jobs SET source = 'manual' WHERE id = ?", (jid,))
            conn.commit()
            print(f"  job {jid} was already in the database; marked as your pick")


if __name__ == "__main__":
    main()
