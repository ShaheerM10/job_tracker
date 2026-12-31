// Sends job application emails from your Gmail to Trackr. It can only read: it can't send, change or delete anything.
const TRACKR = 'TRACKR_URL';
const KEY = 'TRACKR_KEY';  // Works for sending emails to Trackr and nothing else. Don't share it.

const NOT = ' -in:sent -in:drafts -in:chats -subject:"job alert"';
const REPLIES = '("moving forward" OR "move forward" OR "not selected" OR "other candidates" OR "not to proceed" OR "not be proceeding" OR ' +
  '"no longer under consideration" OR "has been filled" OR (unfortunately application))';
const APPLIED = '("for applying" OR "your application" OR "you applied" OR "applied to" OR "application received" OR "application submitted" OR "indeed application")';

// Run this one once.
function start() {
  ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
  PropertiesService.getScriptProperties().deleteAllProperties();
  ScriptApp.newTrigger('check').timeBased().everyMinutes(15).create();
  check();
}

function check() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return;
  const saved = PropertiesService.getScriptProperties(), began = Date.now();
  const seen = JSON.parse(saved.getProperty('seen') || '[]');

  // New emails.
  const ids = list(`(${APPLIED} OR ${REPLIES}) newer_than:3d${NOT}`, null, 100).ids.filter(id => !seen.includes(id)).reverse();
  for (let i = 0; i < ids.length; i += 10) {
    const part = ids.slice(i, i + 10);
    if (!send(part, false)) return;
    seen.push(...part);
    saved.setProperty('seen', JSON.stringify(seen.slice(-300)));
  }

  // Then, once, replies from the last 200 days, as far as there is time for each visit.
  let page = saved.getProperty('page') || '';
  while (page !== 'done' && Date.now() - began < 150000) {
    const found = list(`${REPLIES} older_than:3d newer_than:200d${NOT}`, page, 10);
    if (found.ids.length && !send(found.ids, true)) return;
    page = found.next || 'done';
    saved.setProperty('page', page);
  }
  console.log(page === 'done' ? 'Up to date.' : 'Still reading older emails. It carries on by itself.');
}

function list(query, page, size) {
  const options = { q: query, maxResults: size };
  if (page) options.pageToken = page;
  const found = Gmail.Users.Messages.list('me', options);
  return { ids: (found.messages || []).map(m => m.id), next: found.nextPageToken };
}

function send(ids, old) {
  const messages = ids.map(id => {
    const m = Gmail.Users.Messages.get('me', id, { format: 'full' });
    const header = name => (m.payload.headers.find(h => h.name.toLowerCase() === name) || {}).value || '';
    return {
      id: id, old: old, from: header('from'), subject: header('subject'),
      day: Utilities.formatDate(new Date(Number(m.internalDate)), Session.getScriptTimeZone(), 'yyyy-MM-dd'),
      text: (part(m.payload, 'text/plain') || part(m.payload, 'text/html') || m.snippet || '').slice(0, 20000),
    };
  });
  const reply = UrlFetchApp.fetch(TRACKR, {
    method: 'post', contentType: 'application/json', headers: { Authorization: 'Bearer ' + KEY },
    payload: JSON.stringify({ messages: messages }), muteHttpExceptions: true,
  });
  const code = reply.getResponseCode();
  if (code === 401) {  // disconnected in Trackr
    ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
    console.log('Trackr is disconnected, so this has been turned off.');
  } else if (code !== 200) console.log('Trackr answered ' + code + '. Trying again next time.');
  return code === 200;
}

function part(payload, type) {
  if (payload.mimeType === type && payload.body && payload.body.data) {
    const data = payload.body.data;  // Google gives bytes here, but text in some cases
    return Utilities.newBlob(typeof data === 'string' ? Utilities.base64DecodeWebSafe(data) : data).getDataAsString('UTF-8');
  }
  return (payload.parts || []).map(p => part(p, type)).find(Boolean) || '';
}
