'use strict';
// One takeaway on top (wizard-os#1867): Snapshot, Fitness and Blood each open on one card built like the
// Activity, Recovery and Sleep cards: a value, a short verdict and one sentence that says what to do, filled with the
// verdict's colour. The values themselves stay in the open under it. The words are pure (tests run them in node); the
// drawing below uses app.js's helpers.
(function (root) {
  const { listed, STRAIN } = typeof module === 'object' && module.exports ? require('./snapshot.js') : root.HealthSnapshot;
  const NONE = '\u2013';
  const start = t => t.charAt(0).toUpperCase() + t.slice(1);
  const several = (xs, one, many) => listed(xs) + ' ' + (xs.length > 1 ? many : one);
  const NAME = { rhr: 'resting heart rate', hrv: 'HRV', temp: 'wrist temperature', breath: 'breathing rate' };

  // S: HealthSnapshot.snapshot(). when: 'today' (last night is in), 'waiting' (it is not, this is the night before),
  // 'picked' (a past day) or 'old' (nothing new since `since`).
  function snapshot(S, when, since) {
    // a reading this wearable has not sent for a month is not one that went missing last night
    const rows = S.measures.filter(r => r.state !== 'missing' || r.last), names = rs => rs.map(r => NAME[r.m.id]);
    const is = (...s) => rows.filter(r => s.includes(r.state)), off = is('above', 'below'), ok = is('usual'), gone = is('missing'), young = is('learning');
    if (when === 'old') return { value: NONE, chip: 'Out of date', say: 'No new readings since ' + since + '. Check that your wearable is charged, worn and syncing.' };
    if (gone.length === rows.length) return { value: NONE, say: when === 'picked' ? 'No overnight readings for this day.' : 'No overnight readings yet. Keep your wearable on tonight.' };
    const now = when === 'today', wait = when === 'waiting' ? 'Last night is not in yet. ' : '', be = now ? ['is', 'are'] : ['was', 'were'];
    if (off.length) {
      // The other side of usual than strain is unusual too, but nothing to act on
      const strain = off.filter(r => r.state === STRAIN[r.m.id]), some = (state, bit) => names(off.filter(r => r.state === state && !!r.bit === bit));
      const facts = start([['above', false, ' up'], ['below', false, ' down'], ['above', true, ' a bit up'], ['below', true, ' a bit down']]
        .map(([state, bit, word]) => [some(state, bit), word]).filter(([xs]) => xs.length).map(([xs, word]) => several(xs, ...be) + word).join(', ')) + '.';
      const out = { cls: 'c-md', value: String(off.length), unit: 'of ' + (off.length + ok.length) + ' unusual', say: wait + facts };
      if (!now) return out;
      if (strain.length > 1 && strain.some(r => !r.bit)) return Object.assign(out, { chip: 'Go easier', say: 'Go easier today. ' + facts });
      return Object.assign(out, strain.length ? { chip: 'Watch it', say: facts + (strain.length > 1 ? ' See if they settle tonight.' : ' See if it settles tonight.') } : { say: facts + ' Nothing to change today.' });
    }
    if (!ok.length) return { value: NONE, chip: 'Still learning', say: 'Health needs ' + young[0].need + ' nights to know your usual. Keep your wearable on at night.' };
    if (gone.length || young.length) return { value: String(ok.length), unit: 'of ' + rows.length + ' usual', say: wait + [gone.length ? 'No reading for ' + listed(names(gone)) + '.' : '',
      young.length ? 'Still learning your usual ' + listed(names(young)) + '.' : ''].filter(Boolean).join(' ') + (now ? ' The rest is as usual.' : ' The rest was as usual.') };
    return { cls: 'c-hi', value: 'All usual', chip: now ? 'Carry on' : '', say: now ? 'Nothing unusual overnight, so follow your Activity target.' : wait + 'Nothing was unusual that night.' };
  }

  // F: GET api/fitness. The VO2max age against the real one; without them, the best number there is.
  function fitness(F) {
    const v = F.vo2max;
    if (!v) {
      const r = F.resting_hr, bpm = r.avg7 ?? r.avg30;
      return typeof bpm !== 'number' ? { value: NONE, say: 'No fitness readings yet. Keep your wearable on, day and night.' }
        : { value: String(Math.round(bpm)), unit: 'bpm resting', say: 'Lower usually means fitter. Your wearable does not send a VO\u2082 max yet.' };
    }
    const need = [F.sex ? '' : 'sex', F.birth_date ? '' : 'birth date'].filter(Boolean);
    if (need.length || typeof v.age !== 'number') return { value: String(Math.round(v.value)), unit: 'VO\u2082 max',
      say: need.length ? 'Add your ' + listed(need) + ' to see how fit that is for your age.' : v.text + '.' };
    const age = Math.round(v.age), by = age - Math.round(v.real_age), who = (F.sex === 'male' ? 'men' : 'women') + ' your age';
    const out = { value: String(age), unit: 'VO\u2082 max age', chip: by ? Math.abs(by) + (Math.abs(by) === 1 ? ' year ' : ' years ') + (by < 0 ? 'younger' : 'older') : 'Your real age' };
    if (by < 0) return Object.assign(out, { cls: 'c-hi', say: 'Fitter than most ' + who + '. Keep doing what you do.' });
    if (by === 0) return Object.assign(out, { cls: 'c-hi', say: 'Average for ' + who + '. Regular brisk workouts make you fitter.' });
    if (by <= 5) return Object.assign(out, { cls: 'c-md', say: 'A little behind most ' + who + '. Regular brisk workouts bring it down.' });
    return Object.assign(out, { cls: 'c-lo', say: 'Behind most ' + who + '. Regular brisk walks are a good start.' });
  }

  // B: GET api/blood. What waits for the owner first, then what is off, then nothing to do.
  const few = xs => xs.length > 3 ? xs.slice(0, 2).join(', ') + ' and ' + (xs.length - 2) + ' more' : listed(xs);
  function blood(B) {
    const by = c => B.markers.filter(m => m.latest && m.colour === c).map(m => m.name), red = by('red'), yellow = by('yellow'), all = B.markers.filter(m => m.latest).length;
    const n = B.to_check.length, off = red.length + yellow.length, border = few(yellow) + (yellow.length > 1 ? ' are' : ' is') + ' borderline.';
    if (n) return { value: String(n), unit: n === 1 ? 'new result' : 'new results', chip: 'Not saved yet', say: 'Check ' + (n === 1 ? 'it' : 'them') + ', then tap Save. Nothing counts until you do.' };
    if (red.length) return { cls: 'c-lo', value: String(off), unit: 'of ' + all + (off === 1 ? ' needs a look' : ' need a look'), say: 'Ask your doctor about ' + few(red) + '.' + (yellow.length ? ' ' + border : '') };
    if (off) return { cls: 'c-md', value: String(off), unit: 'of ' + all + ' borderline', say: 'Check ' + few(yellow) + ' again at your next test.' };
    if (all) return { cls: 'c-hi', value: 'All in range', say: 'Nothing to do until your next test.' };
    if (B.reports.some(r => r.state === 'needs_reading')) return { value: NONE, say: 'Your lab report is in. Ask Wizard to read it.' };
    return { value: NONE, say: 'No blood results yet. Ask any lab for the tests below, then add your report.' };
  }

  const T = { snapshot, fitness, blood };
  if (typeof module === 'object' && module.exports) module.exports = T; else root.HealthTakeaway = T;
})(typeof window !== 'undefined' ? window : globalThis);

// ---------- the card ----------
function takeCard(T) {
  const card = h('section', 'hl-focus hl-take ' + (T.cls || '')), val = h('div', 'hl-fval');
  val.append(h('b', 'fnum', T.value)); if (T.unit) val.append(h('small', '', T.unit)); if (T.chip) val.append(h('span', 'hl-chip', T.chip));
  card.append(val, h('p', 'hl-say', T.say));
  return card;
}
// Text colour on each card once it is on the page, and again after a skin or light/dark change (app.js's reink)
function inkTakes() { for (const c of document.querySelectorAll('.hl-take')) c.dataset.on = inkFor(c); }
