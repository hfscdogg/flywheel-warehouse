/**
 * Vendor statements and invoices: save them from Gmail to Drive for the
 * warehouse, and ask the vendor when one does not arrive.
 *
 * Runs as the Gmail user who installs it (the vendors' emails reach them
 * through the ap@ group), once a day. The warehouse never reads a mailbox:
 * it reads only the Drive folders below, each shared Viewer with
 * ingest-vendor@livewire-dw.iam.gserviceaccount.com.
 *
 *   Security Central monthly statement  -> pipelines/scstatement/
 *   Parasol monthly invoice             -> pipelines/drivedrop/ (parasol/invoice)
 *
 * SAVING. Every run searches all mail, Trash and Spam included: the ap@
 * copies are routinely deleted unread, and a plain Gmail search skips Trash,
 * which is how the November 2026 statement was missed. A thread is labelled
 * warehouse-saved once handled, and a PDF already in its folder under the
 * same name is not saved twice, so re-running is harmless.
 *
 * ASKING. A vendor is written to only when its document is in none of these:
 * the mail (Trash included), the Drive folder, the accounting team's own
 * copies in Drive, the warehouse. Anything that shows the document did arrive,
 * or that our card was declined so it could not be issued, is ours to fix: it
 * goes to the script's owner as a note and never to the vendor.
 *
 * Nothing goes to a vendor until the script property LIVE is "yes". Until
 * then each email that would have gone out goes to the owner alone, marked
 * as a sample. goLive() and pause() set it.
 *
 * Install: script.google.com -> New project -> paste this file, add the
 * BigQuery advanced service (Services +), run installDailyTrigger once and
 * approve the access it asks for (Gmail, Drive, BigQuery). Updating an
 * installed copy: paste over it and save; the daily trigger keeps calling
 * saveSecurityCentralStatements, which runs everything. The addresses in
 * RULES are the vendors' and Livewire's shared inboxes; keep it that way,
 * this repository is public.
 */
const LABEL = 'warehouse-saved';
const TZ = 'America/New_York';
const WAREHOUSE = 'livewire-dw';
const COPY_TO = 'stacy@getlivewire.com';
const SEND_TO = 'ap@getlivewire.com';     // where the vendor should send it
const REMIND_AFTER_DAYS = 10;
const MAX_EMAILS = 3;                      // per missing document
const LOAD_WITHIN_DAYS = 3;                // saved to Drive -> in the warehouse
const FIRST_VENDOR_EMAIL = '2027-01-04';   // none goes out before this day, live or not

