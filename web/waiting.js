'use strict';
// Waiting for last night (#60, switch waiting-night): while last night's readings are not in, Snapshot and Recovery &
// Sleep say so in one banner with the last sync, and every number from an earlier night is grey with its day on it.
// Which day each part shows, and the words, are pure (tests run them in node); the drawing below uses app.js's helpers.
(function (root) {
  const MORNING = 4;                                  // before this hour of the owner's day the night is still going on
  const num = v => typeof v === 'number' && Number.isFinite(v);

  // day: the newest day with any data; night: the newest night with readings (HealthSnapshot.nightOf); sum: the daily
  // summary, which fills an unscored day from the last scored one (readiness_date). Gives the day the Snapshot (night),
  // Recovery and Sleep each show, or null when all three are last night's.
  function state({ by, sum, day, night, today, hour }) {
    if (!day || !night || hour < MORNING) return null;
    const d = by[day] || {}, scored = sum && sum.day === day && sum.readiness_date < day ? sum.readiness_date : day;
    const from = has => has ? day : [day, night, scored].sort()[0];
    const w = { today, night, recovery: from(num((d.readiness || {}).score)), sleep: from(num((d.sleep || {}).asleep_h)) };
    if (![w.night, w.recovery, w.sleep].some(x => x < today)) return null;
    w.scoring = day === today && (d.readiness || {}).state === 'pending';
    w.late = w.scoring || night < today;              // else the night is in and simply has no score of its own
    return w;
  }

  // shown: the day on screen, in words. sync: { name, when, ago, fresh, problem }, or null when it is not known.
  function words(w, shown, sync) {
    const out = w.scoring ? { title: 'Last night is still being scored', say: 'Showing ' + shown + ' until it is done.' }
      : { title: 'Waiting for last night\u2019s readings', say: 'Showing ' + shown + ' until your wearable syncs.' };
    if (!sync) return out;
    const last = sync.when ? sync.name + ' last synced ' + sync.when + ' (' + sync.ago + ')' : sync.name + ' has not synced yet';
    out.sync = (sync.problem ? sync.name + ': ' + sync.problem + '. ' : '') + last + (sync.fresh && !w.scoring ? ', without last night.' : '.');
    return out;
  }

  const H = { state, words };
  if (typeof module === 'object' && module.exports) module.exports = H; else root.HealthWaiting = H;
})(typeof window !== 'undefined' ? window : globalThis);

// ---------- the banner, and which day each card shows ----------
let WAIT = null;                                      // set each time the day is drawn; null = nothing is late
const isOlder = m => !!WAIT && WAIT[m] < WAIT.today;   // m: night (the Snapshot), recovery or sleep
const cardDay = (m, iso) => isOlder(m) ? WAIT[m] : iso;
const dayWord = iso => dayName(iso).replace(/^(Today|Yesterday)$/, x => x.toLowerCase());

function renderWaiting(iso) {
  const now = new Date(), p = primary(), box = el('waiting');
  // Hand-logged days alone never wait: no wearable is going to send anything
  WAIT = !ST.waiting_night || sel || !p || p.local ? null : HealthWaiting.state({ by: BY, sum: SUM, day: iso,
    night: HealthSnapshot.nightOf(BY, iso), today: localIso(now), hour: now.getHours() });
  const shown = { snapshot: ['night'], recovery: ['recovery', 'sleep'] }[METRIC] || [], old = shown.find(isOlder);
  box.hidden = !old || !WAIT.late;
  if (box.hidden) return;
  const at = p.last_sync && new Date(p.last_sync);
  const T = HealthWaiting.words(WAIT, dayWord(WAIT[old]), { name: p.name, ago: ago(p.last_sync), fresh: fresh(p), problem: live(p) ? '' : (STATUS[p.status] || ['not connected'])[0].toLowerCase(),
    when: at && dayWord(localIso(at)) + ' at ' + at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) });
  box.replaceChildren(h('b', '', T.title), h('span', '', T.say), h('small', '', T.sync));
}
