# Handshake Agent

A personal job-application assistant for [Handshake](https://joinhandshake.com). It finds
postings, filters them against your rules, tailors your resume and cover letter for each job
using Claude, applies on Handshake, and drafts short intro emails to recruiters. You review
everything on a local dashboard.

> **Use responsibly.** Automating a website may go against its terms of service. Start in
> `rehearse` mode, keep daily limits low, and review what goes out under your name.

## How it works

`agent/run.py` runs these steps in order (Windows Task Scheduler can run it a few times a day):

| Step | What it does |
|---|---|
| `browse` | Goes through your saved Handshake searches and records new postings |
| `fetch` | Reads the full job pages (capped per run) |
| `score` | Eligibility rules (class year, location, real job vs. training program), then optional Claude fit scores |
| `prepare` | For approved jobs: tailored resume and cover letter PDFs, recruiter-email research, a Gmail draft |
| `submit` | Applies on Handshake (`rehearse` fills the form without submitting; `live` submits) |

Recruiter emails always wait for your approval on the dashboard. `send.py` and the optional
Google Apps Script in `google-apps-script/` send approved ones on a schedule.

## Requirements

- Windows (the `.bat` launchers and Task Scheduler setup assume it; the Python code itself is portable)
- Python 3.12+
- [Claude Code](https://claude.com/claude-code) installed and logged in (scoring and writing run
  through `claude -p` on your Claude subscription).
- A Handshake account
- A Google account, for Gmail drafts and sending (optional, only for recruiter emails)

## Setup

```powershell
git clone <this repo>
cd handshake-agent
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\playwright install chromium
```

### 1. Add your own details

Copy each example file and fill it in. The real copies are in `.gitignore`, so they never get committed.

```powershell
copy config\profile.example.yaml      config\profile.yaml
copy config\resume.example.yaml       config\resume.yaml
copy config\answers.example.yaml      config\answers.yaml
copy config\write_prompt.example.md   config\write_prompt.md
mkdir resumes
```

- `profile.yaml`: school, class year, cities, saved Handshake searches, limits, approval settings
- `resume.yaml`: your resume as structured data. Tailoring may only reorder or reword these bullets, never invent new ones.
- `answers.yaml`: answers to common application questions. Unmatched questions get flagged, never guessed.
- `write_prompt.md`: paste one of your own cover letters and one outreach email as style examples
- `resumes/master_resume.pdf`: your resume PDF

### 2. Log in to Handshake (once)

```powershell
.venv\Scripts\python.exe -m agent.login
```

A browser opens. Log in yourself; the session is saved in `browser-profile/` (ignored by git).

### 3. Connect Gmail (optional)

1. In Google Cloud Console, create an OAuth client of type **Desktop app**, download it as
   `credentials.json`, and put it in this folder.
2. Run `.venv\Scripts\python.exe -m agent.gmail_api --setup` and click Allow. This saves `token.json`.
   It only asks for `gmail.compose` access (create and send drafts), not inbox access.

## Running it

```powershell
.venv\Scripts\python.exe -m agent.run            # one full run
.venv\Scripts\python.exe -m agent.run --browse   # force the browse step
.venv\Scripts\python.exe -m agent.add "https://app.joinhandshake.com/jobs/12345678"   # add a job by hand
start-dashboard.bat                              # dashboard at http://localhost:8000
```

To run on a schedule, point a Windows Task Scheduler task at `run-agent.bat`. Output goes to
`logs\run-YYYY-MM-DD.log`.

### Safety switches

- `submit.mode: rehearse` in `profile.yaml`: fills forms and takes screenshots, never submits. Switch to `live` once rehearsals look right.
- `limits` in `profile.yaml`: page views per run, submissions per day, active hours.
- Create a file named `STOP` in this folder to make every script stop at its next check.

## Private files (never committed)

`.gitignore` keeps these out of git: your profile, resume, answers and writing prompt,
`resumes/`, `messages/`, `credentials.json`, `token.json`, `.env`, `browser-profile/`
(your Handshake session), `jobs.db`, `materials/`, `snapshots/` and `logs/`.
