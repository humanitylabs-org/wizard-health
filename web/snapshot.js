'use strict';
// Snapshot (#39): what is outside the owner's usual range, at a glance. Resting heart rate, HRV, wrist
// temperature change and breathing rate for one night, each against his own nights before it, with the last week's
// direction and the date it was measured; activity against recovery beside them. A night without a reading says so and
// is never coloured. The maths is pure (tests run it in node); the drawing below uses app.js's helpers.
(function (root) {
  const NIGHTS = 30, MIN_NIGHTS = 7, LINE = 14, DAY = 86400000;
  // LATEST: the newest nights, never part of usual. SIDE: the fewest nights that can make a level; LONG: how many one
  // towards strain needs before it is usual. CUT: what leaving out nights beyond two spreads takes off a spread.
  const LATEST = 2, SIDE = 4, LONG = 14, CUT = 1.14;
  // Usual is about one spread (a standard deviation) around the middle of his normal nights, off is beyond two.
  // floor: the smallest spread, so a very steady person is not flagged for ordinary night-to-night noise.
  // step: how far the values must jump to a new level before the nights at the old level stop counting.
  // cap: this far above usual is never shown as usual, however much the nights vary (#56).
  // strain: the side of usual a strained body moves to.
  const MEASURES = [
    { id: 'rhr', name: 'Resting heart rate', key: 'resting_hr_bpm', unit: 'bpm', digits: 0, floor: 2, step: 5, cap: 5, strain: 'above' },
    { id: 'hrv', name: 'Heart rate variability (HRV)', key: 'hrv_ms', unit: 'ms', digits: 0, floor: 4, step: 10, strain: 'below' },
    { id: 'temp', name: 'Wrist temperature change', key: 'skin_temp_delta_c', unit: '\u00b0C', digits: 1, floor: 0.2, step: 0.5, cap: 0.5, signed: true, strain: 'above' },
    { id: 'breath', name: 'Breathing rate', key: 'respiratory_rate', unit: 'per min', digits: 1, floor: 0.5, step: 1.5, strain: 'above' },
  ];
  const STRAIN = Object.fromEntries(MEASURES.map(m => [m.id, m.strain]));
  const num = v => typeof v === 'number' && Number.isFinite(v);
  const back = (iso, n) => new Date(Date.parse(iso + 'T12:00:00Z') - n * DAY).toISOString().slice(0, 10);
  const sum = xs => xs.reduce((a, b) => a + b, 0), mean = xs => sum(xs) / xs.length;
  function median(xs) { const s = [...xs].sort((a, b) => a - b), n = s.length; return n % 2 ? s[(n - 1) / 2] : (s[n / 2 - 1] + s[n / 2]) / 2; }

  // One night's reading, with the scale it is on: wearables measure differently, so only like is compared with like.
  // A source that gives no temperature change gives the temperature itself; the change is then worked out here.
  function read(m, d) {
    if (!d) return null;
    const from = key => (d.origins || {})[key] || d.source || '';
    if (num(d[m.key])) return { v: d[m.key], source: from(m.key), scale: from(m.key) };
    if (m.id === 'temp' && num(d.skin_temp_c)) return { v: d.skin_temp_c, source: from('skin_temp_c'), scale: from('skin_temp_c') + ' absolute', absolute: true };
    if (m.id === 'breath' && num((d.sleep || {}).respiratory_rate)) return { v: d.sleep.respiratory_rate, source: from('sleep'), scale: from('sleep') };
    return null;
  }

  // ---------- his usual: the middle and the spread of his normal nights (#56) ----------
  const gaps = (xs, mid) => xs.map(v => Math.abs(v - mid));
  const robust = (m, xs) => { const mid = median(xs); return { mid, sd: Math.max(m.floor, 1.4826 * median(gaps(xs, mid))) }; };
  // The nights (newest first) that still count: where the values step to another level (a new app version, a new
  // sensor), those before the step are left out. A new level counts after MIN_NIGHTS; one towards strain can also be a
  // long illness, so it has to last LONG nights before it is his new usual.
  function sinceStep(m, nights) {
    const vs = nights.map(n => n.v);
    let cut = 0, best = Infinity, strained = false;
    for (let k = SIDE; k <= vs.length - SIDE; k++) {
      const now = vs.slice(0, k), then = vs.slice(k), a = median(now), b = median(then), rest = [...gaps(now, a), ...gaps(then, b)];
      if (Math.abs(a - b) < Math.max(m.step, 2 * 1.4826 * median(rest)) || sum(rest) >= best) continue;
      best = sum(rest); cut = k; strained = (a > b ? 'above' : 'below') === m.strain;
    }
    if (!cut) return nights;
    const now = nights.slice(0, cut), then = nights.slice(cut);
    return cut >= (strained ? LONG : MIN_NIGHTS) ? sinceStep(m, now) : [...now, ...sinceStep(m, then)];
  }
  // Every reading before this night (newest first), on the scale of this one. A temperature itself and a change of it only
  // compare once each is taken from its own middle; with too few nights to know that middle, those are left out.
  function everyNight(m, r, night, past) {
    const nights = [], levels = {};
    for (const iso of Object.keys(past).filter(d => d < night).sort().reverse()) {
      const x = read(m, past[iso]);
      if (x) nights.push(Object.assign(x, { i: Math.round((Date.parse(night) - Date.parse(iso)) / DAY) }));
    }
    const level = x => {
      if (!x.absolute) return 0;
      if (!(x.scale in levels)) { const vs = nights.filter(n => n.scale === x.scale).map(n => n.v); levels[x.scale] = vs.length < MIN_NIGHTS ? null : median(vs); }
      return levels[x.scale];
    };
    const own = level(r);
    if (own === null) return nights.filter(n => n.scale === r.scale);
    return nights.filter(n => level(n) !== null).map(n => ({ i: n.i, v: n.scale === r.scale ? n.v : n.v - level(n) + own }));
  }
  // Every measure read on this night, against the 30 nights before it on the same scale. The newest nights and any night
  // on which something was off are left out, so being ill does not become usual; too few nights without them: all count.
  // With `all` (switch usual-all-history, #77: source -> every night of the strap it reads) it is every night before
  // this one instead, whatever the level or the app that sent it.
  function baselines(by, night, all) {
    const out = {};
    for (const m of MEASURES) {
      const r = read(m, by[night]);
      if (!r) continue;
      const nights = all ? everyNight(m, r, night, all[r.source] || {}) : [];
      if (!all) for (let i = 1; i <= NIGHTS; i++) {
        const x = read(m, by[back(night, i)]);
        if (x && x.scale === r.scale) nights.push({ i, v: x.v });
      }
      const before = Array(NIGHTS).fill(null);
      for (const n of nights) if (n.i <= NIGHTS) before[n.i - 1] = n.v;
      const older = nights.filter(n => n.i > LATEST), pool = older.length < MIN_NIGHTS ? nights : older;
      out[m.id] = { m, r, before, count: nights.length, pool, level: all ? pool : sinceStep(m, pool) };
    }
    const known = Object.values(out).filter(b => b.count >= MIN_NIGHTS);
    // A step in one reading marks a change in the wearable's data, so its other readings start there too
    const start = {};
    for (const b of known) if (b.level.length < b.pool.length) start[b.r.source] = Math.min(start[b.r.source] || NIGHTS, b.level[b.level.length - 1].i);
    if (!all) for (const b of known) {
      const since = b.level.filter(n => n.i <= (start[b.r.source] || NIGHTS));
      if (since.length >= MIN_NIGHTS) b.level = since;
    }
    let off = new Set();
    const settle = () => { for (const b of known) {
      const calm = b.level.filter(n => !off.has(n.i)); b.used = calm.length * 2 < b.level.length ? b.level : calm;
      const vs = b.used.map(n => n.v), mid = median(vs);
      Object.assign(b, { mid, sd: Math.max(b.m.floor, CUT * Math.sqrt(mean(vs.map(v => (v - mid) ** 2)))) });
    } };
    for (const b of known) Object.assign(b, robust(b.m, b.level.map(n => n.v)));       // first look: odd nights do not widen it
    for (let pass = 0; pass < 3; pass++) {
      off = new Set(known.flatMap(b => b.level.filter(n => Math.abs(n.v - b.mid) > 2 * b.sd).map(n => n.i)));
      settle();
    }
    return out;
  }

  // One measure on one night. state: usual / above / below, learning (too few earlier nights to know his usual) or
  // missing (no reading that night; `last` is the newest one before it, if any). bit: above or below, but by no more
  // than two spreads (a bit off, not off). `value`, `lo` and `hi` are rounded as shown, and judged as shown, so the words never
  // contradict the numbers. swing: how many spreads from his usual; lo2, hi2: where a bit off ends (#72).
  function measure(m, by, night, all, usual = baselines(by, night, all)) {
    const b = usual[m.id];
    if (!b) {
      for (let i = 1; i <= NIGHTS; i++) if (read(m, by[back(night, i)])) return { m, state: 'missing', last: measure(m, by, back(night, i), all) };
      return { m, state: 'missing', last: null };
    }
    const { r, before } = b, k = 10 ** m.digits, round = v => Math.round(v * k) / k || 0;
    const out = { m, date: night, source: r.source, nights: b.count };
    if (b.count < MIN_NIGHTS) return Object.assign(out, { state: 'learning', value: round(r.v), absolute: !!r.absolute, need: MIN_NIGHTS });
    const zero = r.absolute ? b.mid : 0, at = sds => round(b.mid + sds * b.sd - zero);
    const value = round(r.v - zero), mid = at(0), lo = at(-1);
    let hi = at(1);
    if (m.cap) {
      const most = round(m.cap - 1 / k);                               // the largest rise that may still be usual
      hi = Math.min(hi, round(mid + most));
      if (m.signed) hi = Math.min(hi, Math.max(mid, most));            // a temperature change is a rise by itself
    }
    const line = [r.v, ...before.slice(0, LINE - 1)].reverse().map(v => num(v) ? v - zero : null);
    // Direction: the newest three nights against the four before them, when each side has at least two
    const late = line.slice(-3).filter(num), early = line.slice(-7, -3).filter(num), step = late.length > 1 && early.length > 1 ? mean(late) - mean(early) : null;
    const state = value > hi ? 'above' : value < lo ? 'below' : 'usual';
    return Object.assign(out, { state, bit: state !== 'usual' && value >= at(-2) && value <= at(2), value, mid, sd: b.sd, lo, hi, lo2: at(-2), hi2: at(2), swing: Math.abs(r.v - b.mid) / b.sd, line,
      used: b.used.length, since: b.level.length < b.pool.length ? back(night, b.level[b.level.length - 1].i) : null,
      direction: step === null ? null : step > b.sd ? 'rising' : step < -b.sd ? 'falling' : 'steady' });
  }

  // The night to show: the picked day as it is; else the newest day whose night is in. A day that only has activity so
  // far, or whose night the wearable is still scoring, is not a night with missing readings yet.
  function nightOf(by, day, picked) {
    if (picked) return day;
    for (let i = 0; i <= NIGHTS; i++) {
      const iso = back(day, i), d = by[iso];
      if (!d) continue;
      if (MEASURES.some(m => read(m, d))) return iso;
      if (num((d.sleep || {}).asleep_h) && (d.readiness || {}).state !== 'pending') return iso;
    }
    return null;
  }
  const judge = (by, night, all) => { const usual = baselines(by, night, all); return MEASURES.map(m => measure(m, by, night, all, usual)); };
  function snapshot(by, day, picked, all) {
    const night = nightOf(by, day, picked), measures = night ? judge(by, night, all) : [];
    return { night, measures, trend: night ? trend(by, night, measures, all) : null };
  }

  // ---------- what one night's rows cannot say (#69): how long it has been off, and which way it is going ----------
  // A night is off with one reading well off towards strain, or two a bit off; a single one a bit off is ordinary noise.
  const strained = rows => rows.filter(r => r.state === STRAIN[r.m.id]);
  const isOff = rows => { const s = strained(rows); return s.length > 1 || s.some(r => !r.bit); };
  // How far towards strain the readings moved from night i + 1 to night i (0 = this one), in spreads per reading. Both
  // nights are held against this night's usual, on the readings they share; null when one that is off now was not read.
  const MOVED = 0.5;                                                   // less than this is about the same
  function moved(rows, i) {
    const known = rows.filter(r => r.line), at = (r, n) => r.line[r.line.length - 1 - n];
    const both = known.filter(r => num(at(r, i)) && num(at(r, i + 1)));
    if (!both.length || strained(known).some(r => !both.includes(r))) return null;
    const far = (r, n) => Math.max(0, (at(r, n) - r.mid) / r.sd * (r.m.strain === 'above' ? 1 : -1));
    return mean(both.map(r => far(r, i) - far(r, i + 1)));
  }
  // nights: nights off in a row up to this one (0 = this one is not off); after: nights off in a row just before it.
  // way: worse, better, same or null (not known) against the night before; better: for how many nights in a row.
  function trend(by, night, rows, all) {
    const off = isOff(rows), step = moved(rows, 0);
    let run = 0, better = 0;
    while (run < NIGHTS && isOff(judge(by, back(night, run + 1), all))) run++;
    for (let d = step; d !== null && d <= -MOVED; d = better < LINE - 1 ? moved(rows, better) : null) better++;
    return { nights: off ? run + 1 : 0, after: off ? 0 : run, better, way: step === null ? null : step >= MOVED ? 'worse' : better ? 'better' : 'same' };
  }

  const listed = xs => xs.length < 2 ? xs.join('') : xs.slice(0, -1).join(', ') + ' and ' + xs[xs.length - 1];
  const plain = r => r.m.id === 'hrv' ? 'HRV' : r.m.name.toLowerCase();
  // The headline: what is off first, then what is not known; "all" only when every measure was read and judged.
  function headline(rows) {
    const is = (...s) => rows.filter(r => s.includes(r.state)), off = is('above', 'below'), ok = is('usual'), gone = is('missing'), young = is('learning');
    const say = [];
    if (off.length) say.push('Outside your usual range: ' + listed(off.map(r => plain(r) + ' (' + r.state + ')')) + '.');
    else if (ok.length === rows.length) say.push('All ' + rows.length + ' readings are in your usual range.');
    else if (ok.length) say.push('In your usual range: ' + listed(ok.map(plain)) + '.');
    if (gone.length) say.push('No reading: ' + listed(gone.map(plain)) + '.');
    if (young.length) say.push('Still learning your usual ' + listed(young.map(plain)) + '.');
    return say.join(' ');
  }

  // The middle of his normal nights before this one, for the other cards; null while still learning or without a reading
  function usualOf(id, by, night, all) { const b = baselines(by, night, all)[id]; return b && num(b.mid) ? b.mid : null; }

  const H = { MEASURES, STRAIN, usualOf, measure, nightOf, snapshot, strained, headline, listed };
  if (typeof module === 'object' && module.exports) module.exports = H; else root.HealthSnapshot = H;
})(typeof window !== 'undefined' ? window : globalThis);

