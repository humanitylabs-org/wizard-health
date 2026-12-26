'use strict';
// Blood results (#22): biological age (PhenoAge) next to real age, each marker over time in the
// same green / yellow / red as the rest of Health, and what to ask the lab for. Results come from a lab report the owner
// drops in (a PDF is read here; a photo is read by the agent), pasted report text, or one value typed by hand. Every
// row read from a report waits for the owner to check it and tap Save.
// Uses app.js's helpers (el, h, s, api, say, openSheet, closeSheet, setMetric, METRIC, app).
let B = null, BLOOD_ASKED = false;
const BCLS = { green: 'c-hi', yellow: 'c-md', red: 'c-lo', grey: '' };
const BWORD = { green: 'in the usual range', yellow: 'borderline', red: 'outside the usual range', grey: 'no result yet' };
const fmtV = v => Math.abs(v) >= 100 ? String(Math.round(v)) : String(Math.round(v * 100) / 100);
const fmtD = iso => new Date(iso + 'T12:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
const todayIso = () => { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };

async function loadBlood() {
  try { B = await api('api/blood'); } catch (e) { B = null; }
  BLOOD_ASKED = true;
  showBlood();
}
function showBlood() {
  const gone = !B && tabbed() && BLOOD_ASKED;        // with tabs the Blood tab is always there, so it says why it is empty
  el('blood').hidden = !B && !gone;
  bloodTab().hidden = !B && !tabbed();
  if (!B && METRIC === 'blood' && !tabbed()) setMetric('activity');
  if (gone) el('blood').replaceChildren(h('p', 'hl-note', 'Could not load your blood results. Reload Health to try again.'));
  if (B) renderBlood();
}
// Narrow windows: a third button in the bottom bar, hidden until the results are here (the page has two without it).
const bloodTab = () => tabButton('blood', 'Blood');
function useBlood(r) { if (r && r.blood) { B = r.blood; renderBlood(); } }

function renderBlood() {
  const box = el('blood');
  const head = h('h2', 'hl-title'); head.append(h('span', 'tname', 'Blood'), ' ', h('span', 'tgloss', 'lab results'));
  const parts = [head, ageCard()];
  if (B.to_check.length) parts.push(checkBlock());
  const waiting = B.reports.filter(r => r.state === 'needs_reading');
  if (waiting.length) parts.push(waitBlock(waiting));
  if (quietOn()) { parts.splice(1, 1); parts.push(...bloodRows()); }   // tabs.js
  else {
    parts.push(actions());
    if (!B.has_results) parts.push(labList(true));
    parts.push(markerList());
  }
  box.replaceChildren(...parts);
  const card = box.querySelector('.hl-bage');
  if (card && typeof inkFor === 'function') card.dataset.on = inkFor(card);
  inkTakes();
}

// ---------- the headline: biological age next to real age ----------
function ageCard() {
  const a = B.biological_age, c = h('section', 'hl-focus hl-bage');
  if (a.available) {
    c.classList.add(a.difference <= 0 ? 'c-hi' : a.difference <= 5 ? 'c-md' : 'c-lo');
    const v = h('div', 'hl-fval'); v.append(h('b', 'fnum', String(Math.round(a.biological_age))), h('small', '', 'biological age'));
    const diff = Math.abs(a.difference) < 0.5 ? 'the same as your real age' : Math.abs(a.difference).toFixed(1) + (a.difference < 0 ? ' years younger' : ' years older') + ' than your real age';
    c.append(v, h('p', 'hl-say', 'Biological age ' + Math.round(a.biological_age) + ' \u00b7 real age ' + Math.round(a.real_age) + ': ' + diff + '.'),
      h('small', 'hl-bnote', 'From your results up to ' + fmtD(a.date) + ' (PhenoAge, from nine blood markers and your age).'));
  } else {
    const v = h('div', 'hl-fval'); v.append(h('b', 'fnum', '\u2013'), h('small', '', 'biological age'));
    c.append(v, h('p', 'hl-say', a.text));
  }
  c.append(...combinedLines());
  if (!B.birth_date) c.append(birthForm());
  else { const b = h('button', 'hl-expand hl-bchange', 'Birth date ' + fmtD(B.birth_date)); b.type = 'button'; b.onclick = () => b.parentNode.append(birthForm()); c.append(b); }
  return c;
}
// #28: biological age as the mean of PhenoAge and the VO2max age (Fitness), each part shown, the mean only with both.
function combinedLines() {
  const x = B.combined_age;
  if (!x || !num(x.vo2max_age)) return [];
  const parts = (num(x.phenoage) ? 'PhenoAge ' + Math.round(x.phenoage) + ' \u00b7 ' : '') + 'VO2max age ' + Math.round(x.vo2max_age);
  return [h('p', 'hl-say hl-bcomb', x.available ? 'Combined biological age ' + Math.round(x.age) + ': the mean of ' + parts.replace(' \u00b7 ', ' and ') + '.' : parts + ' (from Fitness).')];
}
function birthForm() {
  const f = h('form', 'hl-bbirth'); f.noValidate = true;
  const i = h('input', 'wz-field'); i.type = 'date'; i.name = 'birth_date'; i.max = todayIso(); i.value = B.birth_date || '';
  const l = h('label', '', 'Your birth date'); l.append(h('small', '', 'asked once, for your real age'), i);
  const b = h('button', 'wz-button hl-sm', 'Save'); b.type = 'submit';
  f.append(l, b);
  f.onsubmit = async e => { e.preventDefault(); try { useBlood(await api('api/blood/birth', { birth_date: i.value })); say('Saved.', 'note'); } catch (err) { say(err.message, 'error'); } };
  return f;
}

// ---------- rows read from a report or by the agent, waiting for the owner ----------
function markerSelect(value) {
  const sel = h('select', 'wz-field'); sel.name = 'marker';
  for (const m of B.markers) { const o = h('option', '', m.name); o.value = m.id; if (m.id === value) o.selected = true; sel.append(o); }
  return sel;
}
function unitSelect(marker, sel) {
  sel.replaceChildren(...(B.units[marker] || []).map(u => { const o = h('option', '', u.label); o.value = u.id; return o; }));
}
function checkBlock() {
  const sec = h('section', 'hl-bcheck');
  sec.append(h('h3', '', 'Check these results'), h('p', 'hl-note', 'Read from your report. Fix anything that is wrong, then tap Save. Nothing counts until you do.'));
  const rows = [];
  for (const r of B.to_check) {
    const row = h('div', 'hl-brow-edit');
    const mk = markerSelect(r.marker), v = h('input', 'wz-field'); v.type = 'number'; v.step = 'any'; v.inputMode = 'decimal'; v.value = fmtV(r.value); v.setAttribute('aria-label', 'Value');
    const u = h('span', 'hl-bunit', r.unit), d = h('input', 'wz-field'); d.type = 'date'; d.value = r.date; d.max = todayIso(); d.setAttribute('aria-label', 'Test date');
    mk.onchange = () => { u.textContent = (B.markers.find(m => m.id === mk.value) || {}).unit || ''; };
    const x = h('button', 'wz-button secondary hl-sm', 'Remove'); x.type = 'button';
    const item = { id: r.id, mk, v, d, row, gone: false };
    x.onclick = () => { item.gone = !item.gone; row.classList.toggle('is-gone', item.gone); x.textContent = item.gone ? 'Keep' : 'Remove'; };
    const val = h('span', 'hl-bval'); val.append(v, u);
    row.append(mk, val, d, x);
    if (r.raw) row.append(h('small', 'hl-note', 'Read as ' + r.raw));
    rows.push(item); sec.append(row);
  }
  const act = h('div', 'hl-log-act');
  const save = h('button', 'wz-button', 'Save'); save.type = 'button';
  const drop = h('button', 'wz-button secondary', 'Discard all'); drop.type = 'button';
  save.onclick = async () => {
    const keep = rows.filter(x => !x.gone);
    save.disabled = true;
    try {
      const r = await api('api/blood/check', { save: keep.map(x => ({ id: x.id, marker: x.mk.value, value: Number(x.v.value), unit: (B.markers.find(m => m.id === x.mk.value) || {}).unit, date: x.d.value })),
        drop: rows.filter(x => x.gone).map(x => x.id) });
      useBlood(r); say('Saved ' + r.saved + (r.saved === 1 ? ' result.' : ' results.'), 'note');
    } catch (err) { say(err.message, 'error'); save.disabled = false; }
  };
  drop.onclick = async () => {
    if (drop.dataset.sure !== '1') { drop.dataset.sure = '1'; drop.textContent = 'Discard them all?'; return; }
    try { useBlood(await api('api/blood/check', { save: [], drop: rows.map(x => x.id) })); say('Discarded.', 'note'); } catch (err) { say(err.message, 'error'); }
  };
  act.append(save, drop); sec.append(act);
  return sec;
}

// ---------- photos (and scanned PDFs) the agent reads ----------
function waitBlock(list) {
  const sec = h('section', 'hl-bcheck');
  for (const r of list) {
    const row = h('div', 'hl-bwait');
    const t = h('span', 'hl-src-main'); t.append(h('b', '', r.name), h('small', '', 'Health cannot read this one by itself. Your Wizard can.'));
    row.append(t);
    const a = h('span', 'hl-src-act');
    const ask = h('button', 'wz-button hl-sm', 'Ask Wizard to read it'); ask.type = 'button'; ask.onclick = () => askWizard(r);
    const del = h('button', 'wz-button secondary hl-sm', 'Delete'); del.type = 'button';
    del.onclick = async () => { try { useBlood(await api('api/blood/delete', { report: r.id })); } catch (err) { say(err.message, 'error'); } };
    a.append(ask, del); row.append(a); sec.append(row);
  }
  return sec;
}
function askWizard(r) {
  const msg = `Please read my lab report "${r.name}" in Health (report ${r.id}) with health_blood_report and add the results with health_blood_add, so I can check them in Health.`;
  const nav = window.WizardApp && WizardApp.nav;
  if (nav && typeof nav.openContextDraft === 'function') {
    try {
      const got = nav.openContextDraft({ id: ('blood-' + r.id).slice(0, 128), title: 'Health: lab report ' + r.name.slice(0, 120), message: msg });
      if (got && got.kind === 'unsent-draft' && got.sent === false) { say('Draft opened in Chats. Send it and your Wizard reads the report. Nothing sent yet.', 'note'); return; }
    } catch (e) {}
  }
  say('In Chats, ask your Wizard: "Read my lab report in Health and add the results."', 'note');
}

// ---------- adding results ----------
function actions() {
  const row = h('div', 'hl-log-act hl-bact');
  const up = h('button', 'wz-button', 'Add a lab report'); up.type = 'button'; up.onclick = () => { closeSheet(); const f = el('labfile'); f.value = ''; f.click(); };
  const one = h('button', 'wz-button secondary', 'Add a value'); one.type = 'button'; one.onclick = () => openAddValue();
  const paste = h('button', 'wz-button secondary', 'Paste report text'); paste.type = 'button'; paste.onclick = openPaste;
  const lab = h('button', 'wz-button secondary', 'What to ask the lab for'); lab.type = 'button'; lab.onclick = () => openSheet('What to ask the lab for', [labList(false)], 'lab');
  row.append(up, one, paste, lab);
  return row;
}
const LAB_TYPES = { pdf: 'application/pdf', jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', webp: 'image/webp', heic: 'image/heic', heif: 'image/heif', gif: 'image/gif' };
el('labfile').onchange = async () => {
  const file = el('labfile').files[0]; if (!file) return;
  const kind = file.type || LAB_TYPES[(file.name.split('.').pop() || '').toLowerCase()] || '';
  if (!kind) { say('Send a PDF or a photo.', 'error'); return; }
  if (file.size > 15 * 1024 * 1024) { say('That file is too big (15 MB at most).', 'error'); return; }
  say('Reading ' + file.name + '\u2026', 'note');
  try {
    const r = await fetch('api/blood/upload?name=' + encodeURIComponent(file.name.slice(0, 120)), { method: 'POST', headers: { 'Content-Type': kind }, body: file });
    let body = {}; try { body = await r.json(); } catch (e) {}
    if (!r.ok) throw new Error(body.error || 'Health could not take that file. Try again.');
    useBlood(body);
    say(body.found ? 'Found ' + body.found + (body.found === 1 ? ' result' : ' results') + '. Check them and tap Save.' : 'Saved. Tap "Ask Wizard to read it" and your Wizard reads it.', 'note');
    el('blood').scrollIntoView({ block: 'start' });
  } catch (err) { say(err.message, 'error'); }
};
function openAddValue(marker) {
  const form = h('form', 'hl-log'); form.noValidate = true;
  const mk = markerSelect(marker || 'albumin'), unit = h('select', 'wz-field'); unit.name = 'unit'; unitSelect(mk.value, unit);
  mk.onchange = () => unitSelect(mk.value, unit);
  const v = h('input', 'wz-field'); v.type = 'number'; v.step = 'any'; v.inputMode = 'decimal'; v.name = 'value'; v.placeholder = 'e.g. 4.5';
  const d = h('input', 'wz-field'); d.type = 'date'; d.name = 'date'; d.value = todayIso(); d.max = todayIso();
  const lab = (t, i, s2) => { const l = h('label', '', t); if (s2) l.append(h('small', '', s2)); l.append(i); return l; };
  const act = h('div', 'hl-log-act'), save = h('button', 'wz-button', 'Save'); save.type = 'submit'; act.append(save);
  form.append(lab('Marker', mk), lab('Value', v), lab('Unit', unit, 'as printed on your report; Health converts it'), lab('Test date', d), act);
  form.onsubmit = async e => {
    e.preventDefault(); save.disabled = true;
    try { useBlood(await api('api/blood', { rows: [{ marker: mk.value, value: Number(v.value), unit: unit.value, date: d.value }] })); closeSheet(); say('Saved.', 'note'); }
    catch (err) { say(err.message, 'error'); save.disabled = false; }
  };
  openSheet('Add a value', [form], 'log');
}
function openPaste() {
  const form = h('form', 'hl-log'); form.noValidate = true;
  const t = h('textarea', 'wz-field hl-bpaste'); t.name = 'text'; t.rows = 8; t.placeholder = 'Copy the results from your lab report or patient portal and paste them here.';
  const act = h('div', 'hl-log-act'), go = h('button', 'wz-button', 'Read it'); go.type = 'submit'; act.append(go);
  form.append(t, act);
  form.onsubmit = async e => {
    e.preventDefault(); go.disabled = true;
    try {
      const r = await api('api/blood/text', { text: t.value });
      useBlood(r); closeSheet();
      if (quietOn()) el('blood').scrollIntoView({ block: 'start' });      // Add results sits below the rows to check
      say(r.found ? 'Found ' + r.found + (r.found === 1 ? ' result' : ' results') + '. Check them and tap Save.' : 'No results found in that text. Try Add a value.', r.found ? 'note' : 'error');
    } catch (err) { say(err.message, 'error'); go.disabled = false; }
  };
  openSheet('Paste report text', [form], 'log');
}

// ---------- what to ask the lab for ----------
function labList(inline) {
  const L = B.lab_list, sec = h('section', 'hl-blab');
  if (inline) sec.append(h('h3', '', 'No blood results yet? Ask any lab for:'));
  const ol = h('ul', 'hl-blab-core'); for (const x of L.core) ol.append(h('li', '', x)); sec.append(ol);
  sec.append(h('p', 'hl-blab-fast', L.fast), h('p', 'hl-note', L.why));
  const opt = h('p', 'hl-blab-opt'); opt.append(h('b', '', 'If you can, also: '), L.optional.join(', ') + '.'); sec.append(opt);
  return sec;
}

// ---------- every marker: plain gloss, latest value, a small trend, its colour ----------
function trend(m) {
  const pts = m.history; if (pts.length < 2) return null;
  const W = 96, H = 26, vs = pts.map(p => p.value), lo = Math.min(...vs), hi = Math.max(...vs), span = hi - lo || 1;
  const t0 = Date.parse(pts[0].date), t1 = Date.parse(pts[pts.length - 1].date), ts = t1 - t0 || 1;
  const xy = pts.map(p => [3 + (W - 6) * (Date.parse(p.date) - t0) / ts, H - 4 - (H - 8) * (p.value - lo) / span]);
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, class: 'hl-btrend', role: 'img', 'aria-label': m.name + ' over ' + pts.length + ' tests' });
  svg.append(s('polyline', { points: xy.map(p => p.join(',')).join(' '), fill: 'none', stroke: 'currentColor', 'stroke-width': '1.5' }));
  xy.forEach((p, i) => { const c = s('circle', { cx: p[0], cy: p[1], r: '3', class: 'hl-bdot ' + BCLS[pts[i].colour] }); svg.append(c); });
  return svg;
}
function markerList() {
  const ul = h('ul', 'hl-bmarkers');
  const shown = B.markers.filter(m => m.core || m.latest);
  for (const m of shown) {
    const li = h('li', 'hl-bm');
    const dot = h('i', 'hl-bsq ' + BCLS[m.colour]); dot.title = BWORD[m.colour];
    const name = h('span', 'hl-src-main'); name.append(h('b', '', m.name + ' \u00b7 ' + m.gloss),
      h('small', '', m.latest ? fmtD(m.latest.date) + ' \u00b7 ' + BWORD[m.colour] + ' (' + m.usual + ')' : 'No result yet' + (m.core ? ' \u00b7 needed for biological age' : '')));
    const val = h('span', 'hl-bv'); if (m.latest) { val.append(h('b', '', fmtV(m.latest.value)), h('small', '', ' ' + m.unit)); } else val.append(h('small', '', m.unit));
    li.append(dot, name);
    const tr = trend(m); if (tr) li.append(tr);
    li.append(val);
    ul.append(li);
  }
  const p = h('p', 'hl-note', 'Green: in the usual healthy range. Yellow: borderline. Red: outside it. Grey: no result yet. Plain guidance only, not a diagnosis.');
  const wrap = h('div', ''); wrap.append(ul, p);
  return wrap;
}

loadBlood();
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadBlood(); });