const RULES = [
  {
    key: 'securitycentral',
    name: 'Security Central statement',
    folderId: '1xZ69hFsIiyeRpyHSAHbwgF6Zyb33tYxJ',
    // Arrives via the ap@ group, which rewrites the sender, so match on
    // Security Central's own subject and body line, or on the file name for a
    // copy they send again when asked.
    query: '{(subject:"Statement EMail" "alarm monitoring statement") filename:000312}',
    // <account>-<statement date>.pdf. The other attachments are flyers.
    fileName: /^000312-\d{8}\.pdf$/i,
    periodOfFile: (name) => {
      const m = /^000312-(\d{4})(\d{2})\d{2}\.pdf$/i.exec(name);
      return m ? m[1] + '-' + m[2] : null;
    },
    // Dated the 25th; emailed between the 24th and 26th every month of 2026.
    due: {day: 25, graceDays: 7, from: '2026-12'},
    vendorPdf: '{from:"security central" from:security-central.com} filename:pdf',
    teamCopy: /^Security Central (Statement )?\d\d\/\d\d\/\d\d/i,
    teamCopyWords: 'Security Central',
    warehouse: 'SELECT JSON_VALUE(payload, "$.file") AS file, JSON_VALUE(payload, "$.ok") AS ok, '
      + 'SUBSTR(JSON_VALUE(payload, "$.statement_date"), 1, 7) AS period '
      + 'FROM `livewire-dw.raw_vendor.securitycentral_statement_files`',
    ask: {
      to: 'accounting@security-central.com',
      greeting: 'Security Central Accounting',
      what: 'monitoring statement',
      usually: 'It usually reaches us by email around the 25th.',
      account: 'Our dealer account number is 000312.',
    },
  },
  {
    key: 'parasol',
    name: 'Parasol invoice',
    folderId: '1ySe-ZKAqJtMMcsQoVsqz9pV9N-MuzbJ2',
    // Parasol bills through 1Plan since October 2026, and its invoices now
    // arrive from more than one sender: accounting@getparasol.com ("Parasol's
    // May 2026 monthly invoice for: Livewire"), 1Plan, and ADI accounting
    // replying in a thread with accounting@getparasol.com on copy (the
    // October invoice, IN2129859, came that way on 2026-11-05). So match an
    // invoice email that mentions Parasol or comes from Parasol or 1Plan,
    // not one sender address.
    query: 'subject:invoice (Parasol OR from:getparasol.com OR from:1plan.net)',
    // Only invoice PDFs: 1Plan names them IN<number>.pdf. Anything else the
    // thread carries would make the nightly load fail as "parsed to no rows".
    fileName: /^(IN\d+|.*parasol.*|.*invoice.*)\.pdf$/i,
    // The file name carries no month, the subject does: "Your December 2026
    // 1Plan|Parasol invoice (IN2132201)". A plan bought on its own is billed
    // as "Your December 9, 2026 ..." and is not the monthly invoice.
    periodOfSubject: (subject) => {
      const m = /(?:Your|Parasol's) ([A-Z][a-z]+) (\d{4}) (?:1Plan\|Parasol|monthly) invoice(?! payment)/.exec(subject);
      const month = m ? MONTHS.indexOf(m[1]) + 1 : 0;
      return month ? m[2] + '-' + pad(month) : null;
    },
    // The card is charged on the 10th and the invoice follows the charge. A
    // declined card is retried on day 3 and day 7, so it can be the 17th.
    due: {day: 10, graceDays: 10, from: '2026-11'},
    vendorPdf: '(from:1plan.net OR from:getparasol.com OR (from:adiglobal.com parasol)) filename:pdf',
    teamCopy: /^(Parasol (INV-|IN\d|invoice)|IN\d{7})/i,
    teamCopyWords: 'Parasol',
    declined: 'from:1plan.net subject:"invoice payment failed"',
    warehouse: 'SELECT JSON_VALUE(payload, "$.file") AS file, JSON_VALUE(payload, "$.ok") AS ok, '
      + 'JSON_VALUE(payload, "$.period") AS period '
      + 'FROM `livewire-dw.raw_vendor.drivedrop_files` '
      + 'WHERE JSON_VALUE(payload, "$.format") = "parasol/invoice"',
    ask: {
      to: 'accounting@getparasol.com',
      greeting: 'Parasol Accounting',
      what: 'Parasol invoice',
      usually: 'It usually reaches us by email just after the 10th, once the card is charged.',
      account: 'The account is Livewire, LLC in Richmond, VA.',
    },
  },
];

// Asked by hand before this existed, so the first email from here is a
// reminder and not a repeat of a question asked the same week.
const ALREADY_ASKED = {'parasol:2026-11': {count: 1, last: '2026-12-22'}};

const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
  'August', 'September', 'October', 'November', 'December'];

// ── Dates, as 'YYYY-MM-DD' strings in Livewire's time zone ──────────────────

function pad(n) { return (n < 10 ? '0' : '') + n; }

function addDays(day, n) {
  const d = new Date(day + 'T12:00:00Z');
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}

function monthName(period) {
  return MONTHS[Number(period.slice(5, 7)) - 1] + ' ' + period.slice(0, 4);
}

