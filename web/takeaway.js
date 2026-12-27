'use strict';
// One takeaway on top (wizard-os#1867): Snapshot, Fitness and Blood each open on one card built like the
// Activity, Recovery and Sleep cards: a value, a short verdict and one sentence that says what to do, filled with the
// verdict's colour. The values themselves stay in the open under it. The words are pure (tests run them in node); the
// drawing below uses app.js's helpers.
(function (root) {
  const { listed, strained } = typeof module === 'object' && module.exports ? require('./snapshot.js') : root.HealthSnapshot;
  const NONE = '\u2013';
  const NAME = { rhr: 'resting heart rate', hrv: 'HRV', temp: 'wrist temperature', breath: 'breathing rate' };

  const nightsOff = n => n + (n === 1 ? ' night off' : ' nights off');
  const nth = n => n + (n % 100 > 10 && n % 100 < 14 ? 'th' : ['th', 'st', 'nd', 'rd'][n % 10] || 'th');

  // The readings that moved, when they did not go one way (#83): "heart steadier, temperature and breathing higher". Resting
  // heart rate and HRV are the heart, unless one got better and the other worse.
  function movesWords(moves) {
    const heart = moves.filter(x => x.id === 'rhr' || x.id === 'hrv'), rest = moves.filter(x => !heart.includes(x)), said = new Map();
    const add = (what, how) => said.set(how, [...(said.get(how) || []), what]), level = x => x.up ? 'higher' : 'lower';
    if (heart.length && heart.every(x => x.way === heart[0].way)) add('heart', heart[0].way === 'better' ? 'steadier' : 'less steady');
    else for (const x of heart) add(x.id === 'rhr' ? 'heart rate' : 'HRV', level(x));
    for (const x of rest) add(x.id === 'temp' ? 'temperature' : 'breathing', x.way === 'better' ? 'closer to usual' : level(x));
    return [...said].map(([how, what]) => listed(what) + ' ' + how).join(', ');
  }

  // The rows under the card say which readings are off, so the card says what they cannot (#69): the overall picture, for
  // how long, which way it is going and one thing to do. One reading is named only when it stands out on its own.
  function offWords(off, trend, now) {
    const strain = strained(off), hard = strain.filter(r => !r.bit), long = trend.nights > 1, mixed = trend.way === 'mixed';
    if (!strain.length) return ['Carry on', (trend.after ? 'Back from ' + nightsOff(trend.after) + '. ' : '') + (long ? nth(trend.nights) + ' night off, but' : 'Unusual, but') + ' nothing that ' + (now ? 'points' : 'pointed') + ' to stress or illness.'];
    const way = now ? { worse: 'worse than yesterday', better: trend.better > 1 ? 'improving for ' + trend.better + ' nights' : 'better than yesterday', same: long ? 'no better yet' : '' }
      : { worse: 'worse than before', better: 'improving', same: long ? 'no better' : '' };
    // the one reading that stands out is named already, so only the others are, or how it moved when they did not
    const one = strain.length === 1 && strain[0], others = mixed ? trend.moves.filter(x => !one || x.id !== one.m.id) : [], alone = mixed && !others.length;
    if (alone) way.mixed = (trend.moves[0].way === 'better' ? 'closer to' : 'further from') + ' usual than ' + (now ? 'yesterday' : 'before');
    else if (mixed) way.mixed = movesWords(others);
    const nights = long ? nth(trend.nights) + ' night off' : '', facts = [nights, way[trend.way]].filter(Boolean).join(', ');
    // a mixed night takes more words, so the rest is kept short: "Fighting something, 3rd night off: ..."
    const tell = (action, picture) => [action, (mixed && !alone ? picture.replace(/^Your body (?:is|was) still (.)/, (_, c) => c.toUpperCase()) + (long ? ', ' + nights : '') + ': ' + way.mixed
      : picture + (facts && (long ? ': ' : ', ') + facts)) + '.'], still = long ? 'still ' : '';
    if (strain.length > 1 && hard.length) {
      const ill = strain.some(r => r.m.id === 'temp' || r.m.id === 'breath');
      return tell((ill || long) && trend.way !== 'better' ? 'Rest, skip training' : 'Go easier', 'Your body ' + (!ill ? (now ? 'is ' : 'was ') + still + 'under stress'
        : (long ? (now ? 'is still ' : 'was still ') : now ? 'may be ' : 'may have been ') + 'fighting something'));
    }
    if (strain.length > 1) return tell('Don\u2019t push it', 'Your body ' + (now ? 'is ' : 'was ') + still + 'slightly off its usual');
    const action = one.bit ? 'Carry on' : 'Don\u2019t push it';
    if (trend.after) return [action, 'Nearly back to your usual after ' + nightsOff(trend.after) + '.'];
    return tell(action, (off.length > 1 ? 'Your ' : 'Only your ') + NAME[one.m.id] + (now ? ' is ' : ' was ') + (one.bit ? 'a bit ' : '') + (one.state === 'above' ? 'up' : 'down'));
  }

  // S: HealthSnapshot.snapshot(). when: 'today' (last night is in), 'waiting' (it is not, this is the night before),
  // 'picked' (a past day) or 'old' (nothing new since `since`).
  function snapshot(S, when, since) {
    // a reading this wearable has not sent for a month is not one that went missing last night
    const rows = S.measures.filter(r => r.state !== 'missing' || r.last);
    const is = (...s) => rows.filter(r => s.includes(r.state)), off = is('above', 'below'), ok = is('usual'), gone = is('missing'), young = is('learning');
    if (when === 'old') return { value: NONE, chip: 'Out of date', say: 'No new readings since ' + since + '. Check that your wearable is charged, worn and syncing.' };
    if (gone.length === rows.length) return { value: NONE, say: when === 'picked' ? 'No overnight readings for this day.' : 'No overnight readings yet. Keep your wearable on tonight.' };
    const now = when === 'today', wait = when === 'waiting' ? 'Last night is not in yet. ' : '';
    if (off.length) {
      const [action, say] = offWords(off, S.trend, now);
      return Object.assign({ cls: 'c-md', value: String(off.length), unit: 'of ' + (off.length + ok.length) + ' unusual', say: wait + say }, now ? { chip: action } : {});
    }
    if (!ok.length) return { value: NONE, chip: 'Still learning', say: 'Health needs ' + young[0].need + ' nights to know your usual. Keep your wearable on at night.' };
    if (gone.length || young.length) {
      const some = gone.length + young.length;
      return { value: String(ok.length), unit: 'of ' + rows.length + ' usual', say: wait + (some > 1 ? some + ' readings are missing or still learning your usual.'
        : gone.length ? 'No reading for ' + NAME[gone[0].m.id] + '.' : 'Still learning your usual ' + NAME[young[0].m.id] + '.') + (now ? ' The rest is as usual.' : ' The rest was as usual.') };
    }
    return { cls: 'c-hi', value: 'All usual', chip: now ? 'Carry on' : '', say: S.trend.after ? wait + 'Back to your usual after ' + nightsOff(S.trend.after) + '.' + (now ? ' Follow your Activity target.' : '')
      : now ? 'Nothing unusual overnight, so follow your Activity target.' : wait + 'Nothing was unusual that night.' };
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
