"""
submit.py: apply on Handshake to jobs YOU approved and that prepare.py has finished ('ready').

FLOW (for each 'ready' job, oldest first, up to limits.max_submissions_per_day)
  1. Open the job page. Stop the whole run on STOP file / login page / CAPTCHA (same as browse.py).
  2. Already shows "Applied"?        → status 'submitted' (note: applied before), nothing clicked.
  3. Click the Apply button (data-apply-flow-focus="apply:<id>").
       - It opens another site / tab  → status 'external' + the link. You apply there yourself.
       - It opens Handshake's form     → continue.
  4. Read the form: every file upload, every question, every required field.
       - Upload our tailored PDFs to the resume / cover letter slots.
       - Anything else required (transcript, writing sample, questions we can't answer from
         config/answers.yaml) → status 'flagged' with the list. NEVER guesses, never submits a half form.
  5. Screenshot the filled form to materials/<id>/apply_form.png (+ .html).
  6. Mode (config: submit.mode):
       rehearse → close the form WITHOUT submitting. Status stays 'ready'. (the default)
       live     → click Submit, wait for Handshake's confirmation, screenshot it,
                  status 'submitted' + submitted_at. No confirmation seen → 'flagged', never retried blindly.

Run:  .venv\\Scripts\\python.exe -m agent.submit                     (mode from config)
      .venv\\Scripts\\python.exe -m agent.submit --rehearse --job ID (fill the form for one job, don't submit)
      .venv\\Scripts\\python.exe -m agent.submit --live --job ID     (really submit one job)
"""
import argparse
import random
import re
import sys
from pathlib import Path

import yaml
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from agent import db
from agent.browse import StopRun, check_safe, cover_filename, load_profile, resume_filename
from agent.login import PROFILE_DIR, ROOT

JOB_URL = "https://app.joinhandshake.com/jobs/{id}"
# Handshake keeps other hidden dialogs on the page (e.g. "Tailor your resume"), so target the apply form itself.
FORM = '[data-hook="apply-modal-content"]'
SUBMIT_WORDS = re.compile(r"^\s*(submit( application)?|apply|send application)\s*$", re.I)
CONFIRM_WORDS = ("application submitted", "you applied", "successfully applied",
                 "your application has been submitted", "applied on")

# JS: describe every input in the form with the text of the block it sits in,
# so we can tell "Resume" from "Cover letter" from "Transcript" without Handshake's class names.
DESCRIBE_JS = """(form) => {
  const out = [];
  const blockText = (el) => { let b = el;
    for (let i = 0; i < 6 && b.parentElement && b.parentElement !== form; i++) {
      b = b.parentElement; if ((b.innerText || '').trim().length > 15) break; }
    return (b.innerText || '').trim().slice(0, 200); };
  form.querySelectorAll('input, textarea, select').forEach((el, i) => {
    if (el.type === 'hidden') return;
    el.setAttribute('data-agent-field', i);
    out.push({ i, tag: el.tagName.toLowerCase(), type: el.type || '', name: el.name || '',
      label: (el.labels && el.labels[0] ? el.labels[0].innerText : el.getAttribute('aria-label') || '').trim(),
      block: blockText(el), required: el.required || el.getAttribute('aria-required') === 'true',
      value: el.type === 'file' ? '' : (el.value || ''), checked: !!el.checked,
      doc: !!el.closest('fieldset[aria-labelledby^="apply-modal-document-heading"]') });
  });
  return out; }"""


def kind_of(field: dict) -> str:
    """Which document a file input wants: resume | cover | other."""
    t = (field["label"] + " " + field["block"] + " " + field["name"]).lower()
    if "cover" in t:
        return "cover"
    if "resume" in t or "résumé" in t or re.search(r"\bcv\b", t):
        return "resume"
    return "other"


def submitted_today(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE status='submitted' "
                        "AND date(submitted_at, 'localtime') = date('now','localtime')").fetchone()[0]


def snap(page, folder: Path, name: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(folder / f"{name}.png"), full_page=True)
    (folder / f"{name}.html").write_text(page.content(), encoding="utf-8")


def find_answer(question: str, answers: dict) -> str | None:
    """Look a form question up in config/answers.yaml (keys matched as lowercase substrings)."""
    q = question.lower()
    for key, val in (answers or {}).items():
        phrase = re.escape(str(key).lower().replace("_", " "))
        if isinstance(val, (str, int, float, bool)) and re.search(rf"\b{phrase}\b", q):
            return str(val)
    return None


DOC_SECTIONS = 'fieldset[aria-labelledby^="apply-modal-document-heading"]'


