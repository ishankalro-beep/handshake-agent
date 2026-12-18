"""
login.py: log the agent's browser into Handshake once, and snapshot pages for development.

HOW IT WORKS
1. Opens Playwright's Chromium with a *persistent profile* (the browser-profile/ folder).
   Like your normal browser, it remembers cookies, so after you log in once, future
   runs (browse.py, submit.py) are already logged in. Your password is never seen
   or stored by this code: you type it into your school's login page yourself.
2. Waits while YOU log in and click around. This script never clicks or types anything.
3. Every time you land on a new Handshake page, it saves a snapshot to snapshots/:
     <n>_<page>.png   screenshot
     <n>_<page>.html  full page HTML (to find the right elements)
     <n>_<page>.txt   short summary: URL, job links found, button labels
   School SSO / Duo login pages are never saved.
4. Exits when you close the window (or after 20 minutes).

Run:  .venv\\Scripts\\python.exe -m agent.login
"""
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright, Error as PlaywrightError

ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = ROOT / "browser-profile"
SNAP_DIR = ROOT / "snapshots"
START_URL = "https://app.joinhandshake.com/login"
MAX_MINUTES = 20

JOB_LINK = re.compile(r"/(?:jobs|job-search|stu/postings)/(\d+)")


def is_handshake_page(url: str) -> bool:
    """True for logged-in Handshake pages (not the login page, not school SSO / Duo)."""
    p = urlparse(url)
    return p.hostname is not None and p.hostname.endswith("joinhandshake.com") \
        and not p.path.startswith("/login")


def slug(url: str) -> str:
    """Turn a URL path into a safe short filename, e.g. /stu/postings -> stu_postings."""
    path = urlparse(url).path.strip("/") or "home"
    return re.sub(r"[^a-zA-Z0-9]+", "_", path)[:60]


def snapshot(page, n: int) -> None:
    """Save screenshot + HTML + a readable summary of the current page."""
    base = SNAP_DIR / f"{n:02d}_{slug(page.url)}"
    page.screenshot(path=f"{base}.png", full_page=True)
    base.with_suffix(".html").write_text(page.content(), encoding="utf-8")

    # Summary: things browse.py will need to find (job links, buttons, pagination).
    links = page.eval_on_selector_all(
        "a[href]", "els => els.map(e => [e.getAttribute('href'), e.innerText.trim().slice(0, 80)])"
    )
    job_links = [(h, t) for h, t in links if h and JOB_LINK.search(h)]
    buttons = page.eval_on_selector_all(
        "button, [role=button]",
        "els => els.map(e => (e.getAttribute('aria-label') || e.innerText || '').trim().slice(0, 60))",
    )
    lines = [
        f"URL: {page.url}",
        f"TITLE: {page.title()}",
        f"\nJOB LINKS ({len(job_links)}):",
        *[f"  {h}  |  {t}" for h, t in job_links[:40]],
        f"\nBUTTONS ({len(buttons)}):",
        *[f"  {b}" for b in dict.fromkeys(buttons) if b][:60],
    ]
    base.with_suffix(".txt").write_text("\n".join(lines), encoding="utf-8")
    print(f"  saved snapshot {base.name}  ({len(job_links)} job links)")


def main() -> None:
    SNAP_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,      # visible window, so you can log in and watch
            no_viewport=True,    # use the normal window size
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(START_URL)

        print("Browser open. Log in with your school account.")
        print("Then visit: Jobs -> your saved searches -> one search's results -> one job posting.")
        print("Close the browser window when you're done.\n")

        seen_urls: set[str] = set()
        n = 0
        logged_in_announced = False
        deadline = time.time() + MAX_MINUTES * 60

        while time.time() < deadline:
            if not context.pages:          # you closed the window
                break
            page = context.pages[-1]       # the most recently opened tab
            try:
                page.wait_for_timeout(2000)  # check every 2 seconds
                url = page.url
                if is_handshake_page(url):
                    if not logged_in_announced:
                        print("Logged in to Handshake. The session is saved for future runs.")
                        logged_in_announced = True
                    key = url.split("#")[0]
                    if key not in seen_urls:
                        # NOTE: don't wait for "networkidle". Handshake keeps a live connection
                        # open (notifications), so the network is never idle and the wait would
                        # time out forever. Wait for the page's HTML, then give it time to render.
                        page.wait_for_load_state("domcontentloaded", timeout=15000)
                        page.wait_for_timeout(3000)
                        if page.url.split("#")[0] != key:
                            continue  # you navigated away mid-wait; catch the new page next loop
                        n += 1
                        seen_urls.add(key)   # mark first, so a failed snapshot isn't retried forever
                        snapshot(page, n)
            except PlaywrightError as e:
                # The page closed or navigated mid-check. Print it (so failures aren't silent), keep going.
                print(f"  (skipped a check: {str(e).splitlines()[0][:100]})")
                continue

        try:
            context.close()
        except PlaywrightError:
            pass
    print(f"\nDone. {n} snapshot(s) saved in {SNAP_DIR}")


if __name__ == "__main__":
    main()