/** A weekday that is not New Year's Day, July 4 or Christmas. */
function isWorkday(day) {
  const dow = new Date(day + 'T12:00:00Z').getUTCDay();
  return dow !== 0 && dow !== 6 && ['01-01', '07-04', '12-24', '12-25'].indexOf(day.slice(5)) < 0;
}

/** The months a document is overdue for on `today`, oldest first. */
function overduePeriods(due, today) {
  const out = [];
  let [y, m] = due.from.split('-').map(Number);
  for (;;) {
    const period = y + '-' + pad(m);
    if (addDays(period + '-' + pad(due.day), due.graceDays) > today) return out;
    out.push(period);
    if (++m > 12) { m = 1; y++; }
  }
}

// ── What to do about one missing month. Pure: no Google service called. ─────

/**
 * found: {inDrive, inWarehouse, unread, stray, teamCopy, declined}
 * asked: {count, last} or undefined
 * Returns {action: 'none' | 'ask' | 'note', kind, why}; `kind` keeps a note
 * from being sent twice for the same reason.
 */
function decide(found, asked, today) {
  const none = (why) => ({action: 'none', kind: 'none', why: why});
  const note = (kind, why) => ({action: 'note', kind: kind, why: why});
  if (found.inDrive || found.inWarehouse) return none('it is here');
  // Saved, month not known until the warehouse has read it. If it never does,
  // the note about a file that did not load covers it.
  if (found.unread) return none('waiting for the warehouse to read ' + found.unread);
  if (found.stray) return note('stray', 'an email from the vendor with a PDF arrived and was not recognised: ' + found.stray);
  if (found.teamCopy) return note('team', 'the accounting team has a copy in Drive: ' + found.teamCopy);
  if (found.declined) return note('declined', 'our card was declined, so the invoice may not have been issued');
  if (!asked || !asked.count) return {action: 'ask', kind: 'ask', why: 'first request'};
  if (addDays(asked.last, REMIND_AFTER_DAYS) > today) return none('asked ' + asked.last);
  if (asked.count >= MAX_EMAILS) return note('no-answer', 'the vendor has been asked ' + asked.count + ' times and nothing has come');
  return {action: 'ask', kind: 'ask', why: 'reminder'};
}

/** The email to the vendor. `nth` is 1 for the first request. */
function vendorEmail(rule, period, nth) {
  const doc = "Livewire's " + monthName(period) + ' ' + rule.ask.what;
  const again = nth > 1;
  return {
    to: rule.ask.to,
    cc: COPY_TO,
    replyTo: SEND_TO,
    subject: (again ? 'Reminder: ' : '') + doc + ' has not reached us',
    body: [
      rule.ask.greeting + ':',
      'AI/Human Content Below:',
      'TL;DR: ' + (again ? 'We still don\'t have ' : 'We haven\'t received ') + doc
        + '. Could you send it as a PDF to ' + SEND_TO + '?',
      rule.ask.usually + ' We checked our email and our files and it isn\'t there. ' + rule.ask.account,
      'Stacy Hicks, our COO, is copied and can answer any questions.',
      'Thanks,',
      'Henry',
    ].join('\n\n'),
  };
}

/** What the owner sees while LIVE is not "yes". */
function sampleOf(email, owner) {
  return {
    to: owner,
    subject: '[SAMPLE, not sent] ' + email.subject,
    body: ['This is a sample. It went to you only.',
      'Live, it would go to ' + email.to + ', copy ' + email.cc + ', replies to ' + email.replyTo + '.',
      '----------', email.body].join('\n\n'),
  };
}

// ── Saving ──────────────────────────────────────────────────────────────────

