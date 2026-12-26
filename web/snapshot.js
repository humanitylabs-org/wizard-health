'use strict';
// Snapshot (switch `snapshot`, #39): what is outside the owner's usual range, at a glance. Resting heart rate, HRV, wrist
// temperature change and breathing rate for one night, each against his own nights before it, with the last week's
// direction and the date it was measured; activity against recovery beside them. A night without a reading says so and
// is never coloured. The maths is pure (tests run it in node); the drawing below uses app.js's helpers.
(function (root) {
  const NIGHTS = 30, MIN_NIGHTS = 7, LINE = 14, DAY = 86400000;
  // floor: the narrowest half-width of "usual", so a very steady person is not flagged for ordinary night-to-night noise
  const MEASURES = [
    { id: 'rhr', name: 'Resting heart rate', key: 'resting_hr_bpm', unit: 'bpm', digits: 0, floor: 3 },
    { id: 'hrv', name: 'Heart rate variability (HRV)', key: 'hrv_ms', unit: 'ms', digits: 0, floor: 5 },
    { id: 'temp', name: 'Wrist temperature change', key: 'skin_temp_delta_c', unit: '\u00b0C', digits: 1, floor: 0.3, signed: true },
    { id: 'breath', name: 'Breathing rate', key: 'respiratory_rate', unit: 'per min', digits: 1, floor: 0.7 },
  ];
  const num = v => typeof v === 'number' && Number.isFinite(v);
  const back = (iso, n) => new Date(Date.parse(iso + 'T12:00:00Z') - n * DAY).toISOString().slice(0, 10);
  const mean = xs => xs.reduce((a, b) => a + b, 0) / xs.length;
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

  // One measure on one night. state: usual / above / below, learning (too few earlier nights to know his usual) or
  // missing (no reading that night; `last` is the newest one before it, if any). `value`, `lo` and `hi` are rounded as
  // shown, and judged as shown, so the words never contradict the numbers.
  function measure(m, by, night) {
    const r = read(m, by[night]);
    if (!r) {
      for (let i = 1; i <= NIGHTS; i++) if (read(m, by[back(night, i)])) return { m, state: 'missing', last: measure(m, by, back(night, i)) };
      return { m, state: 'missing', last: null };
    }
    const at = i => { const x = read(m, by[back(night, i)]); return x && x.scale === r.scale ? x.v : null; };
    const before = []; for (let i = 1; i <= NIGHTS; i++) before.push(at(i));
    const base = before.filter(num), round = v => { const k = 10 ** m.digits; return Math.round(v * k) / k || 0; };
    const out = { m, date: night, source: r.source, nights: base.length };
    if (base.length < MIN_NIGHTS) return Object.assign(out, { state: 'learning', value: round(r.v), absolute: !!r.absolute, need: MIN_NIGHTS });
    // Usual: the median, give or take two robust standard deviations (one odd night does not widen it)
    const mid = median(base), half = Math.max(m.floor, 2 * 1.4826 * median(base.map(v => Math.abs(v - mid)))), zero = r.absolute ? mid : 0;
    const value = round(r.v - zero), lo = round(mid - half - zero), hi = round(mid + half - zero);
    const line = [r.v, ...before.slice(0, LINE - 1)].reverse().map(v => num(v) ? v - zero : null);
    // Direction: the newest three nights against the four before them, when each side has at least two
    const late = line.slice(-3).filter(num), early = line.slice(-7, -3).filter(num), step = late.length > 1 && early.length > 1 ? mean(late) - mean(early) : null;
    return Object.assign(out, { state: value > hi ? 'above' : value < lo ? 'below' : 'usual', value, mid: round(mid - zero), lo, hi, line,
      direction: step === null ? null : step > half / 2 ? 'rising' : step < -half / 2 ? 'falling' : 'steady' });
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
  function snapshot(by, day, picked) {
    const night = nightOf(by, day, picked);
    return { night, measures: night ? MEASURES.map(m => measure(m, by, night)) : [] };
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

  const H = { MEASURES, measure, snapshot, headline };
  if (typeof module === 'object' && module.exports) module.exports = H; else root.HealthSnapshot = H;
})(typeof window !== 'undefined' ? window : globalThis);

// ---------- the strip above the panels ----------
const SNAP_STATE = { usual: ['In usual range', 'c-hi'], above: ['Above usual', 'c-md'], below: ['Below usual', 'c-md'], learning: ['Still learning', ''], missing: ['No reading', ''] };
const SNAP_DIR = { rising: '\u2197 Rising over 7 nights', falling: '\u2198 Falling over 7 nights', steady: '\u2192 Steady over 7 nights' };

// app.js calls this whenever it draws the day: a sync, a picked day, a changed source.
function renderSnapshot(iso) {
  const box = el('snapshot');
  box.hidden = false;                 // always part of the four tabs now (#43, #45); #39's own switch no longer gates it
  const S = window.HealthSnapshot.snapshot(BY, iso, !!sel), today = localIso(new Date());
  const old = !sel && S.night && S.night < addDays(today, -1);     // nothing new for days: shown, but never as today's state
  const head = h('h2', 'hl-title'), list = h('ul', 'hl-snap');
  head.append(h('span', 'tname', 'Snapshot'), ' ', h('span', 'tgloss', S.night ? dayName(S.night) : 'no readings yet'));
  let text = S.night ? window.HealthSnapshot.headline(S.measures) : 'No overnight readings in the last 30 days.';
  if (old) text = 'No new readings since ' + dayName(S.night) + '. That night: ' + text;
  else if (!sel && S.night && S.night < today) text = 'Nothing from last night yet, so this is ' + dayName(S.night).toLowerCase() + '. ' + text;
  list.append(balanceTile(iso), ...S.measures.map(r => measureTile(r, old)));
  box.replaceChildren(head, h('p', 'hl-say', text), list,
    h('small', 'hl-snap-note', 'Usual is your own range over the 30 nights before, from the same wearable. Not a diagnosis.'));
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
  const goal = !tabbed();                              // with tabs the day's goal is said once, on the Activity card
  const li = snapTile('hl-snap-both ' + (goal ? SCALE.activity.cls(d) : ''), 'Activity vs recovery', A.value, A.of, goal ? A.chip : '');
  li.querySelector('.hl-snap-val').append(' ', h('small', '', 'vs'), ' ', h('b', '', R.value), ' ', h('small', '', 'recovery'));
  const scored = d.readiness_date && d.readiness_date !== iso && num(recov(d)) ? ', recovery ' + dayName(d.readiness_date) : '';
  if (goal) li.append(h('small', '', A.say));
  li.append(h('small', 'hl-snap-date', dayName(iso) + scored));
  return li;
}
// A change carries its sign (+0.4, −0.2); a temperature shown as it is (no usual to compare with yet) does not
function snapNum(r, v) {
  const sign = r.m.signed && !r.absolute;
  return (sign ? (v > 0 ? '+' : v < 0 ? '\u2212' : '') : '') + (sign ? Math.abs(v) : v).toFixed(r.m.digits);
}
// With tabs: how far from the owner's usual, then the range. A temperature change already is that distance.
function snapUsual(r) {
  const range = snapNum(r, r.lo) + ' to ' + snapNum(r, r.hi);
  if (!tabbed() || r.m.signed) return 'Usual ' + range;
  const off = Number((r.value - r.mid).toFixed(r.m.digits)), by = Math.abs(off).toFixed(r.m.digits);
  return (off ? (off > 0 ? '+' : '\u2212') + by + ' vs' : 'Same as') + ' your usual ' + snapNum(r, r.mid) + ' (' + range + ')';
}
function measureTile(r, old) {
  const m = r.m;
  const [word, colour] = SNAP_STATE[r.state], gone = r.state === 'missing';
  const li = snapTile((old ? '' : colour) + (gone ? ' is-missing' : ''), r.absolute ? 'Wrist temperature' : m.name, gone ? DASH : snapNum(r, r.value), gone ? '' : m.unit, word);
  if (gone) {
    const L = r.last;
    li.append(h('small', '', L ? 'Last: ' + snapNum(L, L.value) + ' ' + m.unit + ', ' + dayName(L.date) + (tabbed() && num(L.mid) ? '. ' + snapUsual(L) : '') : 'Not sent by your wearable in the last 30 days'));
    return li;
  }
  if (r.state === 'learning') li.append(h('small', '', r.nights + ' of ' + r.need + ' nights'));
  else li.append(h('small', '', snapUsual(r)), snapLine(r), h('small', '', SNAP_DIR[r.direction] || 'Too few nights for a direction'));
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
