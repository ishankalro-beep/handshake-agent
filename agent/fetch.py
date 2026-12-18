"""
fetch.py: open each NEW job's page and read its details.

WHAT WE LEARNED FROM THE SNAPSHOTS (snapshots/10-12_jobs_*.png)
A job page's main column reads, top to bottom:
    <Company> / <Industry> / <Title> / "Posted ... ∙ Apply by <deadline>"
    At a glance             → pay, onsite/remote + location, full/part-time, dates, work authorization
    Job description         → cut off with "...More" (we click More to expand it)
    What they're looking for→ e.g. "Graduates by May 2028 / Junior / Senior"  (= eligibility!)
    Message the hiring team → recruiter name + title (sometimes)
    About the employer ...
Rather than depend on Handshake's internal code names (which change often), we read the
visible text and split it at those headings.

SAFETY
- Only click: the "More" button that expands the description. Never Save / Apply / Message.
- Same stop rules as browse.py (STOP file, login page, CAPTCHA); random pause between jobs.

Run:  .venv\\Scripts\\python.exe -m agent.fetch            (up to max_page_views_per_run jobs)
      .venv\\Scripts\\python.exe -m agent.fetch --limit 5  (test)
"""
import argparse
import random
import re
import sys

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from agent import db
from agent.browse import StopRun, check_safe, load_profile
from agent.login import PROFILE_DIR

# Section headings, in page order. Text between two headings = that section.
HEADINGS = ["At a glance", "Job description", "What they're looking for",
            "What this job offers", "About the employer", "Similar Jobs"]
CLOSED_WORDS = ("no longer accepting applications", "this job has expired", "job is closed")

# JS: the main column = the nearest ancestor of the job title (h1) that also contains "About the employer".
MAIN_TEXT_JS = """() => { let e = document.querySelector('h1');
    while (e && !/About the employer/.test(e.innerText)) e = e.parentElement;
    return e ? e.innerText : document.body.innerText; }"""


def section(text: str, name: str) -> str:
    """Return the text between heading `name` and the next known heading."""
    start = text.find("\n" + name + "\n")
    if start == -1:
        return ""
    start += len(name) + 2
    ends = [text.find("\n" + h + "\n", start) for h in HEADINGS if h != name]
    ends = [e for e in ends if e != -1]
    return text[start:min(ends) if ends else len(text)].strip()


def clean_description(desc: str) -> str:
    """Drop button labels that sit inside the description block."""
    lines = [l for l in desc.splitlines() if l.strip() not in ("Save", "Apply", "...More", "More", "Less", "Show less")]
    return "\n".join(lines).strip()


def parse_job_page(text: str, title: str) -> dict:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    info = {"title": title, "company": lines[0] if lines else None,
            "industry": lines[1] if len(lines) > 1 and lines[1] != title else None}

    m = re.search(r"Apply by ([^\n]+)", text)
    info["deadline"] = m.group(1).strip() if m else None

    info["glance"] = section(text, "At a glance")
    info["description"] = clean_description(section(text, "Job description"))

    # "What they're looking for" also contains the recruiter block; split it off.
    looking = section(text, "What they're looking for")
    rec_split = re.split(r"\n(?:Ask \w+\n)?Message the hiring team[^\n]*\n", "\n" + looking)
    info["requirements"] = "\n".join(
        l for l in rec_split[0].splitlines()
        if l.strip() and l.strip() not in ("Matching is based on your profile.", "Update profile.")
    ).strip()

    info["recruiter_name"] = info["recruiter_title"] = None
    if len(rec_split) > 1:
        rec_lines = [l.strip() for l in rec_split[1].splitlines() if l.strip() and l.strip() != "Message"]
        # Initials avatars (e.g. "ZL") show up as their own line; skip short all-caps lines.
        rec_lines = [l for l in rec_lines if not re.fullmatch(r"[A-Z]{1,3}", l)]
        if rec_lines:
            info["recruiter_name"] = rec_lines[0]
            info["recruiter_title"] = rec_lines[1] if len(rec_lines) > 1 else None
    return info


