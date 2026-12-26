'use strict';
// Four tabs (switch `tabs`, #43, #45): Snapshot, Activity & Fitness, Recovery & Sleep and Blood, one at a time in every window.
// The picker is the bottom bar the narrow window already has: wide windows get it across the top. Off, the page is as it
// was. Uses app.js's helpers; app.js calls layoutTabs() whenever it draws or its width changes.
const quietOn = () => !!(ST && ST.tabs);              // the switch: Blood is one list, also before any wearable is connected
const tabbed = () => quietOn() && hasData();          // the four tabs: only once there are days to show

// One button of the picker, made the first time it is asked for
function tabButton(m, text) {
  let b = el('metric').querySelector(`[data-m="${m}"]`);
  if (!b) {
    b = h('button', '', text); b.type = 'button'; b.setAttribute('role', 'radio'); b.dataset.m = m;
    b.setAttribute('aria-checked', String(METRIC === m)); b.onclick = () => setMetric(m);
    el('metric').append(b);
  }
  return b;
}

let tabsOn = false, drawnAs = 'false false';
function layoutTabs() {
  switchTabs();
  // blood.js and fitness.js load after the first draw from the cached copy; they show themselves then
  const as = quietOn() + ' ' + tabsOn;
  if (as === drawnAs) return;
  drawnAs = as;
  if (typeof showBlood === 'function') showBlood();
  if (typeof showFitness === 'function') showFitness();
}
function switchTabs() {
  const on = tabbed(), main = el('main'), top = document.querySelector('.hl-top');
  app.classList.toggle('hl-tabs', on);
  if (on) {
    const place = wide() ? 'beforebegin' : 'afterend', at = wide() ? 'previousElementSibling' : 'nextElementSibling';
    if (top.parentNode !== app) main.before(top);
    const dock = el('dock'), beside = wide() ? top : main;            // wide: tabs, day row, page; narrow: day row, page, tabs
    if (beside[at] !== dock) beside.insertAdjacentElement(place, dock);
  }
  if (on === tabsOn) return;
  tabsOn = on;
  el('metric').querySelector('[data-m="activity"]').textContent = on ? 'Activity &\u00a0Fitness' : 'Activity';
  el('metric').querySelector('[data-m="recovery"]').textContent = on ? 'Recovery &\u00a0Sleep' : 'Recovery & sleep';
  if (on) {
    el('metric').prepend(tabButton('snapshot', 'Snapshot'));
    el('metric').append(tabButton('blood', 'Blood'));
    METRIC = 'snapshot';                                              // the tab Health opens on
  } else {
    tabButton('snapshot').remove();
    el('screen').prepend(top); main.after(el('dock'));
    if (!TAB_OFF.includes(METRIC)) METRIC = 'activity';
  }
}
const TAB_OFF = ['activity', 'recovery', 'blood'];

// ---------- the rows under each takeaway: every value in the open, what is behind it one tap away ----------
// cls: the traffic light of the square, null for a value that has none
function valueRow(cls, name, sub, value, unit, status, open) {
  const li = h('li'), b = h('button', 'hl-brow'), left = h('span', 'hl-src-main'), val = h('span', 'hl-bv');
  left.append(h('b', '', name), h('small', '', sub));
  if (value) val.append(h('b', '', value), h('small', '', unit ? ' ' + unit : ''));
  if (status) val.append(h('small', 'hl-bstat', status));
  b.type = 'button'; b.onclick = open;
  if (cls !== null) b.append(h('i', 'hl-bsq ' + cls));
  b.append(left, val); li.append(b);
  return li;
}
const note = text => h('p', 'hl-note', text);
const count = (n, one, many) => n + ' ' + (n === 1 ? one : many);