def fill_documents(page, form, resume: Path, cover: Path) -> tuple[list[str], list[str]]:
    """Handshake's form has one <fieldset> per document, headed e.g. "Attach your resume",
    "Attach a cover letter", "Attach other required documents". Each shows either the file
    already attached (a green card with an X) or "Search your documents / Upload new".
    Resume / cover letter: remove whatever is pre-attached, upload OUR tailored PDF, and confirm
    its name shows. Any other required section that's empty → a problem (with the employer's
    instructions), never guessed."""
    did, problems = [], []
    for fs in form.locator(DOC_SECTIONS).all():
        heading = fs.locator("h4").first.inner_text().strip() if fs.locator("h4").count() else ""
        h = heading.lower()
        ours = resume if "resume" in h or re.search(r"\bcv\b", h) else cover if "cover" in h else None
        if ours is None:
            if not fs.locator('[data-status="positive"]').count():
                instr = re.search(r"Instructions from employer:\s*(.+)", fs.inner_text())
                problems.append(f"needs a document: '{heading}'" + (f" (employer says: {instr.group(1)[:150]})" if instr else ""))
            continue
        if not ours.exists():
            problems.append(f"'{heading}' wants a file we don't have ({ours.name})")
            continue
        # A file counts as attached only if it's on an attached-file CARD in this section; the
        # "Search your documents" dropdown also lists file names and must not fool the check.
        def card_names():
            return [c.inner_text().lower() for c in fs.locator('[role="status"][data-status]').all()]
        stem = ours.stem.lower()                      # e.g. "jane_doe_resume" (Handshake may add " (2)")
        # ALWAYS remove what Handshake pre-attached, even if the name matches: every tailored
        # resume has the same file name, so a pre-attached one may be another job's version.
        for _ in range(3):
            cards = fs.locator('[role="status"][data-status]')
            if not cards.count():
                break
            cards.first.get_by_role("button", name="Close").first.click()
            page.wait_for_timeout(1500)
        # Removing opens a "Search your documents" dropdown over the section. Never click near it
        # (a click could pick a random saved file); just take focus away so it closes.
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        page.wait_for_timeout(500)
        if True:                                      # upload THIS job's file
            inp = fs.locator('input[type="file"]').first
            if inp.count():
                inp.set_input_files(str(ours))
            else:
                with page.expect_file_chooser(timeout=8000) as fc:
                    fs.get_by_text("Upload new", exact=True).first.click()
                fc.value.set_files(str(ours))
        for _ in range(45):                           # wait until it's attached AND done converting
            names = card_names()
            if any(stem in n and not re.search(r"converting|uploading", n) for n in names):
                break
            page.wait_for_timeout(1000)
        if any(stem in n and not re.search(r"converting|uploading", n) for n in card_names()):
            did.append("resume" if ours == resume else "cover letter")
        else:
            problems.append(f"couldn't attach {ours.name} under '{heading}'")
    return did, problems


