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
  // step: how far one app's values must jump before they count as a new level.
  // cap: this far above usual is never shown as usual, however much the nights vary (#56).
  // strain: the side of usual a strained body moves to. either: the other side is no good sign, so it is off as well.
  const MEASURES = [
    { id: 'rhr', name: 'Resting heart rate', key: 'resting_hr_bpm', unit: 'bpm', digits: 0, floor: 2, step: 5, cap: 5, strain: 'above' },
    { id: 'hrv', name: 'Heart rate variability (HRV)', key: 'hrv_ms', unit: 'ms', digits: 0, floor: 4, step: 10, strain: 'below' },
    { id: 'temp', name: 'Wrist temperature change', key: 'skin_temp_delta_c', unit: '\u00b0C', digits: 1, floor: 0.2, step: 0.5, cap: 0.5, signed: true, strain: 'above', either: true },
    { id: 'breath', name: 'Breathing rate', key: 'respiratory_rate', unit: 'per min', digits: 1, floor: 0.5, step: 1.5, strain: 'above', either: true },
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
  // The newest level in one app's nights (newest first): those since the values stepped to it (a new app version, a new
  // sensor), or all of them when they never did. A new level counts after MIN_NIGHTS; one towards strain can also be a
  // long illness, so it has to last LONG nights before it is his new usual.
  function sinceStep(m, nights) {
    const vs = nights.map(n => n.v), now = [], then = [...vs].sort((a, b) => a - b);       // both kept sorted
    const place = (xs, v) => { let lo = 0, hi = xs.length; while (lo < hi) { const k = (lo + hi) >> 1; if (xs[k] < v) lo = k + 1; else hi = k; } return lo; };
    const middle = xs => (xs[(xs.length - 1) >> 1] + xs[xs.length >> 1]) / 2;
    let cut = 0, best = Infinity, strained = false;
    for (let k = 1; k <= vs.length - SIDE; k++) {
      const v = vs[k - 1];
      then.splice(place(then, v), 1); now.splice(place(now, v), 0, v);
      const a = middle(now), b = middle(then);
      if (k < SIDE || Math.abs(a - b) < m.step) continue;
      const rest = [...gaps(now, a), ...gaps(then, b)], total = sum(rest);
      if (total >= best || Math.abs(a - b) < 2 * 1.4826 * median(rest)) continue;
      best = total; cut = k; strained = (a > b ? 'above' : 'below') === m.strain;
    }
    if (!cut) return nights;
    const newer = nights.slice(0, cut), older = nights.slice(cut);
    return cut >= (strained ? LONG : MIN_NIGHTS) ? sinceStep(m, newer) : [...newer, ...sinceStep(m, older)];
  }
  // Every reading of one measure before this night, newest first
  function everyNight(m, night, past) {
    const nights = [];
    for (const iso of Object.keys(past).filter(d => d < night).sort().reverse()) {
      const x = read(m, past[iso]);
      if (x) nights.push(Object.assign(x, { i: Math.round((Date.parse(night) - Date.parse(iso)) / DAY) }));
    }
    return nights;
  }
  const settled = nights => { const older = nights.filter(n => n.i > LATEST); return older.length < MIN_NIGHTS ? nights : older; };
  // The middle and the spread of the normal ones among these nights; null when there are too few to know
  function levelOf(m, nights) {
    if (nights.length < MIN_NIGHTS) return null;
    const vs = settled(nights).map(n => n.v), { mid, sd } = robust(m, vs);
    return { mid: median(vs.filter(v => Math.abs(v - mid) <= 2 * sd)), sd };
  }
  // The nights on the scale of this one's reading (#77, #80). Two apps work the same strap's readings out differently, and
  // one app can change how it does; `since` is how many nights back this app's own level starts, if it stepped. Nights at
  // another level move by the gap between the two middles when it is more than the usual night-to-night spread, else a
  // normal night would look off. With too few nights to know a level, those are left out.
  // shifts: what moved and by how much, for the note: { source, by, before } (before: nights back, for the same app's own).
  function lineUp(m, r, nights, since) {
    if (nights.filter(n => n.scale === r.scale && n.i <= since).length < MIN_NIGHTS) since = Infinity;
    // A change of temperature has no level to move, so those this app worked out the old way are left out (#56)
    if (m.signed) return { nights: lineUpChange(r, nights.filter(n => n.scale !== r.scale || n.i <= since)), shifts: [] };
    const groups = new Map([[r.scale, []]]), shifts = [];
    for (const n of nights) {
      const key = n.scale === r.scale && n.i > since ? n.scale + ' before' : n.scale;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(n);
    }
    const [own, ...others] = groups.values(), to = levelOf(m, own), out = [...own];
    if (to) for (const g of others) {
      const at = levelOf(m, g);
      if (!at) continue;
      const by = Math.abs(at.mid - to.mid) > Math.max(at.sd, to.sd) ? to.mid - at.mid : 0;
      if (by) shifts.push({ source: g[0].source, by, before: g[0].scale === r.scale ? since : null });
      out.push(...g.map(n => ({ i: n.i, v: n.v + by })));
    }
    return { nights: out.sort((a, b) => a.i - b.i), shifts };
  }
  // A temperature itself and a change of it only compare once each is taken from its own middle
  function lineUpChange(r, nights) {
    const levels = {};
    const level = x => {
      if (!x.absolute) return 0;
      if (!(x.scale in levels)) { const vs = nights.filter(n => n.scale === x.scale).map(n => n.v); levels[x.scale] = vs.length < MIN_NIGHTS ? null : median(vs); }
      return levels[x.scale];
    };
    const own = level(r);
    if (own === null) return nights.filter(n => n.scale === r.scale);
    return nights.filter(n => level(n) !== null).map(n => ({ i: n.i, v: n.scale === r.scale ? n.v : n.v - level(n) + own }));
  }
  // Every measure read on this night, against every night before it from the same strap, on this one's scale. The newest
  // nights and any night on which something was off are left out, so being ill does not become usual; too few nights
  // without them: all count. all: source -> every night of the strap it reads; without it `by` is all there is.
  function baselines(by, night, all) {
    const out = {}, start = {};
    for (const m of MEASURES) {
      const r = read(m, by[night]);
      if (r) out[m.id] = { m, r, nights: everyNight(m, night, all ? all[r.source] || {} : by) };
    }
    // A step in one reading marks a change in how the app works them out, so its other readings start there too
    for (const { m, r, nights } of Object.values(out)) {
      const own = settled(nights.filter(n => n.scale === r.scale)), level = m.signed ? own : sinceStep(m, own);
      if (level.length < own.length) start[r.source] = Math.min(start[r.source] || Infinity, level[level.length - 1].i);
    }
    for (const b of Object.values(out)) {
      Object.assign(b, lineUp(b.m, b.r, b.nights, start[b.r.source] || Infinity));
      b.before = Array(NIGHTS).fill(null);
      for (const n of b.nights) if (n.i <= NIGHTS) b.before[n.i - 1] = n.v;
      b.count = b.nights.length; b.level = settled(b.nights);
    }
    const known = Object.values(out).filter(b => b.count >= MIN_NIGHTS);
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
      used: b.used.length, shifts: b.shifts.map(x => Object.assign({}, x, { before: x.before && back(night, x.before) })),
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
  // The readings off usual, as the rows judge them: temperature and breathing on either side, resting heart rate and HRV
  // only towards strain (a calmer heart is a good night). A night is off with one of them well off, or two a bit off; a
  // single one a bit off is ordinary noise (#83).
  const strained = rows => rows.filter(r => r.state === STRAIN[r.m.id]);
  const unwell = (m, state) => (state === 'above' || state === 'below') && (m.either || state === m.strain);
  const isOff = rows => { const s = rows.filter(r => unwell(r.m, r.state)); return s.length > 1 || s.some(r => !r.bit); };
  // Which readings moved from night i + 1 to night i (0 = this one), by how far each is from usual, in spreads. Both nights
  // are held against this night's usual, on the readings they share; one within usual on both did not move. way: worse or
  // better when most readings went that way (of all those read, or of those off usual when none went the other way), same
  // when none moved, else mixed. null: one that is off now was not read.
  const MOVED = 0.5;                                                   // no more than this is about the same
  function moved(rows, i) {
    const known = rows.filter(r => r.line), at = (r, n) => r.line[r.line.length - 1 - n];
    const both = known.filter(r => num(at(r, i)) && num(at(r, i + 1)));
    if (!both.length || known.some(r => unwell(r.m, r.state) && !both.includes(r))) return null;
    const side = (r, n) => { const v = Number(at(r, n).toFixed(r.m.digits)); return v > r.hi ? 'above' : v < r.lo ? 'below' : 'usual'; };
    const far = (r, n) => { const z = (at(r, n) - r.mid) / r.sd * (r.m.strain === 'above' ? 1 : -1); return r.m.either ? Math.abs(z) : Math.max(0, z); };
    const off = both.filter(r => [i, i + 1].some(n => unwell(r.m, side(r, n)))), moves = [];
    for (const r of off) {
      const by = far(r, i) - far(r, i + 1);
      if (Math.abs(by) > MOVED) moves.push({ id: r.m.id, way: by > 0 ? 'worse' : 'better', up: at(r, i) > at(r, i + 1) });
    }
    const most = way => { const n = moves.filter(x => x.way === way).length; return n * 2 > (n === moves.length ? off : both).length; };
    return { moves, way: most('worse') ? 'worse' : most('better') ? 'better' : moves.length ? 'mixed' : 'same' };
  }
  // nights: nights off in a row up to this one (0 = this one is not off); after: nights off in a row just before it.
  // way: worse, better, same, mixed or null (not known) against the night before; moves: the readings that moved; better:
  // for how many nights in a row.
  function trend(by, night, rows, all) {
    const off = isOff(rows), step = moved(rows, 0);
    let run = 0, better = 0;
    while (run < NIGHTS && isOff(judge(by, back(night, run + 1), all))) run++;
    for (let d = step; d && d.way === 'better'; d = better < LINE - 1 ? moved(rows, better) : null) better++;
    return { nights: off ? run + 1 : 0, after: off ? 0 : run, better, way: step && step.way, moves: step ? step.moves : [] };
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
    box.replaceChildren(head, takeCard(T), snapRows(S, iso, old || late), ...snapNights(S));
    box.classList.toggle('is-older', late);
    return inkTakes();
  }
  let text = S.night ? window.HealthSnapshot.headline(S.measures) : 'No overnight readings in the last 30 days.';
  if (old) text = 'No new readings since ' + dayName(S.night) + '. That night: ' + text;
  else if (!sel && S.night && S.night < today) text = 'Nothing from last night yet, so this is ' + dayName(S.night).toLowerCase() + '. ' + text;
  list.append(balanceTile(iso), ...S.measures.map(r => measureTile(r, old)));
  box.replaceChildren(head, h('p', 'hl-say', text), list,
    h('small', 'hl-snap-note', 'Usual is your own range over all your normal nights from the same wearable. Not a diagnosis.'));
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