function saveVendorDocuments() {
  const label = GmailApp.getUserLabelByName(LABEL) || GmailApp.createLabel(LABEL);
  for (const rule of RULES) {
    const folder = DriveApp.getFolderById(rule.folderId);
    const query = 'in:anywhere ' + rule.query + ' has:attachment filename:pdf newer_than:120d -label:' + LABEL;
    for (const thread of GmailApp.search(query, 0, 50)) {
      for (const message of thread.getMessages()) {
        for (const attachment of message.getAttachments()) {
          const name = attachment.getName();
          if (!/\.pdf$/i.test(name)) continue;         // skip flyers and the like
          if (rule.fileName && !rule.fileName.test(name)) continue;
          if (folder.getFilesByName(name).hasNext()) continue;
          const file = folder.createFile(attachment.copyBlob()).setName(name);
          const period = rule.periodOfSubject && rule.periodOfSubject(message.getSubject());
          if (period) file.setDescription('period: ' + period);
          console.log(rule.name + ': saved ' + name);
        }
      }
      thread.addLabel(label);
    }
  }
}

// ── Checking ────────────────────────────────────────────────────────────────

/** Rows of the warehouse's own record of the files it has loaded. */
function warehouseFiles(rule) {
  const res = BigQuery.Jobs.query({query: rule.warehouse, useLegacySql: false, timeoutMs: 60000}, WAREHOUSE);
  if (!res.jobComplete) throw new Error('the warehouse did not answer');
  return (res.rows || []).map((r) => ({file: r.f[0].v, ok: r.f[1].v === 'true', period: r.f[2].v}));
}

function driveFiles(rule) {
  const out = [];
  const files = DriveApp.getFolderById(rule.folderId).getFiles();
  while (files.hasNext()) {
    const f = files.next();
    const noted = /period: (\d{4}-\d{2})/.exec(f.getDescription() || '');
    out.push({
      name: f.getName(),
      saved: Utilities.formatDate(f.getDateCreated(), TZ, 'yyyy-MM-dd'),
      period: rule.periodOfFile ? rule.periodOfFile(f.getName()) : (noted && noted[1]),
    });
  }
  return out;
}

/** Everything that could show `period` did arrive. Mail is searched from a few
 *  days before the due date, because a date on a weekend is sent early. */
function look(rule, period, drive, warehouse) {
  const start = addDays(period + '-' + pad(rule.due.day), -3);
  const loaded = warehouse.filter((w) => w.ok);
  const monthOf = (d) => d.period || (loaded.find((w) => w.file === d.name) || {}).period;
  const read = new Set(loaded.map((w) => w.file));
  const found = {
    inDrive: drive.some((d) => monthOf(d) === period),
    inWarehouse: loaded.some((w) => w.period === period),
  };
  const unread = drive.find((d) => d.saved >= start && !monthOf(d) && !read.has(d.name));
  found.unread = unread ? unread.name : null;
  const saved = new Set(drive.map((d) => d.name));
  // Only until the next one is due: later mail belongs to a later month.
  const [y, m] = period.split('-').map(Number);
  const next = m === 12 ? (y + 1) + '-01' : y + '-' + pad(m + 1);
  const end = addDays(next + '-' + pad(rule.due.day), -3);
  const range = ' after:' + start.replace(/-/g, '/') + ' before:' + end.replace(/-/g, '/');
  for (const thread of GmailApp.search('in:anywhere -in:sent ' + rule.vendorPdf + range, 0, 20)) {
    for (const message of thread.getMessages()) {
      const day = Utilities.formatDate(message.getDate(), TZ, 'yyyy-MM-dd');
      if (day < start || day >= end) continue;
      const pdf = message.getAttachments().find((a) => /\.pdf$/i.test(a.getName()) && !saved.has(a.getName()));
      if (pdf) found.stray = message.getSubject() + ' (' + pdf.getName() + ', ' + day + ')';
    }
  }
  const copies = DriveApp.searchFiles('title contains "' + rule.teamCopyWords + '" and mimeType = "application/pdf"'
    + ' and modifiedDate >= "' + start + '" and modifiedDate < "' + end + '" and trashed = false');
  while (copies.hasNext()) {
    const name = copies.next().getName();
    if (rule.teamCopy.test(name) && !saved.has(name)) found.teamCopy = name;
  }
  if (rule.declined) {
    found.declined = GmailApp.search('in:anywhere ' + rule.declined + range, 0, 1).length > 0;
  }
  return found;
}