def apply_one(page, job, mode: str, answers: dict) -> tuple[str, str]:
    """Returns (new_status, note). 'ready' means: leave it as is (rehearsal)."""
    jid = job["id"]
    folder = Path(job["materials_path"] or ROOT / "materials" / jid)
    resume = folder / resume_filename()
    cover = folder / cover_filename()
    if not resume.exists():
        return "flagged", "no tailored resume PDF found; re-prepare this job"

    page.goto(JOB_URL.format(id=jid), wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(3000, 6000))
    check_safe(page)
    top = page.inner_text("body")[:1500]
    if re.search(r"\nApplied\n", top):
        return "submitted", "already applied (seen on the job page)"
    if any(w in top.lower() for w in ("no longer accepting applications", "this job has expired", "job is closed")):
        return "skipped", "job closed before we could apply"

    btn = page.locator(f'[data-apply-flow-focus="apply:{jid}"]').first
    if not btn.count():
        btn = page.get_by_role("button", name="Apply", exact=True).first
    if not btn.count():
        snap(page, folder, "apply_nobutton")
        return "flagged", "no Apply button on the job page (see apply_nobutton.png)"

    # Clicking may open a new tab (external application) or a form on the page.
    pages_before = len(page.context.pages)
    btn.click()
    page.wait_for_timeout(4000)
    if len(page.context.pages) > pages_before:
        ext = page.context.pages[-1]
        url = ext.url
        ext.close()
        return "external", f"apply on the company site: {url}"
    if "joinhandshake.com" not in page.url:
        url = page.url
        page.go_back()
        return "external", f"apply on the company site: {url}"

    try:
        page.wait_for_selector(FORM, timeout=15000)
    except PWTimeout:
        snap(page, folder, "apply_noform")
        return "flagged", "clicked Apply but no form appeared (see apply_noform.png)"
    form = page.locator(FORM).last
    snap(page, folder, "apply_form_empty")
    # Some employers use Handshake's form only to point you to their own site
    # ("Step 2: External Application"). We don't click through; you apply there yourself.
    ext_btn = form.get_by_role("button", name=re.compile(r"external application", re.I))
    if ext_btn.count():
        instr = re.search(r"Additional Instructions\s*(.+)", form.inner_text(), re.S)
        page.keyboard.press("Escape")
        note = re.sub(r"\s+", " ", instr.group(1))[:300] if instr else "see the job page"
        return "external", f"apply on the company's site (Handshake 'Step 2: External Application'). Employer says: {note}"

    did, problems = fill_documents(page, form, resume, cover)

    # Questions (text boxes etc.), outside the document sections.
    for f in form.evaluate(DESCRIBE_JS):
        el = form.locator(f'[data-agent-field="{f["i"]}"]')
        if f["doc"] or f["type"] in ("file", "radio", "checkbox", "search") or f["value"]:
            continue  # document pickers, pre-filled fields, choices we don't touch
        if f["required"]:
            ans = find_answer(f["label"] or f["block"], answers)
            if ans is None:
                problems.append(f"question: {(f['label'] or f['block'])[:80]!r}")
            else:
                el.fill(ans); did.append("answered: " + (f["label"] or f["block"])[:40])

    # Uploads show "Converting..." / "Uploading..." for a while; Submit before that finishes is risky.
    for _ in range(30):
        if not re.search(r"converting|uploading|processing", form.inner_text(), re.I):
            break
        page.wait_for_timeout(2000)
    else:
        problems.append("upload still converting after 60 s")
    snap(page, folder, "apply_form")
    if "resume" not in did and not any("resume" in x for x in problems):
        problems.append("no tailored resume attached (the form had no resume section we recognised)")
    if problems:
        page.keyboard.press("Escape")
        return "flagged", "can't finish the form by itself: " + "; ".join(problems)[:400]

    submit = form.get_by_role("button", name=SUBMIT_WORDS).last
    if not submit.count():
        page.keyboard.press("Escape")
        return "flagged", "form filled but no Submit button found (see apply_form.png)"
    if submit.is_disabled():
        page.keyboard.press("Escape")
        return "flagged", "Submit is greyed out; something required is missing (see apply_form.png)"

    if mode != "live":
        page.keyboard.press("Escape")
        return "ready", f"rehearsal OK ({', '.join(did) or 'nothing to upload'}); see apply_form.png"

    submit.click()
    page.wait_for_timeout(6000)
    snap(page, folder, "apply_done")
    body = page.inner_text("body").lower()
    if any(w in body for w in CONFIRM_WORDS) or not page.locator(FORM).count():
        return "submitted", f"submitted on Handshake ({', '.join(did)})"
    return "flagged", "clicked Submit but saw no confirmation; check Handshake before retrying (apply_done.png)"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", help="this one job id (any status)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--rehearse", action="store_true", help="fill the form but never click Submit")
    g.add_argument("--live", action="store_true", help="really submit")
    args = ap.parse_args()

    prof = load_profile()
    mode = "live" if args.live else "rehearse" if args.rehearse else prof.get("submit", {}).get("mode", "rehearse")
    answers = yaml.safe_load((ROOT / "config" / "answers.yaml").read_text(encoding="utf-8")) or {}
    conn = db.connect()

    if args.job:
        todo = conn.execute("SELECT * FROM jobs WHERE id = ?", (args.job,)).fetchall()
    else:
        left = prof["limits"]["max_submissions_per_day"] - submitted_today(conn)
        if left <= 0:
            print("Daily submission limit reached; nothing to do.")
            return
        todo = db.jobs_by_deadline(conn, "ready")
        if mode != "live":   # don't re-rehearse jobs that already passed (each rehearsal uploads files to Handshake)
            todo = [j for j in todo if not (j["status_note"] or "").startswith("rehearsal OK")]
        todo = todo[:left]
    print(f"{len(todo)} job(s) to apply to  (mode: {mode})")
    if not todo:
        return

    counts: dict[str, int] = {}
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, no_viewport=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for job in todo:
                print(f"\n{job['company']} | {job['title']}")
                try:
                    status, note = apply_one(page, job, mode, answers)
                except StopRun:
                    raise
                except Exception as e:
                    status, note = "flagged", f"submit error: {str(e).splitlines()[0][:200]}"
                if status == "external" and job["score"] is None:
                    # approved by the rules (no fit score): you only want Handshake applications
                    status, note = "skipped", "external application (company site): " + note
                print(f"  → {status}: {note}")
                counts[status] = counts.get(status, 0) + 1
                db.set_status(conn, job["id"], status, note)
                if status == "submitted":
                    conn.execute("UPDATE jobs SET submitted_at = datetime('now') WHERE id = ?", (job["id"],))
                    conn.commit()
                if note.startswith("external application") or status == "external":
                    url = re.search(r"https?://\S+", note)
                    conn.execute("UPDATE jobs SET apply_type='external', external_url=? WHERE id = ?",
                                 (url.group(0) if url else None, job["id"]))
                    conn.commit()
                page.wait_for_timeout(random.uniform(20000, 30000))   # 20-30 s between applications
        except StopRun as e:
            db.log_run(conn, "submit", "stopped", str(e))
            print(f"STOPPED: {e}")
            sys.exit(1)
        finally:
            ctx.close()
    db.log_run(conn, "submit", "ok", f"[{mode}] " + ", ".join(f"{n} {s}" for s, n in counts.items()))


if __name__ == "__main__":
    sys.exit(main())
