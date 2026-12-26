/*
 * Plan a set. A planned set is a list of tracks and a table of grades: how well each track mixes into
 * every other. The table comes with the plan, so clashes are known while a track is still in the hand.
 */

const planForm = $('#planner');

const crateSet = {
  steps: [],      // tracks in play order, each with the reason it follows the one before
  index: {},      // track id -> its row and column in the grades
  grades: [],
  curve: '',
  title: '',
  path: null,     // the playlist file it was saved to
  saved: '',      // the order that file has
  past: [],       // earlier orders, for Undo
  skipped: [],
  picked: null,   // tracks sent over from the Library
};
const PLAN_READOUT = 'Energy across the set';
const orderOf = steps => steps.map(step => step.id);

/** How one track mixes into the next: key and tempo, each 0 smooth, 1 careful or 2 clash. */
function graded(a, b) {
  const grade = Number(crateSet.grades[crateSet.index[a.id]]?.[crateSet.index[b.id]] ?? 0);
  return { key: Math.floor(grade / 3), tempo: grade % 3 };
}
const worst = ({ key, tempo }) => Math.max(key, tempo);
function mixWords({ key, tempo }) {
  return [key === 2 && 'Key clash', tempo === 2 && 'Tempo jump', key === 1 && 'Key stretch', tempo === 1 && 'Tempo stretch']
    .filter(Boolean).join(', ');
}

/* ---------- Asking for a set ---------- */

/* The energy shapes a set can follow: how far through the set (0 to 1) to how much energy (0 to 1). */
const SHAPES = {
  rising: x => x,
  peak: x => (x < 0.7 ? x / 0.7 : 1 - (x - 0.7) / 0.6),
  wave: x => 0.5 + 0.5 * Math.sin(2 * Math.PI * (1.5 * x - 0.25)),
  falling: x => 1 - x,
  flat: () => 0.5,
};
const SHAPE_SPINES = 64;
const curveLine = shape => Array.from({ length: 25 }, (_, n) => `${(2 + n * 1.5).toFixed(1)},${(16 - 12 * shape(n / 24)).toFixed(1)}`).join(' ');

$('#curves').insertAdjacentHTML('beforeend', `<div class="segments">${Object.entries(SHAPES).map(([name, shape], index) =>
  `<label><input type="radio" name="curve" value="${name}"${index ? '' : ' checked'}><svg viewBox="0 0 40 20" width="40" height="20" aria-hidden="true"><polyline points="${curveLine(shape)}"/></svg><span>${name}</span></label>`).join('')}</div>`);

/** Until a set is planned, an empty crate stands in the shape the Energy choice asks for. */
function planShape() {
  const shape = SHAPES[planForm.curve.value] || SHAPES.rising;
  const height = index => (0.16 + 0.84 * shape(index / (SHAPE_SPINES - 1))).toFixed(2);
  const spines = document.querySelectorAll('#set .crate.ghost i');
  if (spines.length) return spines.forEach((spine, index) => spine.style.setProperty('--h', height(index)));  // glide to the new shape
  $('#set').innerHTML = '<div class="empty-crate shape" aria-hidden="true">'
    + `<div class="tray"><div class="crate ghost">${Array.from({ length: SHAPE_SPINES }, (_, index) => `<i style="--i:${index};--h:${height(index)}"></i>`).join('')}</div>`
    + `<div class="ruler">${ruler(SHAPE_SPINES)}</div></div>`
    + '<div class="guide"><p class="caption">Your set follows this shape, with keys and tempos that mix.</p>'
    + '<p class="caption">Taller = more energy</p></div></div>';
}

let models = [];

/** What a set can be made from, and what can plan it. */
async function sourcesForPlan() {
  drawFrom();
  const [lists, planners] = await Promise.allSettled([api('/api/playlists'), api('/api/planners')]);
  if (lists.status === 'fulfilled') {
    library.lists = lists.value;
    drawFrom();
  }
  if (planners.status === 'fulfilled') {
    models = planners.value;
    let kept = planForm.planner.value;
    try { kept = localStorage.mixcratePlanner || kept; } catch {}
    planForm.planner.replaceChildren(...models.map(({ id, name, where }) => new Option(id === 'mixcrate' ? name : `${name} (${where})`, id)));
    planForm.planner.value = models.some(({ id }) => id === kept) ? kept : 'mixcrate';
    planForm.querySelector('.by').hidden = models.length < 2;
    drawPlanForm();
  }
}

