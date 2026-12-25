// Set RECIPIENT and NOTIFY_KEY in Script Properties before deployment.
const DAILY_LIMIT = 60;
const STATES = { done: 'finished', failed: 'failed', question: 'needs a reply' };

function doPost(e) {
  const reply = (o) => ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
  const props = PropertiesService.getScriptProperties();
  const TO = props.getProperty('RECIPIENT');
  const KEY = props.getProperty('NOTIFY_KEY');
  if (!TO || !KEY) return reply({ ok: false, reason: 'key' });
  let q;
  try { q = JSON.parse(e.postData.contents); } catch (_) { return reply({ ok: false, reason: 'format' }); }
  if (!q || !same(String(q.key || ''), KEY)) return reply({ ok: false, reason: 'key' });
  const id = String(q.id || ''), state = String(q.event || ''), once = String(q.once || '');
  if (!/^(t_[a-f0-9]{6,32}|job-[a-f0-9]{12})$/.test(id) || !Object.keys(STATES).includes(state) || !/^[a-f0-9]{32}$/.test(once)) {
    return reply({ ok: false, reason: 'format' });
  }
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return reply({ ok: false, reason: 'busy' });
  try {
    const cache = CacheService.getScriptCache();
    if (cache.get(once)) return reply({ ok: true, repeated: true });
    const day = Utilities.formatDate(new Date(), Session.getScriptTimeZone(), 'yyyyMMdd');
    const used = props.getProperty('day') === day ? Number(props.getProperty('used')) : 0;
    if (used >= DAILY_LIMIT) return reply({ ok: false, reason: 'limit' });
    MailApp.sendEmail(TO, 'Hermes task ' + id + ' ' + STATES[state], 'Use get_result with ID ' + id + ' to read the latest result.');
    props.setProperties({ day: day, used: String(used + 1) });
    cache.put(once, '1', 21600);
    return reply({ ok: true });
  } finally {
    lock.releaseLock();
  }
}

function same(a, b) {
  const h = (s) => Utilities.computeHmacSha256Signature(s, 'compare').join(',');
  return h(a) === h(b);
}

// Run once to authorize mail delivery.
function authorize() {
  console.log(MailApp.getRemainingDailyQuota());
}
