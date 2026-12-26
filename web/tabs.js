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
    P.activity.q('hl-focus').after(el('fitness'));                    // Fitness right under the Activity card
    METRIC = 'snapshot';                                              // the tab Health opens on
  } else {
    tabButton('snapshot').remove(); el('screen').after(el('fitness'));
    el('screen').prepend(top); main.after(el('dock'));
    if (!TAB_OFF.includes(METRIC)) METRIC = 'activity';
  }
}
const TAB_OFF = ['activity', 'recovery', 'blood'];

// ---------- Fitness, under the Activity card: how fit the owner is now, dated on its own, and never a second goal ----------
function fitTiles() {
  const head = h('h2', 'hl-title'), list = h('ul', 'hl-snap'), v = FIT.vo2max, parts = [];
  head.append(h('span', 'tname', 'Fitness'), ' ', h('span', 'tgloss', FIT.to ? 'your latest, up to ' + short(FIT.to) : 'no readings yet'));
  list.append(vo2Tile(v), averageTile('Resting heart rate', FIT.resting_hr), averageTile('Heart rate variability (HRV)', FIT.hrv));
  if (v) parts.push(h('p', 'hl-note', v.note + (num(v.age) ? ' VO\u2082 max age compares it with the FRIEND registry medians for your age and sex.' : '')));
  if (v && (!FIT.sex || !FIT.birth_date)) parts.push(h('p', 'hl-note', 'Add this to see how it compares for your age:'), profileForm());
  else if (v) { const b = h('button', 'hl-expand hl-bchange', 'Compared with ' + (FIT.sex === 'male' ? 'men' : 'women')); b.type = 'button'; b.onclick = () => b.replaceWith(profileForm()); parts.push(b); }
  return [head, list, ...parts];
}
const noTile = name => { const li = snapTile('is-missing', name, DASH, '', 'No reading'); li.append(h('small', '', 'None in the last 30 days')); return li; };
function vo2Tile(v) {
  const name = 'VO\u2082 max';
  if (!v) return noTile(name);
  const li = snapTile('', name, String(v.value), v.unit, v.kind === 'measured' ? 'Measured' : 'Estimated');
  if (num(v.age)) li.append(h('small', '', 'VO\u2082 max age ' + Math.round(v.age) + (num(v.real_age) ? ' \u00b7 real age ' + Math.round(v.real_age) : '')));
  li.append(h('small', 'hl-snap-date', '30-day median, ' + count(v.days, 'reading', 'readings')));
  return li;
}
function averageTile(name, t) {
  if (!t || !num(t.avg30)) return noTile(name);
  const now = num(t.avg7), li = snapTile(now ? '' : 'is-missing', name, now ? String(Math.round(t.avg7)) : DASH, now ? t.unit : '', now ? '' : 'No reading this week');
  if (now) li.append(h('small', 'hl-snap-date', '7-day average'));
  li.append(h('small', '', '30-day average ' + Math.round(t.avg30) + ' ' + t.unit), trendLine(t));
  return li;
}

// ---------- Blood: every result as one short row, what is out of range first; a tap shows its history ----------
const count = (n, one, many) => n + ' ' + (n === 1 ? one : many);
const BSTATUS = { green: 'In range', yellow: 'Borderline', red: 'Out of range' };
function bloodRows() {
  const by = c => B.markers.filter(m => m.latest && m.colour === c), off = [...by('red'), ...by('yellow')];
  const left = h('div', 'hl-bcol'), right = h('div', 'hl-bcol'), top = h('div', 'hl-btop');
  top.append(h('p', 'hl-say', !B.has_results ? 'No blood results yet. Ask any lab for:' : off.length ? count(off.length, 'result needs', 'results need') + ' a look' : 'Every result is in range'));
  const add = h('button', 'wz-button hl-sm' + (B.has_results ? ' secondary' : ''), 'Add results'); add.type = 'button';
  add.onclick = () => openSheet('Add results', [actions()], 'lab');
  top.append(add); left.append(top);
  if (B.has_results) {
    const ul = h('ul', 'hl-bmarkers');
    ul.append(...[...off, ...by('green'), ...B.markers.filter(m => m.core && !m.latest)].map(bloodRow));
    left.append(ul, h('p', 'hl-note', 'Ranges are general adult ranges, so your lab\u2019s may differ. Not a diagnosis.'));
  } else left.append(labList(false));
  right.append(ageCard());
  return [left, right];
}
function bloodRow(m) {
  const li = h('li'), b = h('button', 'hl-brow'), name = h('span', 'hl-src-main'), val = h('span', 'hl-bv');
  const dot = h('i', 'hl-bsq ' + BCLS[m.colour]);
  name.append(h('b', '', m.name), h('small', '', 'Range ' + m.usual + ' \u00b7 ' + (m.latest ? fmtD(m.latest.date) : 'needed for biological age')));
  if (m.latest) val.append(h('b', '', fmtV(m.latest.value)), h('small', '', ' ' + m.unit));
  val.append(h('small', 'hl-bstat', m.latest ? BSTATUS[m.colour] : 'No result yet'));
  b.type = 'button'; b.onclick = () => openMarker(m);
  b.append(dot, name, val); li.append(b);
  return li;
}
function openMarker(m) {
  const rows = h('dl', 'hl-kv'), tr = trend(m), act = h('div', 'hl-log-act'), add = h('button', 'wz-button secondary', 'Add a value');
  fillRows(rows, [...m.history].reverse().map(p => [fmtD(p.date), fmtV(p.value) + ' ' + m.unit, BSTATUS[p.colour]]));
  add.type = 'button'; add.onclick = () => openAddValue(m.id); act.append(add);
  openSheet(m.name, [h('p', 'hl-note', cap(m.gloss) + '. Range: ' + m.usual + '.'), ...(tr ? [tr] : []), rows, act], 'lab');
}