function drawFrom() {
  const { from } = planForm;
  const { value } = from;
  const options = [new Option('Whole library', '')];
  if (crateSet.picked) options.push(new Option(`${count(crateSet.picked.length, 'track')} from the Library tab`, 'picked'));
  library.lists.forEach(list => options.push(new Option(`${list.title} (${list.ids.length})`, 'list:' + list.key)));
  options.push(new Option('A playlist link', 'link'));
  from.replaceChildren(...options);
  if (options.some(option => option.value === value)) from.value = value;
  drawPlanForm();
}

function drawPlanForm() {
  planForm.querySelector('.linked').hidden = planForm.from.value !== 'link';
  planForm.querySelector('.brief').hidden = planForm.planner.value === 'mixcrate';
}

planForm.addEventListener('change', event => {
  drawPlanForm();
  if (event.target === planForm.planner) try { localStorage.mixcratePlanner = planForm.planner.value; } catch {}
  /* Choosing another energy reshapes the empty crate. A planned set stays as it is until it is planned again. */
  if (event.target.name === 'curve' && $('#set .crate.ghost')) planShape();
});

$('#planthese').onclick = () => {
  crateSet.picked = library.shown.map(track => track.id);
  open('plan');
  planForm.from.value = 'picked';
  drawPlanForm();
  planForm.from.focus();
};

let planning = null;  // the request on its way, so it can be called off

planForm.onsubmit = async event => {
  event.preventDefault();
  if (planning) return;
  fail();
  const { from, playlist, curve, limit, planner, brief } = planForm;
  const list = library.lists.find(entry => 'list:' + entry.key === from.value);
  const body = { curve: curve.value, limit: Number(limit.value) || null, planner: planner.value, brief: brief.value };
  if (from.value === 'link') body.playlist = playlist.value.trim();
  if (from.value === 'link' && !body.playlist) {
    fail('Paste a playlist link to plan from.');
    return playlist.focus();
  }
  if (from.value === 'picked') body.ids = crateSet.picked;
  if (list) body.ids = list.ids;

  const mine = planning = new AbortController();
  const slow = planner.value !== 'mixcrate' || from.value === 'link';
  $('#planit').setAttribute('aria-disabled', 'true');
  $('#planstop').hidden = !slow;
  // Quick answers come and go without a word. Slow ones say who is at work and for how long.
  const began = Date.now();
  const words = `${models.find(model => model.id === planner.value)?.name || 'MixCrate'} is planning`;
  const ticking = setInterval(() => setText($('#planning'), `${words}, ${clock((Date.now() - began) / 1000)}`), 500);
  try {
    const plan = await api('/api/plan', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: mine.signal,
    });
    clearInterval(ticking);
    const before = crateSet.steps.length ? { ...crateSet } : null;
    takePlan(plan, { title: plan.title || list?.title || '', path: null, saved: '', past: [], skipped: plan.skipped });
    setText($('#planning'), plan.message || '');
    say(`Set planned, ${count(plan.steps.length, 'track')}.`);
    if (before) toast('New set planned.', { label: 'Bring back the last one', run: () => { Object.assign(crateSet, before); keepSet(); drawSet(); } });
  } catch (error) {
    clearInterval(ticking);
    setText($('#planning'), '');
    if (!mine.signal.aborted) fail(said(error));
  } finally {
    planning = null;
    $('#planit').removeAttribute('aria-disabled');
    if ($('#planstop').contains(document.activeElement)) $('#planit').focus();
    $('#planstop').hidden = true;
  }
};
/* api() reports a call that was called off as a lost connection, so the check above asks the signal. */
$('#planstop').onclick = () => planning?.abort();

function takePlan(plan, more = {}) {
  Object.assign(crateSet, more, {
    steps: plan.steps,
    grades: plan.grades,
    index: Object.fromEntries(plan.steps.map((step, index) => [step.id, index])),
    curve: plan.curve || crateSet.curve,
  });
  keepSet();
  drawSet();
}

/* ---------- Remembering ---------- */

