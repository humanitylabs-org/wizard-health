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
  const box = el('fitness');
  box.replaceChildren(...fitRows());      // tabs.js
  inkTakes();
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

// ---------- resting heart rate and HRV: the 30-day line, used by the Fitness rows (tabs.js) ----------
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
