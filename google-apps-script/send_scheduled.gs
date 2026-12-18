/**
 * Handshake agent: scheduled sender. Runs in YOUR Google account on Google's servers, so emails go
 * out in the morning even while your PC is asleep or off.
 *
 * What it does (every 5 minutes):
 *   - finds the draft "Handshake agent send schedule (do not send or delete)" that the agent writes,
 *   - reads its lines "<draft id>|<send time>",
 *   - sends each listed draft once its time has come (exactly as the draft looks in Gmail then).
 * It never sends anything that isn't on that list, never sends the list itself, and skips anything
 * more than 3 hours overdue (the agent reschedules those instead).
 *
 * ONE-TIME SETUP:
 *   1. Go to https://script.google.com → New project. Name it "Handshake sender".
 *   2. Delete the sample code, paste this whole file, click Save.
 *   3. In the function dropdown at the top choose "install", click Run, and allow access
 *      ("Google hasn't verified this app" → Advanced → Go to Handshake sender → Allow).
 *   That's it: install() creates the every-5-minutes trigger. Run install() again any time; it
 *   never creates duplicates. To stop everything, run uninstall().
 */
const SCHEDULE_SUBJECT = 'Handshake agent send schedule (do not send or delete)';
const MAX_LATE_MS = 3 * 60 * 60 * 1000;

function sendDue() {
  const now = new Date();
  const drafts = GmailApp.getDrafts();
  const schedule = drafts.find(d => d.getMessage().getSubject() === SCHEDULE_SUBJECT);
  if (!schedule) return;

  const done = PropertiesService.getScriptProperties();
  const lines = schedule.getMessage().getPlainBody().split(/\r?\n/);
  for (const line of lines) {
    const parts = line.trim().split('|');
    if (parts.length !== 2) continue;
    const id = parts[0].trim();
    const when = new Date(parts[1].trim());
    if (!id || isNaN(when.getTime())) continue;
    if (when > now || now - when > MAX_LATE_MS) continue;   // not due yet, or missed (agent reschedules)
    if (done.getProperty('sent_' + id)) continue;           // already sent by an earlier run

    const draft = drafts.find(d => d.getId() === id);
    if (!draft) continue;                                    // gone: you sent or deleted it yourself
    const msg = draft.getMessage();
    if (msg.getSubject() === SCHEDULE_SUBJECT || !msg.getTo()) continue;
    draft.send();
    done.setProperty('sent_' + id, now.toISOString());
    console.log('Sent "' + msg.getSubject() + '" to ' + msg.getTo());
  }
}

function install() {
  uninstall();
  ScriptApp.newTrigger('sendDue').timeBased().everyMinutes(5).create();
  sendDue();   // also triggers the permission prompt the first time
  console.log('Installed: sendDue runs every 5 minutes.');
}

function uninstall() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'sendDue')
    .forEach(t => ScriptApp.deleteTrigger(t));
}
