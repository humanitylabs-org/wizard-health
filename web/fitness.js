'use strict';
// Fitness (#28): standard measures a doctor would recognise, worked out on the box from the wearable's raw data, never a
// proprietary score. VO2max (30-day median, a real one first, else the heart-rate estimate) with its VO2max age from the
// FRIEND registry medians, and resting heart rate and HRV (RMSSD) as 7-day averages with a 30-day line. Wide windows:
// under the three panels; narrow ones: under Recovery & sleep. Uses app.js's helpers (el, h, s, api, say, inkFor).
let FIT = null, FIT_ASKED = false;

async function loadFitness() {
  try { FIT = await api('api/fitness'); } catch (e) { FIT = null; }
  FIT_ASKED = true;
  showFitness();
}
function showFitness() {
  const box = el('fitness'), on = !!(FIT && FIT.available && (FIT.vo2max || num(FIT.resting_hr.avg30) || num(FIT.hrv.avg30)));
  const gone = !FIT && tabbed() && FIT_ASKED;        // with tabs Fitness is always there: it says what is missing (tabs.js)
  box.hidden = !on && !gone && !(FIT && tabbed());
  if (gone) box.replaceChildren(h('p', 'hl-note', 'Could not load your fitness. Reload Health to try again.'));
  else if (!box.hidden) renderFitness();
}
function useFitness(r) { if (r && r.fitness) { FIT = r.fitness; renderFitness(); if (typeof loadBlood === 'function') loadBlood(); } }

function renderFitness() {
  const box = el('fitness'), head = h('h2', 'hl-title');
  if (tabbed()) { box.replaceChildren(...fitRows()); inkTakes(); return; }      // tabs.js
  head.append(h('span', 'tname', 'Fitness'), ' ', h('span', 'tgloss', 'standard measures'));
  box.replaceChildren(head, vo2Card(), trendList());
  const card = box.querySelector('.hl-fit-vo2');
  if (card && typeof inkFor === 'function') card.dataset.on = inkFor(card);
}

// ---------- VO2max and its age ----------
function vo2Card() {
  const v = FIT.vo2max, c = h('section', 'hl-focus hl-fit-vo2'), val = h('div', 'hl-fval');
  if (!v) {
    val.append(h('b', 'fnum', '\u2013'), h('small', '', 'VO2max'));
    c.append(val, h('p', 'hl-say', 'No VO2max from your wearable yet.'));
    return c;
  }
  const age = num(v.age) ? Math.round(v.age) : null, real = num(v.real_age) ? Math.round(v.real_age) : null;
  if (age !== null && real !== null) c.classList.add(v.age <= v.real_age ? 'c-hi' : v.age - v.real_age <= 5 ? 'c-md' : 'c-lo');
  val.append(h('b', 'fnum', String(Math.round(v.value))), h('small', '', 'VO2max, ml/kg/min'));
  const say = age === null ? 'VO2max, 30-day median. Tell Health your sex to see your VO2max age.'
    : 'VO2max age ' + age + (real !== null ? ' \u00b7 real age ' + real : '') + '. VO2max ' + v.value + ', the median of 30 days.';
  c.append(val, h('p', 'hl-say', say),
    h('small', 'hl-bnote', v.note + ' VO2max age compares it with the FRIEND registry medians for your age and sex.'));
  if (!FIT.sex || !FIT.birth_date) c.append(profileForm());
  else { const b = h('button', 'hl-expand hl-bchange', 'Compared with ' + (FIT.sex === 'male' ? 'men' : 'women')); b.type = 'button'; b.onclick = () => c.append(profileForm()); c.append(b); }
  return c;
}
// Asked once: which norms to compare with (and the birth date Blood also uses, when it is missing).
function profileForm() {
  const f = h('form', 'hl-bbirth hl-fit-form'); f.noValidate = true;
  const sex = h('select', 'wz-field'); sex.name = 'sex';
  for (const [v, t] of [['', 'Choose'], ['male', 'Male'], ['female', 'Female']]) { const o = h('option', '', t); o.value = v; if (v === (FIT.sex || '')) o.selected = true; sex.append(o); }
  const l = h('label', '', 'Your sex'); l.append(h('small', '', 'for the age and sex norms'), sex);
  f.append(l);
  let bd = null;
  if (!FIT.birth_date) {
    bd = h('input', 'wz-field'); bd.type = 'date'; bd.name = 'birth_date';
    const lb = h('label', '', 'Your birth date'); lb.append(h('small', '', 'for your real age'), bd); f.append(lb);
  }
  const b = h('button', 'wz-button hl-sm', 'Save'); b.type = 'submit'; f.append(b);
  f.onsubmit = async e => {
    e.preventDefault();
    const body = { sex: sex.value }; if (bd && bd.value) body.birth_date = bd.value;
    try { useFitness(await api('api/fitness/profile', body)); say('Saved.', 'note'); } catch (err) { say(err.message, 'error'); }
  };
  return f;
}

// ---------- resting heart rate and HRV: plain clinical words and a 30-day line ----------
function trendList() {
  const ul = h('ul', 'hl-bmarkers hl-fit-trends');
  for (const [t, gloss] of [[FIT.resting_hr, 'lower is usually fitter'], [FIT.hrv, 'higher is usually better']]) {
    if (!num(t.avg30)) continue;
    const li = h('li', 'hl-bm'), name = h('span', 'hl-src-main');
    name.append(h('b', '', t.text), h('small', '', gloss + ' \u00b7 30-day average ' + Math.round(t.avg30) + ' ' + t.unit));
    li.append(name, trendLine(t)); ul.append(li);
  }
  return ul;
}
function trendLine(t) {
  const W = 96, H = 26, pts = t.series.map((p, i) => [i, p.value]).filter(p => num(p[1]));
  const lo = Math.min(...pts.map(p => p[1])), hi = Math.max(...pts.map(p => p[1])), span = hi - lo || 1;
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, class: 'hl-btrend', role: 'img', 'aria-label': t.text + ', last 30 days' });
  svg.append(s('polyline', { points: pts.map(p => [3 + (W - 6) * p[0] / 29, H - 4 - (H - 8) * (p[1] - lo) / span].join(',')).join(' '),
    fill: 'none', stroke: 'currentColor', 'stroke-width': '1.5' }));
  return svg;
}

loadFitness();
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadFitness(); });