function keepSet() {
  const { steps, title, path, saved, curve } = crateSet;
  try { localStorage.mixcrateSet = JSON.stringify({ library: setup.id, ids: orderOf(steps), title, path, saved, curve }); } catch {}
}

/** Another library was opened. Its track numbers mean other songs, so nothing on screen carries over. */
function newLibrary() {
  untoast();
  planning?.abort();
  checking++;
  Object.assign(crateSet, { steps: [], index: {}, grades: [], title: '', path: null, saved: '', past: [], skipped: [], picked: null });
  try { delete localStorage.mixcrateSet; } catch {}
  Object.assign(library, { tracks: [], lists: [], shown: [], ready: false, missing: [], short: [], why: '', allMissing: false });
  $('#missing').hidden = true;
  player.queue = [];
  player.close();
  drawSet();
}

let recalled = false;
/** Bring back the set from last time, checked against the library as it is now. */
async function recall() {
  if (recalled) return;
  recalled = true;
  let kept = {};
  try { kept = JSON.parse(localStorage.mixcrateSet || '{}'); } catch {}
  if (!kept.ids?.length) return;
  try {
    const plan = await post('/api/plan/check', { ids: kept.ids });
    if (plan.library === kept.library && plan.steps.length && !crateSet.steps.length) {
      takePlan({ ...plan, curve: kept.curve }, { title: kept.title || '', path: kept.path || null, saved: kept.saved || '' });
    }
  } catch {}  // those tracks are gone: start afresh
}
opened.plan = () => {
  sourcesForPlan();
  if (crateSet.steps.length) drawSet();  // the strip is sized to the page
  recall();
};

/* ---------- Drawing ---------- */

/** The planned set as a crate: one spine per track in play order, as tall as its energy. */
function planStrip(steps) {
  // Heights run from the set's quietest track to its loudest, so the shape of the set is easy to see.
  const levels = steps.map(step => Number(step.energy) || 0);
  const low = Math.min(...levels);
  const span = Math.max(...levels) - low;
  const height = level => (span < 0.02 ? 0.6 : 0.22 + 0.78 * (level - low) / span).toFixed(2);
  const slot = ($('#set').clientWidth - 30) / steps.length;
  const roomy = slot >= ROOMY;
  const spines = steps.map((step, index) =>
    `<i class="have" data-track="${step.id}" style="--h:${height(levels[index])}">${roomy ? `<b>${esc(step.title)}</b>` : ''}</i>`).join('');
  return `<div class="tray plan-strip${roomy ? ' roomy' : ''}${slot < 7 ? ' dense' : ''}${slot < 2.2 ? ' packed' : ''}"${slot < 2.2 ? ' style="--gap:0px"' : ''} aria-hidden="true">`
    + `<div class="crate">${spines}</div><div class="joins">${'<i></i>'.repeat(steps.length)}</div>`
    + `<div class="ruler">${ruler(steps.length, roomy ? 1 : 5)}</div></div>`
    + `<p class="readout" aria-hidden="true"><span class="what">${PLAN_READOUT}</span><span class="scale">Taller = more energy</span></p>`;
}

function planRow(step, index) {
  return `<tr data-track="${step.id}">`
    + `<td class="grip"><button type="button" class="handle" aria-label="Move ${esc(step.title)}, ${index + 1} of ${crateSet.steps.length}. Use the arrow keys.">`
    + '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01"/></svg>'
    + `<span class="n pos">${index + 1}</span></button></td>`
    + trackCell(step)
    + `<td class="n" data-l="BPM">${fixed(step.bpm, 1)}</td>`
    + `<td class="n" data-l="Key"><span class="key">${esc(step.camelot)}</span></td>`
    + `<td class="n" data-l="Energy">${meter(step.energy)}</td>`
    + `<td class="why"><span class="join"></span><span class="because">${esc(step.note || String(step.rationale ?? '').replaceAll('->', '→'))}</span></td>`
    + `<td class="get"><button type="button" class="more" data-drop aria-label="Take out ${esc(step.title)}">`
    + '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg></button></td></tr>';
}

