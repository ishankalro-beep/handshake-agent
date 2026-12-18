"""
browse.py: daily discovery. Walks Handshake search results and records every job it sees.

WHAT WE LEARNED FROM THE SNAPSHOTS (snapshots/02_job_search.txt, 05_...txt)
- Search results live at  /job-search?<filters>&page=N&per_page=25
  so going to the next page = changing page=N in the URL. No button-clicking needed.
- Each result in the list is a link like  /job-search/<JOB_ID>?...
  (Links like /jobs/<id> are "similar jobs" in the side panel, so we ignore those.)

WHAT IT DOES
For each search in config/profile.yaml → open page 1, 2, 3... → collect job ids + card text →
save new ones to the database with status 'new'. Already-seen jobs are ignored (INSERT OR IGNORE).

SAFETY
- Read-only: never clicks Save / Hide / Apply.
- Random 4-10 s pause between pages; max pages per search from config.
- Stops immediately on: STOP file, login page (session expired), CAPTCHA, or no results.

Run:  .venv\\Scripts\\python.exe -m agent.browse            (full run)
      .venv\\Scripts\\python.exe -m agent.browse --pages 1  (test: 1 page per search)
"""
import argparse
import random
import re
import sys
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

import yaml
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from agent import db
from agent.login import PROFILE_DIR, ROOT

RESULT_LINK = re.compile(r"^/job-search/(\d+)")
CAPTCHA_WORDS = ("captcha", "verify you are human", "are you a robot")


class StopRun(Exception):
    """Raised when the run must stop entirely (not just this search)."""


def load_profile() -> dict:
    return yaml.safe_load((ROOT / "config" / "profile.yaml").read_text(encoding="utf-8"))


def name_stem(prof: dict | None = None) -> str:
    """'Jane Doe' -> 'Jane_Doe': the start of the PDF file names recruiters see."""
    prof = prof or load_profile()
    return re.sub(r"[^A-Za-z0-9]+", "_", prof["name"]).strip("_")


def resume_filename(prof: dict | None = None) -> str:
    return f"{name_stem(prof)}_Resume.pdf"


def cover_filename(prof: dict | None = None) -> str:
    return f"{name_stem(prof)}_Cover_Letter.pdf"


def page_url(search_url: str, page: int) -> str:
    """
    Normalize a pasted search URL and set its page number.
    e.g. /job-search/12086668?query=finance&page=1  →  /job-search?query=finance&page=3&per_page=25
    """
    u = urlparse(search_url)
    params = {k: v[-1] for k, v in parse_qs(u.query).items()}
    params["page"] = str(page)
    params.setdefault("per_page", "25")
    return urlunparse(u._replace(path="/job-search", query=urlencode(params)))


def check_safe(page) -> None:
    """Stop the whole run if something unexpected shows up."""
    if (ROOT / "STOP").exists():
        raise StopRun("STOP file found")
    if "/login" in page.url or "joinhandshake.com" not in page.url:
        raise StopRun("Handshake asked to log in again. Run: python -m agent.login")
    text = page.inner_text("body")[:5000].lower()
    if any(w in text for w in CAPTCHA_WORDS):
        raise StopRun("CAPTCHA detected; stopping (never bypassed)")


def read_results(page) -> list[tuple[str, str]]:
    """Return [(job_id, card_text), ...] for the job cards in the results list."""
    try:
        page.wait_for_selector('a[href^="/job-search/"]', timeout=15000)
    except PWTimeout:
        return []  # no results on this page = end of the search
    # For each result link, grab the text of its card (company, title, pay, type, location).
    items = page.eval_on_selector_all(
        'a[href^="/job-search/"]',
        """els => els.map(e => {
             const card = e.closest('[data-hook], li') || e.parentElement;
             return [e.getAttribute('href'), (card ? card.innerText : '').trim().slice(0, 400)];
           })""",
    )
    seen, out = set(), []
    for href, text in items:
        m = RESULT_LINK.match(href or "")
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append((m.group(1), text))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, help="override max pages per search (use 1 for a test)")
    args = ap.parse_args()

    prof = load_profile()
    disc = prof["discovery"]
    searches = {k: v for k, v in (disc.get("searches") or {}).items() if v}
    max_pages = args.pages or disc["max_result_pages_per_search"]
    lo, hi = disc["page_delay_seconds"]

    conn = db.connect()
    total_seen = total_new = 0

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, no_viewport=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for name, url in searches.items():
                print(f"\n[{name}]")
                for n in range(1, max_pages + 1):
                    page.goto(page_url(url, n), wait_until="domcontentloaded")
                    page.wait_for_timeout(2500)
                    check_safe(page)
                    results = read_results(page)
                    if not results:
                        print(f"  page {n}: no results, end of search")
                        break
                    new = sum(
                        db.add_job(conn, jid, f"https://app.joinhandshake.com/jobs/{jid}", name, text)
                        for jid, text in results
                    )
                    total_seen += len(results)
                    total_new += new
                    print(f"  page {n}: {len(results)} jobs, {new} new")
                    page.wait_for_timeout(random.uniform(lo, hi) * 1000)  # human-like pause
        except StopRun as e:
            print(f"\nSTOPPED: {e}")
            db.log_run(conn, "browse", "stopped", f"{e} (after {total_new} new jobs)")
            sys.exit(1)
        except Exception as e:
            db.log_run(conn, "browse", "error", str(e).splitlines()[0][:200])
            raise
        finally:
            ctx.close()

    db.log_run(conn, "browse", "ok", f"Read {len(searches)} searches: {total_seen} listings, {total_new} new jobs")
    print(f"\nDone. Saw {total_seen} job listings, {total_new} new. Totals: {db.status_counts(conn)}")


if __name__ == "__main__":
    main()
