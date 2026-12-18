"""
db.py: the database every other script shares.

KEY IDEA: the `status` column is the backbone of the whole agent.
Each script picks up jobs in one status, does its work, and moves them to the next:

    new → fetched → scored → ready → approved → submitted
                       ↘ skipped       ↘ flagged / failed / external

Because progress is saved here (not in memory), the agent can stop at any time
and the next run continues exactly where it left off.
"""
import sqlite3
from datetime import datetime
from pathlib import Path

# The project root is one folder above this file (handshake-agent/).
ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "jobs.db"

# "CREATE TABLE IF NOT EXISTS" means this is safe to run every time:
# the first run creates the tables, and later runs do nothing.
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,   -- Handshake's job id; PRIMARY KEY = no duplicates allowed
    url             TEXT NOT NULL,
    source          TEXT,               -- which search found it (finance, recommended, ...)
    card_text       TEXT,               -- the short card from the results list (company, title, pay, type)
    title           TEXT,
    company         TEXT,
    track           TEXT,               -- 'finance' or 'tech'
    description     TEXT,
    apply_type      TEXT,               -- 'handshake' (apply on-site) or 'external' (Workday, etc.)
    external_url    TEXT,
    score           INTEGER,            -- 0-100 fit score from Claude
    reasons         TEXT,               -- Claude's reasoning, stored as JSON text
    status          TEXT NOT NULL DEFAULT 'new',
    status_note     TEXT,               -- why it's flagged/failed, shown in the dashboard
    user_decision   TEXT,               -- 'approved' | 'skipped': YOUR call, compared to score later
    decided_at      TEXT,
    materials_path  TEXT,               -- folder with tailored resume, cover letter, screenshots
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    submitted_at    TEXT
);

-- One recruiter email per job. Linked to jobs by job_id.
CREATE TABLE IF NOT EXISTS outreach (
    job_id            TEXT PRIMARY KEY REFERENCES jobs(id),
    recruiter_name    TEXT,
    recruiter_email   TEXT,
    email_source      TEXT,             -- 'posting' (listed on the job) or 'manual' (you typed it)
    subject           TEXT,
    body              TEXT,
    status            TEXT NOT NULL DEFAULT 'drafted',
        -- drafted | approved | sent | replied | no_contact | bounced | declined
    sent_at           TEXT,
    followup_sent_at  TEXT,
    gmail_thread_id   TEXT              -- lets us detect replies in the same Gmail thread
);

-- Activity log: one row per script run, shown on the dashboard's Overview page.
CREATE TABLE IF NOT EXISTS runs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    script   TEXT NOT NULL,              -- browse | fetch | score | submit | ...
    status   TEXT NOT NULL,              -- ok | stopped | error
    summary  TEXT,                       -- e.g. "Saw 125 listings, 104 new"
    at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Remembers which alert emails we've already processed, so we never re-read them.
CREATE TABLE IF NOT EXISTS seen_emails (
    gmail_id TEXT PRIMARY KEY
);
"""


def connect() -> sqlite3.Connection:
    """Open the database (creating it if needed) and make sure the tables exist."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # lets us read columns by name: row["title"]
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# New columns added after the database was first created. "CREATE TABLE IF NOT EXISTS" won't
# change an existing table, so this adds any missing columns without touching the data.
_ADDED_COLUMNS = {
    "jobs": {"source": "TEXT", "card_text": "TEXT", "user_decision": "TEXT", "decided_at": "TEXT",
             # filled by fetch.py from the job page:
             "industry": "TEXT", "deadline": "TEXT", "glance": "TEXT", "requirements": "TEXT",
             "recruiter_name": "TEXT", "recruiter_title": "TEXT",
             # filled by prepare.py after you approve:
             "changes": "TEXT",
             "status_at": "TEXT"},     # local time of the last status change (set by a trigger; daily report)
    "outreach": {"contact_title": "TEXT", "source_url": "TEXT", "confidence": "TEXT",
                 "research_notes": "TEXT", "draft_id": "TEXT", "draft_url": "TEXT",
                 "attached": "INTEGER",        # 1 = resume PDF attached to the Gmail draft
                 "send_at": "TEXT"},           # when the Google script will send it (status scheduled)
}


def _migrate(conn) -> None:
    for table, cols in _ADDED_COLUMNS.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    # Record when each job's status changes, whatever code changes it (used by the daily report).
    conn.execute("""CREATE TRIGGER IF NOT EXISTS jobs_status_at AFTER UPDATE OF status ON jobs
                    WHEN OLD.status IS NOT NEW.status
                    BEGIN UPDATE jobs SET status_at = datetime('now','localtime') WHERE id = NEW.id; END""")
    conn.commit()


def add_job(conn, job_id: str, url: str, source: str | None = None,
            card_text: str | None = None) -> bool:
    """
    Insert a job if we haven't seen it before.
    'INSERT OR IGNORE' + the PRIMARY KEY means duplicates are silently skipped,
    so the same job showing up in two searches (or two days in a row) is handled for free.
    Returns True only if the job was actually new.
    """
    # The "?" placeholders let sqlite insert the values safely. Never build SQL with f-strings.
    cur = conn.execute(
        "INSERT OR IGNORE INTO jobs (id, url, source, card_text) VALUES (?, ?, ?, ?)",
        (job_id, url, source, card_text),
    )
    conn.commit()
    return cur.rowcount == 1


def set_status(conn, job_id: str, status: str, note: str | None = None) -> None:
    """Move a job to a new stage of the pipeline, with an optional explanation."""
    conn.execute(
        "UPDATE jobs SET status = ?, status_note = ? WHERE id = ?",
        (status, note, job_id),
    )
    conn.commit()


def deadline_key(job) -> datetime:
    """Sort key: soonest application deadline first ("December 17, 2026 at 4:59 PM"); no deadline = last."""
    from datetime import datetime as _dt
    try:
        return _dt.strptime((job["deadline"] or "").strip(), "%B %d, %Y at %I:%M %p")
    except ValueError:
        return _dt.max


def jobs_by_deadline(conn, status: str) -> list[sqlite3.Row]:
    """Like jobs_with_status, but soonest deadline first, so nothing expires while waiting in line."""
    return sorted(jobs_with_status(conn, status), key=deadline_key)


def jobs_with_status(conn, status: str) -> list[sqlite3.Row]:
    """Each script calls this to get its to-do list, oldest first."""
    return conn.execute(
        "SELECT * FROM jobs WHERE status = ? ORDER BY created_at", (status,)
    ).fetchall()


def log_run(conn, script: str, status: str, summary: str) -> None:
    """Record one script run in the activity log (shown on the dashboard)."""
    conn.execute("INSERT INTO runs (script, status, summary) VALUES (?, ?, ?)", (script, status, summary))
    conn.commit()


def status_counts(conn) -> dict[str, int]:
    """Quick overview: how many jobs are at each stage."""
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


if __name__ == "__main__":
    # Running "python -m agent.db" prints a summary. Handy for checking on the agent.
    c = connect()
    print(f"Database: {DB_PATH}")
    print("Jobs by status:", status_counts(c) or "(empty)")
