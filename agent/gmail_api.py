"""
gmail_api.py: talk to YOUR Gmail directly (Google's official API), for the two things the
Claude Gmail connector can't do from a background run: attach the resume PDF, and send at 9 AM.

PERMISSION: only "gmail.compose" = create drafts and send them. It can NOT read your inbox.

ONE-TIME SETUP:
  1. credentials.json (an OAuth "Desktop app" client from Google Cloud Console)
     goes in the handshake-agent folder.
  2. Run:  .venv\\Scripts\\python.exe -m agent.gmail_api --setup
     A browser opens; sign in with your personal Gmail and click Allow.
     This saves token.json (stays on this computer; it's in .gitignore).

Everything else (prepare.py, send.py) calls the functions below and works without you.
"""
import base64
import sys
from email.message import EmailMessage
from pathlib import Path

from agent.login import ROOT

# Verify HTTPS against the Windows certificate store (this PC's antivirus inspects HTTPS,
# so Python's built-in certificate list rejects Google). Still full verification.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

SCOPES = ["https://www.googleapis.com/auth/gmail.compose"]
CREDS = ROOT / "credentials.json"
TOKEN = ROOT / "token.json"


def available() -> bool:
    """True once setup is done (token.json exists)."""
    return TOKEN.exists()


def service(interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES) if TOKEN.exists() else None
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN.write_text(creds.to_json(), encoding="utf-8")
    if not creds or not creds.valid:
        if not interactive:
            raise RuntimeError("Gmail not connected (or access was revoked). Run: python -m agent.gmail_api --setup")
        from google_auth_oauthlib.flow import InstalledAppFlow
        if not CREDS.exists():
            raise RuntimeError(f"Put credentials.json in {ROOT} first.")
        creds = InstalledAppFlow.from_client_secrets_file(str(CREDS), SCOPES).run_local_server(port=0)
        TOKEN.write_text(creds.to_json(), encoding="utf-8")
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _raw(to: str, subject: str, body: str, attachment: Path | None) -> str:
    msg = EmailMessage()
    if to:
        msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if attachment:
        msg.add_attachment(attachment.read_bytes(), maintype="application", subtype="pdf",
                           filename=attachment.name)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def create_draft(to: str, subject: str, body: str, attachment: Path | None) -> dict:
    """Create a draft (resume attached). Returns {draft_id, view_url, message_id}."""
    d = service().users().drafts().create(
        userId="me", body={"message": {"raw": _raw(to, subject, body, attachment)}}).execute()
    mid = d["message"]["id"]
    return {"draft_id": d["id"], "message_id": mid,
            "view_url": f"https://mail.google.com/mail/#drafts?compose={mid}"}


def draft_info(draft_id: str) -> dict | None:
    """Current state of a draft (you may have edited it in Gmail): recipients, subject, has attachment.
    None if the draft no longer exists (you deleted or already sent it)."""
    from googleapiclient.errors import HttpError
    try:
        d = service().users().drafts().get(userId="me", id=draft_id, format="full").execute()
    except HttpError as e:
        if e.resp.status == 404:
            return None
        raise
    payload = d["message"].get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}

    def files(part):
        out = [part.get("filename")] if part.get("filename") else []
        for p in part.get("parts", []) or []:
            out += files(p)
        return out
    return {"to": headers.get("to", ""), "subject": headers.get("subject", ""), "attachments": files(payload)}


def set_draft_to(draft_id: str, to: str) -> None:
    """Put `to` in the draft's To field, keeping everything else (your Gmail edits, the resume) as is."""
    import email
    from email import policy
    svc = service()
    d = svc.users().drafts().get(userId="me", id=draft_id, format="raw").execute()
    msg = email.message_from_bytes(base64.urlsafe_b64decode(d["message"]["raw"]), policy=policy.default)
    del msg["To"]
    msg["To"] = to
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    svc.users().drafts().update(userId="me", id=draft_id, body={"message": {"raw": raw}}).execute()


def send_draft(draft_id: str) -> dict:
    """Send the draft exactly as it is now in Gmail. Returns {message_id, thread_id}."""
    m = service().users().drafts().send(userId="me", body={"id": draft_id}).execute()
    return {"message_id": m["id"], "thread_id": m.get("threadId")}


if __name__ == "__main__":
    if "--setup" in sys.argv:
        service(interactive=True)
        print("Gmail connected. token.json saved; drafts will now include your resume.")
    else:
        print("Connected." if available() else "Not set up. Run with --setup.")