// ---------- the strip above the panels ----------
const SNAP_STATE = { usual: ['In usual range', 'c-hi'], learning: ['Still learning', ''], missing: ['No reading', ''] };
// The word and the square of one reading. Red is for well off on the side of strain; an unusually good night is not an alarm.
const snapState = r => SNAP_STATE[r.state] || (r.bit ? ['A bit off, ' + r.state, 'c-md'] : ['Off, ' + r.state, r.state === r.m.strain ? 'c-lo' : 'c-md']);
const SNAP_DIR = { rising: '\u2197 Rising over 7 nights', falling: '\u2198 Falling over 7 nights', steady: '\u2192 Steady over 7 nights' };

// app.js calls this whenever it draws the day: a sync, a picked day, a changed source.
function renderSnapshot(iso) {
  const box = el('snapshot');
  box.hidden = false;                 // always part of the four tabs now (#43, #45), not gated by #39's own switch
  const S = window.HealthSnapshot.snapshot(BY, iso, !!sel, EVERY), today = localIso(new Date());
  const old = !sel && S.night && S.night < addDays(today, -1);     // nothing new for days: shown, but never as today's state
  const head = h('h2', 'hl-title'), list = h('ul', 'hl-snap');
  head.append(h('span', 'tname', 'Snapshot'), ' ', h('span', 'tgloss', S.night ? dayName(S.night) : 'no readings yet'));
  if (tabbed()) {                                      // the takeaway (takeaway.js), then one row per reading (tabs.js)
    const late = isOlder('night');                     // the banner says it is not last night's (waiting.js), so the card is a past night's
    const when = sel || late && !old ? 'picked' : old ? 'old' : S.night && S.night < today ? 'waiting' : 'today';
    const T = HealthTakeaway.snapshot(S, when, S.night && dayName(S.night));
    if (late) Object.assign(T, { cls: 'is-older', chip: T.chip || dayName(S.night) });
    box.replaceChildren(head, takeCard(T), snapRows(S, iso, old || late), ...(EVERY ? snapNights(S) : []));
    box.classList.toggle('is-older', late);
    return inkTakes();
  }
  let text = S.night ? window.HealthSnapshot.headline(S.measures) : 'No overnight readings in the last 30 days.';
  if (old) text = 'No new readings since ' + dayName(S.night) + '. That night: ' + text;
  else if (!sel && S.night && S.night < today) text = 'Nothing from last night yet, so this is ' + dayName(S.night).toLowerCase() + '. ' + text;
  list.append(balanceTile(iso), ...S.measures.map(r => measureTile(r, old)));
  box.replaceChildren(head, h('p', 'hl-say', text), list,
    h('small', 'hl-snap-note', 'Usual is your own range over your normal nights in the 30 before, from the same wearable. Not a diagnosis.'));
}
function snapTile(cls, name, value, unit, chip) {
  const li = h('li', 'hl-snap-tile ' + cls), val = h('div', 'hl-snap-val');
  val.append(h('b', '', value)); if (unit) val.append(' ', h('small', '', unit));
  li.append(h('span', 'hl-snap-name', name), val); if (chip) li.append(h('span', 'hl-snap-chip', chip));
  return li;
}
// Activity against recovery, in the same words and colour as the Activity card
function balanceTile(iso) {
  const d = rec4(iso) || {}, A = focusOf('activity', d, !!sel), R = focusOf('recovery', d, !!sel);
  const li = snapTile('hl-snap-both ' + SCALE.activity.cls(d), 'Activity vs recovery', A.value, A.of, A.chip);
  li.querySelector('.hl-snap-val').append(' ', h('small', '', 'vs'), ' ', h('b', '', R.value), ' ', h('small', '', 'recovery'));
  const scored = d.readiness_date && d.readiness_date !== iso && num(recov(d)) ? ', recovery ' + dayName(d.readiness_date) : '';
  li.append(h('small', '', A.say), h('small', 'hl-snap-date', dayName(iso) + scored));
  return li;
}
// A change carries its sign (+0.4, −0.2); a temperature shown as it is (no usual to compare with yet) does not
function snapNum(r, v) {
  const sign = r.m.signed && !r.absolute;
  return (sign ? (v > 0 ? '+' : v < 0 ? '\u2212' : '') : '') + (sign ? Math.abs(v) : v).toFixed(r.m.digits);
}
function measureTile(r, old) {
  const m = r.m;
  const [word, colour] = snapState(r), gone = r.state === 'missing';
  const li = snapTile((old ? '' : colour) + (gone ? ' is-missing' : ''), r.absolute ? 'Wrist temperature' : m.name, gone ? DASH : snapNum(r, r.value), gone ? '' : m.unit, word);
  if (gone) {
    const L = r.last;
    li.append(h('small', '', L ? 'Last: ' + snapNum(L, L.value) + ' ' + m.unit + ', ' + dayName(L.date) : 'Not sent by your wearable in the last 30 days'));
    return li;
  }
  if (r.state === 'learning') li.append(h('small', '', r.nights + ' of ' + r.need + ' nights'));
  else li.append(h('small', '', 'Usual ' + snapNum(r, r.lo) + ' to ' + snapNum(r, r.hi)), snapLine(r), h('small', '', SNAP_DIR[r.direction] || 'Too few nights for a direction'));
  li.append(h('small', 'hl-snap-date', dayName(r.date) + (r.source && r.source !== (BY[r.date] || {}).source ? ', from ' + srcName(r.source) : '')));
  return li;
}
// Two weeks as a thin line over the usual range; a night without a reading is a gap, never a guess
function snapLine(r) {
  const W = 120, H = 28, ys = r.line.filter(num), lo = Math.min(r.lo, ...ys), hi = Math.max(r.hi, ...ys);
  const x = i => 3 + (W - 6) * i / (r.line.length - 1), y = v => H - 3 - (H - 6) * (v - lo) / (hi - lo || 1);
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, class: 'hl-snap-line', 'aria-hidden': 'true' });
  svg.append(s('rect', { x: 0, width: W, y: y(r.hi), height: y(r.lo) - y(r.hi), rx: 2 }));
  let run = [];
  const draw = () => { if (run.length > 1) svg.append(s('polyline', { points: run.join(' ') })); else if (run.length) svg.append(s('circle', { cx: run[0].split(',')[0], cy: run[0].split(',')[1], r: 1 })); run = []; };
  r.line.forEach((v, i) => num(v) ? run.push(x(i) + ',' + y(v)) : draw()); draw();
  svg.append(s('circle', { cx: x(r.line.length - 1), cy: y(r.line[r.line.length - 1]), r: 2.6 }));
  return svg;
}