// ---------- Snapshot: each overnight reading against the owner's usual, then activity against recovery ----------
function snapRows(S, iso, old) {
  const ul = h('ul', 'hl-bmarkers');
  ul.append(...S.measures.map(r => snapRow(r, old)), balanceRow(iso));
  return ul;
}
// How far from the owner's usual. A temperature change already is that distance.
function snapUsual(r) {
  if (r.m.signed) return 'Usual ' + snapNum(r, r.lo) + ' to ' + snapNum(r, r.hi);
  const off = Number((r.value - r.mid).toFixed(r.m.digits)), by = Math.abs(off).toFixed(r.m.digits);
  return (off ? (off > 0 ? '+' : '\u2212') + by + ' vs' : 'Same as') + ' your usual ' + snapNum(r, r.mid);
}
function snapRow(r, old) {
  const m = r.m, L = r.last, [word, colour] = SNAP_STATE[r.state], name = r.absolute ? 'Wrist temperature' : m.name, open = () => openReading(name, r);
  if (r.state === 'missing') return valueRow('', name, L ? 'Last: ' + snapNum(L, L.value) + ' ' + m.unit + ', ' + dayName(L.date) : 'Not sent by your wearable in the last 30 days', DASH, '', word, open);
  return valueRow(old ? '' : colour, name, (r.state === 'learning' ? r.nights + ' of ' + r.need + ' nights' : snapUsual(r)) + ' \u00b7 ' + dayName(r.date), snapNum(r, r.value), m.unit, word, open);
}
function openReading(name, r) {
  const d = r.state === 'missing' ? r.last : r, parts = [];
  if (d && d.line) parts.push(note('Your usual is ' + snapNum(d, d.lo) + ' to ' + snapNum(d, d.hi) + ' ' + r.m.unit + ', from the 30 nights before with the same wearable.'), snapLine(d),
    note((SNAP_DIR[d.direction] || 'Too few nights for a direction') + '. The line is the last two weeks, up to ' + short(d.date) + (d.source ? ', from ' + srcName(d.source) : '') + '.'));
  else parts.push(note(d ? 'Health needs ' + d.need + ' earlier nights to know your usual. It has ' + d.nights + '.' : 'Your wearable has not sent this in the last 30 days.'));
  openSheet(name, [...parts, note('Not a diagnosis.')], 'lab');
}
// The day's goal is said once, on the Activity card; a tap goes there
function balanceRow(iso) {
  const d = rec4(iso) || {}, A = focusOf('activity', d, !!sel), R = focusOf('recovery', d, !!sel);
  const scored = d.readiness_date && d.readiness_date !== iso && num(recov(d)) ? ', recovery ' + dayName(d.readiness_date) : '';
  return valueRow('', 'Activity vs recovery', dayName(iso) + scored, A.value, A.of, 'Recovery ' + R.value, () => setMetric('activity'));
}

// ---------- Fitness, under Activity: how fit the owner is now, dated on its own, and never a second goal ----------
function fitRows() {
  const head = h('h2', 'hl-title'), ul = h('ul', 'hl-bmarkers'), lead = h('div', 'hl-bcol'), v = FIT.vo2max;
  head.append(h('span', 'tname', 'Fitness'), ' ', h('span', 'tgloss', FIT.to ? 'your latest, up to ' + short(FIT.to) : 'no readings yet'));
  lead.append(takeCard(HealthTakeaway.fitness(FIT)));
  if (v && (!FIT.sex || !FIT.birth_date)) lead.append(profileForm());
  ul.append(vo2Row(v), averageRow('Resting heart rate', FIT.resting_hr, 'Lower usually means fitter.'), averageRow('Heart rate variability (HRV)', FIT.hrv, 'Higher is usually better.'));
  return [head, lead, ul];
}
const noRow = (name, why) => valueRow(null, name, 'None in the last 30 days', DASH, '', 'No reading', () => openSheet(name, [note(why)], 'lab'));
function vo2Row(v) {
  const name = 'VO\u2082 max';
  if (!v) return noRow(name, 'Your wearable has not sent a VO\u2082 max, or a heart rate to estimate it from.');
  return valueRow(null, name, '30-day median, ' + count(v.days, 'reading', 'readings'), String(v.value), v.unit, v.kind === 'measured' ? 'Measured' : 'Estimated', () => {
    const parts = [note(v.note)];
    if (num(v.age)) parts.push(note('VO\u2082 max age ' + Math.round(v.age) + (num(v.real_age) ? ', real age ' + Math.round(v.real_age) : '') + '. It compares your VO\u2082 max with the FRIEND registry medians for your age and sex.'));
    if (FIT.sex) {
      const b = h('button', 'hl-expand hl-bchange', 'Compared with ' + (FIT.sex === 'male' ? 'men' : 'women')); b.type = 'button';
      b.onclick = () => { const f = profileForm(); f.addEventListener('submit', closeSheet); b.replaceWith(f); };
      parts.push(b);
    }
    openSheet(name, parts, 'lab');
  });
}
function averageRow(name, t, gloss) {
  if (!t || !num(t.avg30)) return noRow(name, gloss);
  const now = num(t.avg7), usual = Math.round(t.avg30) + ' ' + t.unit;
  return valueRow(null, name, now ? '7-day average \u00b7 30-day ' + usual : '30-day average ' + usual, now ? String(Math.round(t.avg7)) : DASH, now ? t.unit : '', now ? '' : 'No reading this week',
    () => openSheet(name, [note(gloss + ' 30-day average ' + usual + '.'), trendLine(t), note('The line is the last 30 days.')], 'lab'));
}

