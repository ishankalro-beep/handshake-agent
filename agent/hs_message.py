"""
hs_message.py: send ONE Handshake message you approved, to the hiring contact on a job posting.

Meant for a one-off message (you can start it from a one-time Windows task).

Safety:
  - sends only the text in the given file, to the "Message" button of the hiring team on that job
  - never sends twice: a .sent marker is written next to the message file after a send
  - checks the typed text matches the file before clicking Send; aborts otherwise
  - screenshots before and after go to logs/

Run:  .venv\\Scripts\\python.exe -m agent.hs_message <job_id> <message.txt> [--dry-run] [--agree]
      --dry-run  do everything except click Send
      --agree    allowed to click Handshake's one-time "I agree" messaging terms
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

from agent.login import PROFILE_DIR, ROOT

LOGS = ROOT / "logs"


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with open(LOGS / f"hs-message-{datetime.now():%Y-%m-%d}.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def norm(s: str) -> str:
    return " ".join(s.split())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("job_id")
    ap.add_argument("message_file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--agree", action="store_true")
    ap.add_argument("--ignore-lock", action="store_true", help="don't wait for .run.lock (testing)")
    a = ap.parse_args()

    msg_path = Path(a.message_file)
    marker = msg_path.with_suffix(".sent")
    if marker.exists():
        log(f"Already sent ({marker.read_text().strip()}); doing nothing.")
        return 0
    text = msg_path.read_text(encoding="utf-8").strip()
    paragraphs = text.split("\n\n")

    # The agent's runs use the same browser profile; wait (up to 30 min) if one is going.
    lock = ROOT / ".run.lock"
    for _ in range(0 if a.ignore_lock else 30):
        if not (lock.exists() and time.time() - lock.stat().st_mtime < 6 * 3600):
            break
        log("Agent run in progress (.run.lock); waiting 1 minute.")
        time.sleep(60)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, no_viewport=True)
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            pg.goto(f"https://app.joinhandshake.com/jobs/{a.job_id}", wait_until="domcontentloaded")
            pg.wait_for_timeout(7000)
            if "login" in pg.url:
                log("NOT SENT: Handshake session expired (login page). Run agent.login, then send by hand.")
                return 2
            pg.get_by_role("button", name="Message", exact=True).click()
            pg.wait_for_timeout(3000)

            agree = pg.get_by_role("button", name="I agree")
            if agree.count() and agree.first.is_visible():
                if not a.agree:
                    log("NOT SENT: Handshake's messaging terms need 'I agree' and --agree wasn't given.")
                    return 3
                agree.first.click()
                log("Clicked 'I agree' on Handshake's messaging terms.")
                pg.wait_for_timeout(3000)

            editor = pg.locator("[contenteditable=true][aria-label*='Rich Text Editor']").last
            editor.wait_for(state="visible", timeout=15000)
            editor.click()
            pg.keyboard.press("Control+A")
            pg.keyboard.press("Delete")
            for i, para in enumerate(paragraphs):
                lines = para.split("\n")
                for j, ln in enumerate(lines):
                    pg.keyboard.insert_text(ln)
                    if j < len(lines) - 1:
                        pg.keyboard.press("Shift+Enter")
                if i < len(paragraphs) - 1:
                    pg.keyboard.press("Enter")
            pg.wait_for_timeout(1500)

            typed = editor.inner_text()
            pg.screenshot(path=str(LOGS / f"hs-message-{stamp}-before.png"))
            if norm(typed) != norm(text):
                log(f"NOT SENT: editor text doesn't match the approved text.\nEDITOR: {typed!r}")
                return 4
            log("Typed text matches the approved message.")

            if a.dry_run:
                log("Dry run: stopping before Send.")
                return 0

            pg.get_by_role("button", name="Send", exact=True).last.click()
            pg.wait_for_timeout(6000)
            pg.screenshot(path=str(LOGS / f"hs-message-{stamp}-after.png"))
            body = norm(pg.inner_text("body"))
            if norm(paragraphs[1])[:60] in body:
                marker.write_text(datetime.now().isoformat())
                log("SENT: message appears in the conversation.")
                return 0
            marker.write_text(datetime.now().isoformat() + " (clicked Send; not confirmed on page)")
            log("Clicked Send but couldn't see the message on the page; check the Handshake inbox. "
                "Marked as sent so it won't go twice.")
            return 5
        except Exception as e:
            try:
                pg.screenshot(path=str(LOGS / f"hs-message-{stamp}-error.png"))
            except Exception:
                pass
            log(f"NOT SENT: error: {e}")
            return 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