function drawSet() {
  const { steps, skipped, title, path } = crateSet;
  if (!steps.length) {
    $('#set').innerHTML = '';
    return planShape();
  }
  $('#set').innerHTML = `<form class="set-head"><label class="grow"><span class="sr">Set name</span>`
    + `<input name="name" maxlength="120" value="${esc(title)}" placeholder="Name this set" autocomplete="off" spellcheck="false"></label>`
    + '<p id="mixes" class="mixes" role="status"></p>'
    + '<button type="button" class="btn quiet" data-undo>Undo</button>'
    + '<button class="btn ink" data-save>Save playlist</button></form>'
    + planStrip(steps)
    + `<div class="table plan"><table><thead><tr>${['', 'Track', 'BPM', 'Key', 'Energy', 'Mix from the one before', ''].map(head => `<th>${head}</th>`).join('')}</tr></thead>`
    + `<tbody>${steps.map(planRow).join('')}</tbody></table></div>`
    + (skipped?.length ? `<details class="left"><summary>${count(skipped.length, 'track')} not included</summary><p>${esc(skipped.join(', '))}</p></details>` : '');
  $('#set [data-undo]').setAttribute('aria-disabled', String(!crateSet.past.length));
  $('#set [name="name"]').title = path || '';
  drawSaved();
  drawJoins(steps);
  player.mark();
}

function drawSaved() {
  const button = $('#set [data-save]');
  const same = crateSet.path && crateSet.saved === orderOf(crateSet.steps).join() + crateSet.title;
  setText(button, same ? 'Show playlist' : crateSet.path ? 'Save changes' : 'Save playlist');
  button.dataset.same = String(!!same);
}

/** Mark every mix that needs care. Called with an order that is only being tried, too. */
function drawJoins(steps) {
  const joins = document.querySelectorAll('#set .joins i');
  const totals = [0, 0, 0];
  steps.forEach((step, index) => {
    const grade = index ? graded(steps[index - 1], step) : { key: 0, tempo: 0 };
    const level = worst(grade);
    if (index) totals[level]++;
    if (index) joins[index - 1].dataset.g = level;
    const mark = $(`#set tr[data-track="${step.id}"] .join`);
    mark.dataset.g = level;
    setText(mark, mixWords(grade));
  });
  joins[joins.length - 1].dataset.g = 0;
  $('#mixes').innerHTML = `<span data-g="0">${totals[0]} smooth</span><span data-g="1">${totals[1]} careful</span>`
    + `<span data-g="2">${count(totals[2], 'clash').replace('clashs', 'clashes')}</span>`;
}

/* ---------- Changing the order ---------- */

let checking = 0;

/** Put the tracks in a new order at once, then ask the server to word each mix again. */
function reorder(steps, undoable = true) {
  if (undoable) crateSet.past.push(crateSet.steps);
  if (player.queue === crateSet.steps) player.queue = steps;  // only when it is this set that plays
  crateSet.steps = steps;
  player.reach();
  keepSet();
  drawSet();
  const turn = ++checking;
  setTimeout(async () => {
    if (turn !== checking || !steps.length) return;
    try {
      const plan = await post('/api/plan/check', { ids: orderOf(steps) });
      if (turn !== checking || steps !== crateSet.steps) return;
      const worded = new Map(plan.steps.map(step => [step.id, step.rationale]));
      crateSet.steps.forEach(step => { step.rationale = worded.get(step.id) ?? step.rationale; step.note = ''; });
      document.querySelectorAll('#set tbody tr').forEach((row, index) =>
        setText(row.querySelector('.because'), crateSet.steps[index].rationale.replaceAll('->', '→')));
    } catch {}  // the marks are right already; only the wording is behind
  }, 300);
}

function moveStep(from, to, byKey) {
  const step = crateSet.steps[from];
  reorder(moved(crateSet.steps, from, to));
  const mix = to ? mixWords(graded(crateSet.steps[to - 1], step)) : '';
  say(`${step.title}, now ${to + 1} of ${crateSet.steps.length}.${mix ? ` ${mix}.` : ''}`);
  if (byKey) {
    const handle = $(`#set tr[data-track="${step.id}"] .handle`);
    handle.focus({ preventScroll: true });
    handle.scrollIntoView({ block: 'nearest' });
  }
}

