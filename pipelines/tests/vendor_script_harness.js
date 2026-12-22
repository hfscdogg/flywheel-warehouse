// Runs scripts/apps-script/save-vendor-documents.gs against pretend Gmail,
// Drive and BigQuery. Reads {today, live, mail, drive, warehouse, props, team,
// run} as JSON on stdin, prints {sent, saved, props}. Used by test_vendor_script.py.
const fs = require('fs');
const path = require('path');
const world = JSON.parse(fs.readFileSync(0, 'utf8'));
const src = fs.readFileSync(path.join(__dirname, '..', '..', 'scripts', 'apps-script', 'save-vendor-documents.gs'), 'utf8');

const sent = [];
const props = Object.assign({}, world.live ? {LIVE: 'yes'} : {}, world.props);
const iter = (list) => { let i = 0; return {hasNext: () => i < list.length, next: () => list[i++]}; };
const day = (d) => new Date(d + 'T15:00:00Z');

function file(f) {
  return {getName: () => f.name, getDescription: () => f.description || null, getDateCreated: () => day(f.saved),
    setName(n) { f.name = n; return this; }, setDescription(d) { f.description = d; return this; }};
}
const folder = (id) => ({
  getFiles: () => iter((world.drive[id] || []).map(file)),
  getFilesByName: (n) => iter((world.drive[id] || []).filter((f) => f.name === n).map(file)),
  createFile(blob) {
    const f = {name: blob.name, saved: world.today, isNew: true};
    (world.drive[id] = world.drive[id] || []).push(f);
    return file(f);
  },
});

// Enough of Gmail's search for the queries this script makes: Trash is seen
// only with in:anywhere, and each mail lists the kinds of query it matches.
function search(query) {
  const kind = query.includes('newer_than:') ? 'save' : query.includes('payment failed') ? 'declined' : 'vendor';
  const vendor = /000312|security central/.test(query) ? 'securitycentral' : 'parasol';
  const range = /after:(\S+) before:(\S+)/.exec(query);
  return world.mail.filter((m) => m.vendor === vendor && m.kinds.includes(kind)
    && (!m.trash || query.includes('in:anywhere'))
    && !(kind === 'save' && m.label)
    && (!range || (m.date >= range[1].replace(/\//g, '-') && m.date < range[2].replace(/\//g, '-'))))
    .map((m) => ({
      addLabel() { m.label = true; },
      getMessages: () => [{getSubject: () => m.subject, getDate: () => day(m.date),
        getAttachments: () => (m.files || []).map((n) => ({getName: () => n, copyBlob: () => ({name: n})}))}],
    }));
}

const google = {
  GmailApp: {search, getUserLabelByName: () => ({}), createLabel: () => ({}),
    sendEmail: (to, subject, body, opts) => sent.push(Object.assign({to, subject, body}, opts))},
  DriveApp: {getFolderById: folder,
    searchFiles: (q) => iter((world.team || []).filter((f) => q.includes(f.vendor)
      && f.saved >= /modifiedDate >= "([\d-]+)"/.exec(q)[1] && f.saved < /modifiedDate < "([\d-]+)"/.exec(q)[1]).map(file))},
  BigQuery: {Jobs: {query: (q) => {
    if (world.warehouse === 'down') return {jobComplete: false};
    const which = q.query.includes('drivedrop') ? 'parasol' : 'securitycentral';
    return {jobComplete: true, rows: (world.warehouse[which] || []).map((w) => ({f: [{v: w.file}, {v: String(w.ok)}, {v: w.period || null}]}))};
  }}},
  PropertiesService: {getScriptProperties: () => ({getProperty: (k) => (k in props ? props[k] : null),
    setProperty: (k, v) => { props[k] = v; }, deleteProperty: (k) => { delete props[k]; }})},
  Session: {getEffectiveUser: () => ({getEmail: () => 'owner@example.com'})},
  Utilities: {formatDate: (d) => d.toISOString().slice(0, 10)},
  console: {log() {}},
};
const RealDate = Date;
google.Date = class extends RealDate {
  constructor(...a) { super(...(a.length ? a : [world.today + 'T11:00:00Z'])); }
};
let error = null;
try {
  new Function(...Object.keys(google), src + '\n;(' + (world.run || 'saveSecurityCentralStatements') + ')();')(...Object.values(google));
} catch (e) { error = e.message; }
const saved = [].concat(...Object.values(world.drive)).filter((f) => f.isNew);
process.stdout.write(JSON.stringify({sent, saved, props, error}));
