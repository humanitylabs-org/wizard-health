'use strict';
// Five tabs (switch `tabs`, #43): Snapshot, Activity, Recovery & Sleep, Fitness and Blood, one at a time in every window.
// The picker is the bottom bar the narrow window already has: wide windows get it across the top. Off, the page is as it
// was. Uses app.js's helpers; app.js calls layoutTabs() whenever it draws or its width changes.
const quietOn = () => !!(ST && ST.tabs);              // the switch: Blood is quiet, also before any wearable is connected
const tabbed = () => quietOn() && hasData();          // the five tabs: only once there are days to show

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
  el('metric').querySelector('[data-m="recovery"]').textContent = on ? 'Recovery &\u00a0Sleep' : 'Recovery & sleep';
  if (on) {
    el('metric').prepend(tabButton('snapshot', 'Snapshot'));
    el('metric').append(tabButton('fitness', 'Fitness'), tabButton('blood', 'Blood'));
    METRIC = 'snapshot';                                              // the tab Health opens on
  } else {
    for (const m of ['snapshot', 'fitness']) tabButton(m).remove();
    el('screen').prepend(top); main.after(el('dock'));
    if (!TAB_OFF.includes(METRIC)) METRIC = 'activity';
  }
}
const TAB_OFF = ['activity', 'recovery', 'blood'];

// ---------- Blood, as quiet as Activity: what needs attention first, everything else one tap away ----------
const foldsOpen = new Set();       // what the owner unfolded stays open when the page draws itself again
function fold(id, cls, summary, body) {
  const d = h('details', cls), s1 = h('summary'); s1.append(...summary);
  d.open = foldsOpen.has(id);
  d.ontoggle = () => { if (d.open) foldsOpen.add(id); else foldsOpen.delete(id); };
  d.append(s1, ...body);
  return d;
}
const count = (n, one, many) => n + ' ' + (n === 1 ? one : many);
function quietBlood() {
  const by = c => B.markers.filter(m => m.latest && m.colour === c), off = [...by('red'), ...by('yellow')], ok = by('green');
  const none = B.markers.filter(m => m.core && !m.latest), parts = [];
  if (B.has_results) {
    parts.push(h('p', 'hl-say', off.length ? count(off.length, 'result needs', 'results need') + ' a look' : 'Every result is in the usual range'));
    if (off.length) parts.push(markerFolds(off));
    if (ok.length) parts.push(fold('ok', 'hl-bfold', [ok.length + ' in the usual range'], [markerFolds(ok)]));
  } else parts.push(labList(true));
  if (none.length) parts.push(fold('none', 'hl-bfold', [none.length + ' without a result, needed for biological age'], [h('p', 'hl-note', none.map(m => m.name).join(', '))]));
  if (B.has_results) parts.push(h('p', 'hl-note', 'Yellow: borderline. Red: outside the usual range. Not a diagnosis.'));
  const add = h('button', 'wz-button' + (B.has_results ? ' secondary' : ''), 'Add results'); add.type = 'button';
  add.onclick = () => openSheet('Add results', [actions()], 'lab');
  const left = h('div', 'hl-bcol'), right = h('div', 'hl-bcol');
  left.append(quietAge()); right.append(...parts, add);
  return [left, right];
}
// The age card keeps its number and its sentence; how it was worked out and the birth date fold. A missing birth date is
// asked for right away, as it is without tabs.
function quietAge() {
  const c = ageCard();
  if (B.birth_date) {
    const rest = [...c.children].slice(2);
    c.append(fold('age', 'hl-bmore', ['Details'], rest));
  }
  return c;
}
function markerFolds(list) {
  const ul = h('ul', 'hl-bmarkers');
  for (const m of list) {
    const li = h('li'), dot = h('i', 'hl-bsq ' + BCLS[m.colour]), name = h('span', 'hl-src-main'), val = h('span', 'hl-bv');
    name.append(h('b', '', m.name)); if (m.colour !== 'green') name.append(h('small', '', BWORD[m.colour]));
    val.append(h('b', '', fmtV(m.latest.value)), h('small', '', ' ' + m.unit));
    const more = h('div', 'hl-bdet'), rows = h('dl', 'hl-kv'), tr = trend(m);
    more.append(h('p', 'hl-note', cap(m.gloss) + '. Usual: ' + m.usual + '.')); if (tr) more.append(tr);
    fillRows(rows, [...m.history].reverse().map(p => [fmtD(p.date), fmtV(p.value) + ' ' + m.unit]));
    more.append(rows);
    li.append(fold(m.id, 'hl-bd', [dot, name, val], [more])); ul.append(li);
  }
  return ul;
}