const trying = (from, to) => drawJoins(moved(crateSet.steps, from, to));
const letGo = () => drawJoins(crateSet.steps);
const draggable = { over: trying, drop: moveStep, cancel: letGo };
sortable($('#set'), { ...draggable, axis: 'x', list: () => $('#set .plan-strip .crate'), handle: '.plan-strip .crate i' });
sortable($('#set'), { ...draggable, axis: 'y', list: () => $('#set tbody'), handle: '.handle' });

function undo() {
  const last = crateSet.past.pop();
  if (last) reorder(last, false);
  ($('#set [data-undo]') || $('#planit')).focus({ preventScroll: true });
  say('Undone.');
}

/* ---------- Events ---------- */

/* Pointing at a spine names that track and marks its row. Pointing at a row lifts its spine. */
function planPeek(index) {
  const what = $('#set .plan-strip + .readout .what');
  if (!what || $('#set').classList.contains('sorting')) return;
  document.querySelectorAll('#set .plan-strip .crate i').forEach((spine, n) => spine.classList.toggle('peek', n === index));
  document.querySelectorAll('#set tbody tr').forEach((row, n) => row.classList.toggle('peek', n === index));
  const step = crateSet.steps[index];
  what.innerHTML = step
    ? `<span class="n">${String(index + 1).padStart(2, '0')}</span> <b>${esc(step.title)}</b> ${esc(step.artist)}`
      + ` <span class="n">${fixed(step.bpm, 1)} BPM</span> <span class="n">${esc(step.camelot)}</span>`
    : PLAN_READOUT;
}
$('#set').addEventListener('pointerover', event => {
  const mark = event.target.closest('.plan-strip .crate i, tbody tr');
  if (mark) return planPeek([...mark.parentNode.children].indexOf(mark));
  if (!event.target.closest('.plan-strip .crate')) planPeek(-1);  // between two spines, keep the last one
});
$('#set').addEventListener('pointerleave', () => planPeek(-1));

$('#set').addEventListener('click', event => {
  if (event.target.closest('[data-undo]')) return off(event.target) ? undefined : undo();
  if (event.target.closest('.handle, input, details')) return;
  const mark = event.target.closest('[data-track]');
  if (!mark) return;
  const index = crateSet.steps.findIndex(step => step.id === Number(mark.dataset.track));
  const step = crateSet.steps[index];
  if (event.target.closest('[data-drop]')) {
    reorder(crateSet.steps.filter(other => other !== step));
    toast(`${step.title} taken out.`, {
      label: 'Undo',
      run() {
        if (!crateSet.steps.includes(step)) reorder(crateSet.steps.toSpliced(index, 0, step));
        $(`#set tr[data-track="${step.id}"] [data-drop]`)?.focus({ preventScroll: true });
      },
    });
    // The focus goes to the row that took this one's place.
    const rows = document.querySelectorAll('#set tbody tr');
    return (rows[Math.min(index, rows.length - 1)]?.querySelector('[data-drop]') || $('#planit')).focus({ preventScroll: true });
  }
  if (!String(getSelection())) player.pick(step, crateSet.steps);
});

$('#set').addEventListener('input', event => {
  if (event.target.name !== 'name') return;
  crateSet.title = event.target.value;
  keepSet();
  drawSaved();
});

$('#set').addEventListener('submit', async event => {
  event.preventDefault();
  if ($('#set [data-save]').dataset.same === 'true') return reveal(crateSet.path);
  const { steps } = crateSet;
  await busy(event.target, async () => {
    crateSet.title = crateSet.title.trim() || `Set ${DAY.format(new Date())}`;
    const { path } = await post('/api/plan/save', { name: crateSet.title, ids: orderOf(steps), replace: crateSet.path });
    crateSet.path = path;
    crateSet.saved = orderOf(steps).join() + crateSet.title;
    $('#set [name="name"]').value = crateSet.title;
    keepSet();
    drawSaved();
    toast('Playlist saved.', { label: setup.picker ? 'Show in Finder' : 'Show file', run: () => reveal(path) });
  });
  $('#set [data-undo]').setAttribute('aria-disabled', String(!crateSet.past.length));
});

/* The strip shows titles only when there is room for them. */
let resizedSet;
addEventListener('resize', () => {
  clearTimeout(resizedSet);
  resizedSet = setTimeout(() => { if (crateSet.steps.length && !$('#plan').hidden) drawSet(); }, 150);
});

planShape();