def fetch_one(page, job_id: str) -> dict:
    page.goto(f"https://app.joinhandshake.com/jobs/{job_id}", wait_until="domcontentloaded")
    page.wait_for_selector("h1", timeout=15000)
    page.wait_for_timeout(2000)
    check_safe(page)

    # Expand the description. Its button reads "...More" on screen, but its accessible label
    # (what Playwright matches) is "Show more (What does a <title> do at <company>?)".
    more = page.get_by_role("button", name=re.compile(r"^Show more \(What does")).first
    try:
        if more.is_visible():
            more.click()
            page.wait_for_timeout(800)
    except PWTimeout:
        pass

    text = page.evaluate(MAIN_TEXT_JS)
    title = page.inner_text("h1").strip()
    info = parse_job_page(text, title)
    lowered = text.lower()
    info["closed"] = any(w in lowered for w in CLOSED_WORDS)
    # An "Applied" label near the top means you've already applied to this job.
    info["already_applied"] = bool(re.search(r"\nApplied\n", text[:600]))
    info["apply_type"] = apply_type(page)
    return info


def apply_type(page) -> str | None:
    """'external' if the job's Apply button says "Apply externally" (company site), 'handshake' if the
    application happens on Handshake ("Quick apply" / "Apply"), None if there's no Apply button."""
    btn = page.locator('[data-apply-flow-focus^="apply:"]')
    try:
        label = " ".join(btn.first.inner_text(timeout=3000).split()).lower() if btn.count() else ""
    except PWTimeout:
        label = ""
    if "externally" in label:
        return "external"
    return "handshake" if "apply" in label else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, help="max jobs this run (default: max_page_views_per_run)")
    args = ap.parse_args()

    prof = load_profile()
    limit = args.limit or prof["limits"]["max_page_views_per_run"]
    lo, hi = prof["discovery"]["page_delay_seconds"]

    conn = db.connect()
    # Rotate across searches (finance, data, ML, ...) so a limited run gets a mix, not just one search.
    pending = db.jobs_with_status(conn, "new")
    by_source: dict[str, list] = {}
    for j in pending:
        by_source.setdefault(j["source"] or "", []).append(j)
    todo = []
    while len(todo) < limit and any(by_source.values()):
        for src in list(by_source):
            if by_source[src] and len(todo) < limit:
                todo.append(by_source[src].pop(0))
    print(f"{len(todo)} job(s) to fetch")

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, no_viewport=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        done = failed = 0
        try:
            for job in todo:
                jid = job["id"]
                try:
                    info = fetch_one(page, jid)
                except StopRun:
                    raise
                except Exception as e:  # one bad page shouldn't stop the run
                    db.set_status(conn, jid, "failed", f"fetch: {str(e).splitlines()[0][:150]}")
                    print(f"  {jid}: FAILED ({str(e).splitlines()[0][:80]})")
                    failed += 1
                    continue
                done += 1

                conn.execute(
                    """UPDATE jobs SET title=?, company=?, industry=?, deadline=?, glance=?,
                       description=?, requirements=?, recruiter_name=?, recruiter_title=?, apply_type=? WHERE id=?""",
                    (info["title"], info["company"], info["industry"], info["deadline"], info["glance"],
                     info["description"], info["requirements"], info["recruiter_name"],
                     info["recruiter_title"], info["apply_type"], jid),
                )
                conn.commit()
                if info["closed"]:
                    db.set_status(conn, jid, "skipped", "posting closed")
                elif info["already_applied"]:
                    db.set_status(conn, jid, "skipped", "you already applied")
                else:
                    db.set_status(conn, jid, "fetched")
                rec = f" | recruiter: {info['recruiter_name']}" if info["recruiter_name"] else ""
                print(f"  {jid}: {info['company']} | {info['title']} | {len(info['description'])} chars{rec}")
                page.wait_for_timeout(random.uniform(lo, hi) * 1000)
        except StopRun as e:
            print(f"\nSTOPPED: {e}")
            db.log_run(conn, "fetch", "stopped", f"{e} (after reading {done} jobs)")
            sys.exit(1)
        except Exception as e:
            db.log_run(conn, "fetch", "error", str(e).splitlines()[0][:200])
            raise
        finally:
            ctx.close()

    db.log_run(conn, "fetch", "error" if failed and not done else "ok",
               f"Read {done} job page(s)" + (f", {failed} failed" if failed else ""))
    print(f"\nDone. Totals: {db.status_counts(conn)}")


if __name__ == "__main__":
    main()