function checkVendorDocuments() {
  const props = PropertiesService.getScriptProperties();
  const today = Utilities.formatDate(new Date(), TZ, 'yyyy-MM-dd');
  const owner = Session.getEffectiveUser().getEmail();
  const live = props.getProperty('LIVE') === 'yes';
  const notes = [];
  const noteOnce = (id, text) => {
    if (props.getProperty('note:' + id)) return;
    notes.push({id: id, text: text});
  };

  for (const rule of RULES) {
    // The warehouse has to answer before a vendor is told anything: if it
    // cannot, this throws and Apps Script emails the owner that the run failed.
    const warehouse = warehouseFiles(rule);
    const drive = driveFiles(rule);
    const read = new Set(warehouse.filter((w) => w.ok).map((w) => w.file));
    for (const d of drive) {
      if (!read.has(d.name) && addDays(d.saved, LOAD_WITHIN_DAYS) <= today) {
        noteOnce('load:' + d.name, rule.name + ' ' + d.name + ' was saved on ' + d.saved
          + ' and the warehouse has not loaded it. This one is ours to fix, so the vendor was not emailed.');
      }
    }
    if (!isWorkday(today)) continue;
    for (const period of overduePeriods(rule.due, today)) {
      const id = rule.key + ':' + period;
      // A sample is counted apart, so going live starts from a clean count.
      const slot = (live ? 'asked:' : 'sample:') + id;
      const asked = JSON.parse(props.getProperty(slot) || 'null') || ALREADY_ASKED[id];
      const next = decide(look(rule, period, drive, warehouse), asked, today);
      console.log(id + ': ' + next.action + ' (' + next.why + ')');
      if (next.action === 'note') {
        noteOnce('missing:' + id + ':' + next.kind, rule.name + ' for ' + monthName(period)
          + ' is not on file, and the vendor was not emailed this time: ' + next.why + '.');
      }
      if (next.action !== 'ask' || (live && today < FIRST_VENDOR_EMAIL)) continue;
      const nth = (asked ? asked.count : 0) + 1;
      const email = vendorEmail(rule, period, nth);
      // Counted before it is sent: a crash in between loses one email, the
      // other order could send the same one every day.
      props.setProperty(slot, JSON.stringify({count: nth, last: today}));
      const out = live ? email : sampleOf(email, owner);
      GmailApp.sendEmail(out.to, out.subject, out.body,
        live ? {cc: out.cc, replyTo: out.replyTo, name: 'Henry Clifford'} : {});
    }
  }
  if (notes.length) {
    GmailApp.sendEmail(owner, 'Vendor statements: something on our side needs a look',
      notes.map((n) => n.text).join('\n\n'));
    notes.forEach((n) => props.setProperty('note:' + n.id, today));
  }
}

// ── Entry points ────────────────────────────────────────────────────────────

// The name the daily trigger was installed with; kept so an installed copy
// picks up new rules by pasting this file over it, with no new trigger.
function saveSecurityCentralStatements() {
  saveVendorDocuments();
  checkVendorDocuments();
}

/** Vendor emails go to the vendors from the next daily run. */
function goLive() {
  PropertiesService.getScriptProperties().setProperty('LIVE', 'yes');
}

/** Back to samples for the owner only. Saving carries on. */
function pause() {
  PropertiesService.getScriptProperties().deleteProperty('LIVE');
}

function installDailyTrigger() {
  for (const t of ScriptApp.getProjectTriggers()) {
    if (t.getHandlerFunction() === 'saveSecurityCentralStatements' ||
        t.getHandlerFunction() === 'saveVendorDocuments') ScriptApp.deleteTrigger(t);
  }
  ScriptApp.newTrigger('saveSecurityCentralStatements').timeBased().everyDays(1).atHour(6).create();
  saveVendorDocuments();
}