// ---------- Blood: every result as one short row, what is out of range first; a tap shows its history ----------
const BSTATUS = { green: 'In range', yellow: 'Borderline', red: 'Out of range' };
function bloodRows() {
  const by = c => B.markers.filter(m => m.latest && m.colour === c), ul = h('ul', 'hl-bmarkers');
  const left = h('div', 'hl-bcol'), right = h('div', 'hl-bcol');
  const add = h('button', 'wz-button hl-sm hl-addres' + (B.has_results ? ' secondary' : ''), 'Add results'); add.type = 'button';
  add.onclick = () => openSheet('Add results', [actions()], 'lab');
  left.append(takeCard(HealthTakeaway.blood(B)), add);
  if (B.has_results) {
    ul.append(...[...by('red'), ...by('yellow'), ...by('green'), ...B.markers.filter(m => m.core && !m.latest)].map(bloodRow), ageRow());
    const never = B.markers.filter(m => !m.core && !m.latest).map(m => m.name);
    right.append(ul, note((never.length ? 'No result yet for ' + join(never) + '. ' : '') + 'Ranges are general adult ranges, so your lab\u2019s may differ. Not a diagnosis.'));
  } else { ul.append(ageRow()); right.append(labList(false), ul); }
  return [left, right];
}
const bloodRow = m => valueRow(BCLS[m.colour], m.name, 'Range ' + m.usual + ' \u00b7 ' + (m.latest ? fmtD(m.latest.date) : 'needed for biological age'),
  m.latest ? fmtV(m.latest.value) : '', m.latest ? m.unit : '', m.latest ? BSTATUS[m.colour] : 'No result yet', () => openMarker(m));
// Biological age is one more result: how it is worked out, the combined age and the birth date open with a tap
function ageRow() {
  const a = B.biological_age, by = a.available ? Math.round(Math.abs(a.difference)) : 0;
  return valueRow(null, 'Biological age', a.available ? 'Real age ' + Math.round(a.real_age) + ' \u00b7 ' + fmtD(a.date) : 'Tap to see what it needs', a.available ? String(Math.round(a.biological_age)) : DASH, '',
    !a.available ? 'Not yet' : by ? count(by, 'year ', 'years ') + (a.difference < 0 ? 'younger' : 'older') : 'Same as your age', () => {
      const c = ageCard();
      c.addEventListener('submit', closeSheet);
      openSheet('Biological age', [c], 'lab');
      c.dataset.on = inkFor(c);
    });
}
function openMarker(m) {
  const rows = h('dl', 'hl-kv'), tr = trend(m), act = h('div', 'hl-log-act'), add = h('button', 'wz-button secondary', 'Add a value');
  fillRows(rows, [...m.history].reverse().map(p => [fmtD(p.date), fmtV(p.value) + ' ' + m.unit, BSTATUS[p.colour]]));
  add.type = 'button'; add.onclick = () => openAddValue(m.id); act.append(add);
  openSheet(m.name, [h('p', 'hl-note', cap(m.gloss) + '. Range: ' + m.usual + '.'), ...(tr ? [tr] : []), rows, act], 'lab');
}
