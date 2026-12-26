/*
 * The Library tab. Every track is loaded once; searching, filtering and sorting happen here, so the
 * list keeps up with a slider while it is being dragged.
 */

const library = {
  tracks: [],
  lists: [],            // playlists pulled so far: { key, title, ids, folder }
  shown: [],            // what the filters leave, in the order on screen
  keys: new Set(),
  sort: 'added',
  down: true,
  look: 'list',
  all: false,           // "Show all" was pressed
  open: new Set(),      // tracks whose details are showing
  ready: false,
  missing: [],          // songs on those playlists with no file: { label, lists, status, reason, at, link }
  why: '',              // the one kind of reason being shown
  allMissing: false,
  short: [],            // playlists with too little saved to be in `lists`, so they can be picked too
};
const FIRST_ROWS = 200;

try {
  const { sort, down, look } = JSON.parse(localStorage.mixcrateLibrary || '{}');
  if (sort) Object.assign(library, { sort, down: !!down });
  if (look === 'covers') library.look = look;
} catch {}
const remember = () => {
  try { localStorage.mixcrateLibrary = JSON.stringify({ sort: library.sort, down: library.down, look: library.look }); } catch {}
};

/* ---------- Columns ---------- */

/** 8A -> 16, 8B -> 17: keys that mix sit side by side. */
const keyOrder = camelot => (camelot ? parseInt(camelot, 10) * 2 + (camelot.endsWith('B') ? 1 : 0) : null);

/** What each column sorts by, its heading, and whether its first press puts the largest on top. */
const COLUMNS = {
  title: { name: 'Track', by: track => track.title.toLocaleLowerCase() },
  album: { name: 'Release', by: track => track.album?.toLocaleLowerCase() || null },
  bpm: { name: 'BPM', by: track => track.bpm },
  key: { name: 'Key', by: track => keyOrder(track.camelot) },
  energy: { name: 'Energy', by: track => track.energy, down: true },
  duration: { name: 'Length', by: track => track.duration },
  added: { name: 'Added', by: track => track.added || null, down: true },
};
const words = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });

function sorted(tracks) {
  const { by } = COLUMNS[library.sort] || COLUMNS.added;
  const way = library.down ? -1 : 1;
  return tracks.map(track => [by(track), track]).sort(([a, x], [b, y]) => {
    if (a == null || b == null) return (a == null) - (b == null);  // nothing to sort by goes last, either way up
    const order = typeof a === 'string' ? words.compare(a, b) : a - b;
    return order * way || words.compare(x.title, y.title) || x.id - y.id;
  }).map(([, track]) => track);
}

/* ---------- Filters ---------- */

const filterForm = $('#filter');
let queued;
/** Redraw once per frame however fast a slider moves. */
const refilter = () => {
  cancelAnimationFrame(queued);
  queued = requestAnimationFrame(() => { library.all = false; drawLibrary(); });
};
const bpmRange = range($('#bpm'), { label: 'BPM', step: 1, change: refilter });
const energyRange = range($('#energy'), { label: 'Energy', step: 0.01, digits: 2, change: refilter });

$('#keys').insertAdjacentHTML('beforeend', `<div class="wheel">${['A', 'B'].map(mode =>
  Array.from({ length: 12 }, (_, n) => `<button type="button" data-key="${n + 1}${mode}" aria-pressed="false">${n + 1}${mode}</button>`).join('')).join('')}</div>`);

const plain = text => String(text || '').normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
const artistsOf = track => track.artists || [track.artist];

/** The filters in use: each says how to test a track, what its chip reads, and how to take it off. */
function filters() {
  const { q, artist, playlist, tag } = filterForm;
  const found = [];
  const words = plain(q.value).split(/\s+/).filter(Boolean);
  if (words.length) {
    found.push({ test: track => words.every(word => track.text.includes(word)) });  // the box shows it already
  }
  const between = (name, chosen, digits, field) => chosen && found.push({
    name: `${name} ${chosen[0].toFixed(digits)}–${chosen[1].toFixed(digits)}`,
    test: track => track[field] != null && track[field] >= chosen[0] && track[field] <= chosen[1],
    clear: () => (field === 'bpm' ? bpmRange : energyRange).clear(),
  });
  between('BPM', bpmRange.get(), 0, 'bpm');
  between('Energy', energyRange.get(), 2, 'energy');
  if (library.keys.size) {
    found.push({
      name: [...library.keys].sort((a, b) => keyOrder(a) - keyOrder(b)).join(', '),
      test: track => library.keys.has(track.camelot),
      clear: () => library.keys.clear(),
    });
  }
  const inList = new Set(chosenList()?.ids);
  for (const [select, test] of [
    [artist, track => artistsOf(track).includes(artist.value)],
    [playlist, track => inList.has(track.id)],
    [tag, track => track.tags.includes(tag.value)],
  ]) {
    if (!select.value) continue;
    found.push({ name: select === playlist ? chosenList()?.title : select.value, test, clear: () => { select.value = ''; } });
  }
  return found;
}
const chosenList = () => [...library.lists, ...library.short].find(list => list.key === filterForm.playlist.value);

/** Fill a dropdown with what there is, most tracks first, keeping what was chosen. */
function fill(select, none, options) {
  const { value } = select;
  select.replaceChildren(new Option(none, ''), ...options.map(([id, name, total]) => new Option(`${name} (${total})`, id)));
  if (options.some(([id]) => id === value)) select.value = value;
  select.closest('label').hidden = !options.length;
}

function totals(groups) {
  const found = new Map();
  groups.flat().forEach(name => name && found.set(name, (found.get(name) || 0) + 1));
  return [...found].sort((a, b) => words.compare(a[0], b[0])).map(([name, total]) => [name, name, total]);
}

/* ---------- Drawing ---------- */

function heading(id) {
  const { name } = COLUMNS[id];
  const on = library.sort === id;
  return `<th aria-sort="${on ? (library.down ? 'descending' : 'ascending') : 'none'}" class="c-${id}">`
    + `<button type="button" data-sort="${id}">${name}<svg viewBox="0 0 10 10" width="9" height="9" aria-hidden="true"><path class="solid" d="M5 2l4 6H1z"/></svg></button></th>`;
}

/* data-l names a figure where the column headings are hidden, on narrow screens. */
function libraryRow(track) {
  const open = library.open.has(track.id);
  return `<tr data-track="${track.id}">`
    + trackCell(track)
    + `<td class="release" data-l="Release"><span>${esc(track.album)}</span></td>`
    + `<td class="n" data-l="BPM">${fixed(track.bpm, 1)}</td>`
    + `<td class="n" data-l="Key"><span class="key" title="${esc(track.key)}">${esc(track.camelot)}</span></td>`
    + `<td class="n" data-l="Energy">${meter(track.energy)}</td>`
    + `<td class="n dim" data-l="Length">${track.duration ? clock(track.duration) : ''}</td>`
    + `<td class="n dim added" data-l="Added">${dated(DAY, track.added)}</td>`
    + `<td class="get"><button type="button" class="more" data-more aria-expanded="${open}" aria-label="Details for ${esc(track.title)}">`
    + '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="m7 10 5 5 5-5"/></svg></button></td></tr>'
    + (open ? `<tr class="details"><td colspan="8">${details(track)}</td></tr>` : '');
}

const HOW = { downloaded: 'Downloaded', imported: 'Copied from this computer', indexed: 'Found in a folder' };

/** How, when and where a track arrived, and what can be done with its file. */
function details(track) {
  const link = web(track.link);
  const facts = [
    ['Added', [HOW[track.how], dated(MOMENT, track.added)].filter(Boolean).map(esc).join(', ')],
    ['Source', esc(track.source) + (link ? ` <a href="${link}" target="_blank" rel="noreferrer">Open link</a>` : '')],
    ['Came with', esc(track.came_with)],
    ['Playlists', esc(library.lists.filter(list => list.ids.includes(track.id)).map(list => list.title).join(', '))],
    ['Genre', esc(track.genre)],
    ['Tags', esc(track.tags.join(', '))],
    ['Quality', esc(track.quality)],
    ['Length', track.duration ? `${clock(Math.round(track.duration))}${track.wanted ? `, ${clock(Math.round(track.wanted))} at the source` : ''}` : ''],
    ['Loudness', track.lufs == null ? '' : `${fixed(track.lufs, 1)} LUFS`],
    ['Copied from', `<span class="path">${esc(tidy(track.original || ''))}</span>`, track.original],
    ['File', `<span class="path">${esc(tidy(track.path))}</span>`],
  ].filter(([, value, given = value]) => given);
  return `<dl>${facts.map(([name, value]) => `<div><dt>${name}</dt><dd>${value}</dd></div>`).join('')}</dl>`
    + `<p class="acts"><button type="button" class="link" data-reveal="${track.id}">${setup.picker ? 'Show in Finder' : 'Show file'}</button>`
    + `<a class="link" href="/api/tracks/${track.id}/file" download>Save a copy</a></p>`;
}

const tile = track => `<li data-track="${track.id}">${playCover(track)}<b title="${esc(track.title)}">${esc(track.title)}</b>`
  + `<span class="by">${esc(track.artist)}</span><span class="figures"><span class="n">${fixed(track.bpm, 1)}</span>`
  + `<span class="key">${esc(track.camelot)}</span></span></li>`;

function drawLibrary() {
  const used = filters();
  library.shown = sorted(library.tracks.filter(track => used.every(filter => filter.test(track))));
  const { shown, tracks } = library;
  const part = library.all ? shown : shown.slice(0, FIRST_ROWS);
  const seconds = shown.reduce((total, track) => total + (track.duration || 0), 0);

  setText($('#found'), !tracks.length ? '' : (shown.length < tracks.length ? `${shown.length} of ` : '')
    + count(tracks.length, 'track') + (seconds ? `, ${runtime(seconds)}` : ''));
  const chips = used.filter(filter => filter.clear);
  $('#chips').innerHTML = chips.map((filter, index) =>
    `<button type="button" class="chip" data-chip="${index}" aria-label="Remove filter ${esc(filter.name)}">${esc(filter.name)}`
    + '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg></button>').join('')
    + (chips.length > 1 ? '<button type="button" class="link" data-clear>Clear all</button>' : '');
  $('#keys').querySelectorAll('[data-key]').forEach(button =>
    button.setAttribute('aria-pressed', String(library.keys.has(button.dataset.key))));
  $('#revealfolder').hidden = !chosenList()?.folder;
  $('#planthese').hidden = shown.length < 2;
  $('#filter').hidden = $('#look').hidden = $('#order').hidden = !tracks.length;
  document.querySelectorAll('#look [data-look]').forEach(button =>
    button.setAttribute('aria-pressed', String(button.dataset.look === library.look)));
  $('#order select').value = library.sort;
  $('#order button').setAttribute('aria-label', library.down ? 'Descending' : 'Ascending');
  $('#order').dataset.down = String(library.down);

  const more = shown.length > part.length
    ? `<p class="rest"><button type="button" class="btn" data-all>Show all ${shown.length}</button></p>` : '';
  $('#library').dataset.look = library.look;
  if (!library.ready) return;
  drawMissing();
  $('#tracks').innerHTML = !tracks.length
    ? '<div class="blank"><p>Nothing here yet.</p><button type="button" class="btn ink" data-add>Add music</button></div>'
    : !shown.length
      ? '<div class="blank"><p>No tracks match.</p><button type="button" class="btn" data-clear>Clear filters</button></div>'
      : library.look === 'covers'
        ? `<ul class="covers">${part.map(tile).join('')}</ul>${more}`
        : `<div class="table library"><table><thead><tr>${Object.keys(COLUMNS).map(heading).join('')}<th><span class="sr">Details</span></th></tr></thead>`
          + `<tbody>${part.map(libraryRow).join('')}</tbody></table></div>${more}`;
  player.mark();
}

/* ---------- Missing ---------- */

const WHY = {
  missing: ['Not found', ''],
  failed: ['Failed', ''],
  gone: ['File gone', 'It was saved before, and its file is not there now.'],
  unknown: ['No reason kept', 'It is not in the library. The next try will keep the reason.'],
};
const reasonOf = song => song.reason || WHY[song.status][1];

/** The missing songs that the search box and the playlist filter leave. */
function missingHere() {
  if (!library.tracks.length) return library.missing;  // the filters are hidden too
  const words = plain(filterForm.q.value).split(/\s+/).filter(Boolean);
  const list = filterForm.playlist.value;
  return library.missing.filter(song => words.every(word => plain(song.label).includes(word))
    && (!list || song.lists.some(({ key }) => key === list)));
}
const missingShown = () => missingHere().filter(song => !library.why || song.status === library.why);

function drawMissing() {
  const here = missingHere();
  $('#missing').hidden = !here.length;
  if (!here.length) return;
  setText($('#lacking'), `${count(here.length, 'song')} missing`);
  const kinds = Object.keys(WHY).map(kind => [kind, here.filter(song => song.status === kind).length]).filter(([, total]) => total);
  if (!kinds.some(([kind]) => kind === library.why)) library.why = '';
  $('#whys').innerHTML = kinds.length < 2 ? '' : kinds.map(([kind, total]) =>
    `<button type="button" class="chip" data-why="${kind}" aria-pressed="${library.why === kind}">${WHY[kind][0]} ${total}</button>`).join('');
  const shown = missingShown();
  const part = library.allMissing ? shown : shown.slice(0, FIRST_ROWS);
  $('#missinglist').innerHTML = `<div class="table missing"><table><thead><tr><th>Song</th><th>Playlist</th><th>What happened</th><th>Last try</th></tr></thead><tbody>${
    part.map(song => {
      const link = web(song.link);
      return `<tr><td class="song"><b>${esc(song.label)}</b>${link ? ` <a href="${link}" target="_blank" rel="noreferrer" aria-label="Open link for ${esc(song.label)}">Open link</a>` : ''}</td>`
        + `<td class="dim">${esc(song.lists.map(list => list.title).join(', '))}</td>`
        + `<td class="reason"><b class="${song.status}">${WHY[song.status][0]}</b> <span>${esc(tidy(reasonOf(song)))}</span></td>`
        + `<td class="n dim">${dated(DAY, song.at)}</td></tr>`;
    }).join('')}</tbody></table></div>${
    shown.length > part.length ? `<p class="rest"><button type="button" class="btn" data-allmissing>Show all ${shown.length}</button></p>` : ''}`;
}

$('#lacking').onclick = () => fold($('#missingbox'), $('#lacking'), $('#missingbox').dataset.open !== 'true');
$('#whys').onclick = event => {
  const kind = event.target.closest('[data-why]')?.dataset.why;
  if (!kind) return;
  library.why = library.why === kind ? '' : kind;
  drawMissing();
  $(`#whys [data-why="${kind}"]`).focus();
};
$('#missinglist').onclick = event => {
  if (!event.target.closest('[data-allmissing]')) return;
  const first = document.querySelectorAll('#missinglist tbody tr').length;
  library.allMissing = true;
  drawMissing();
  const next = document.querySelectorAll('#missinglist tbody tr')[first];
  if (!next) return;
  next.tabIndex = -1;
  next.focus({ preventScroll: true });
};
$('#copymissing').onclick = async () => {
  const shown = missingShown();
  const lines = shown.map(song => [song.label, song.lists.map(list => list.title).join(', '), WHY[song.status][0], reasonOf(song), song.link || '']
    .map(cell => String(cell).replace(/\s+/g, ' ')).join('\t'));
  try {
    await navigator.clipboard.writeText(['Song\tPlaylist\tWhat happened\tReason\tLink', ...lines].join('\n'));
    toast(`${count(shown.length, 'song')} copied.`);
  } catch {
    fail('The browser did not allow copying.');
  }
};

/* ---------- Loading ---------- */

let asked = 0;  // loads begun, so a slow early reply never replaces a later one

async function loadLibrary() {
  const turn = ++asked;
  try {
    const [tracks, lists, missing] = await Promise.all([api('/api/library'), api('/api/playlists'), api('/api/missing')]);
    if (turn !== asked) return;
    for (const track of tracks) {
      track.text = plain([track.title, ...artistsOf(track), track.album, track.genre, ...track.tags].join(' '));
    }
    const short = new Map();
    for (const list of missing.flatMap(song => song.lists)) {
      if (lists.some(({ key }) => key === list.key)) continue;
      short.set(list.key, { ...list, ids: [], total: (short.get(list.key)?.total || 0) + 1 });
    }
    Object.assign(library, { tracks, lists, missing, short: [...short.values()].filter(list => list.total > 1), ready: true });
    bpmRange.values(tracks.map(track => track.bpm));
    energyRange.values(tracks.map(track => track.energy));
    fill(filterForm.artist, 'All artists', totals(tracks.map(artistsOf)));
    fill(filterForm.tag, 'All tags', totals(tracks.map(track => track.tags)));
    fill(filterForm.playlist, 'All playlists', [...lists, ...library.short].map(list => [list.key, list.title, list.ids.length]));
    const known = new Set(tracks.map(track => track.camelot));
    $('#keys').querySelectorAll('[data-key]').forEach(button => button.classList.toggle('none', !known.has(button.dataset.key)));
    drawLibrary();
  } catch (error) {
    fail(said(error));
  }
}
opened.library = () => { loadLibrary(); people(); };

/* ---------- Events ---------- */

filterForm.addEventListener('input', refilter);
filterForm.onsubmit = event => event.preventDefault();
$('#keys').onclick = event => {
  const key = event.target.closest('[data-key]')?.dataset.key;
  if (!key) return;
  if (!library.keys.delete(key)) library.keys.add(key);
  refilter();
};

function clearFilters() {
  filterForm.reset();
  library.keys.clear();
  bpmRange.clear();
  energyRange.clear();
  refilter();
  filterForm.q.focus({ preventScroll: true });
}

function sortBy(id) {
  library.down = library.sort === id ? !library.down : !!COLUMNS[id].down;
  library.sort = id;
  remember();
  drawLibrary();
}

$('#chips').onclick = event => {
  const chip = event.target.closest('[data-chip]');
  if (event.target.closest('[data-clear]')) clearFilters();
  if (!chip) return;
  filters().filter(filter => filter.clear)[chip.dataset.chip].clear();
  refilter();
  filterForm.q.focus({ preventScroll: true });  // the chip that had the focus is gone
};
$('#look').onclick = event => {
  const { look } = event.target.closest('[data-look]')?.dataset || {};
  if (!look) return;
  library.look = look;
  remember();
  drawLibrary();
};
$('#order select').replaceChildren(...Object.entries(COLUMNS).map(([id, { name }]) => new Option(name, id)));
$('#order select').onchange = event => { library.sort = ''; sortBy(event.target.value); };
$('#order button').onclick = () => sortBy(library.sort);
$('#revealfolder').onclick = () => reveal(chosenList().folder);

const libraryTrack = id => library.tracks.find(track => track.id === Number(id));

$('#tracks').onclick = event => {
  const target = event.target;
  const sort = target.closest('[data-sort]')?.dataset.sort;
  if (sort) {
    sortBy(sort);
    return $(`#tracks [data-sort="${sort}"]`).focus();
  }
  if (target.closest('[data-add]')) return open('add');
  if (target.closest('[data-clear]')) return clearFilters();
  if (target.closest('[data-all]')) {
    const first = document.querySelectorAll('#tracks [data-play]').length;
    library.all = true;
    drawLibrary();
    return document.querySelectorAll('#tracks [data-play]')[first]?.focus({ preventScroll: true });
  }
  const show = target.closest('[data-reveal]');
  if (show) return reveal(libraryTrack(show.dataset.reveal).path);
  const row = target.closest('[data-track]');
  if (!row) return;
  const track = libraryTrack(row.dataset.track);
  if (target.closest('[data-more]')) {
    if (!library.open.delete(track.id)) library.open.add(track.id);
    drawLibrary();
    return $(`#tracks [data-track="${track.id}"] [data-more]`).focus();
  }
  if (!target.closest('a') && !String(getSelection())) player.pick(track, library.shown);
};

/* ---------- Artist tags ---------- */

$('#tagging').onclick = () => fold($('#profilebox'), $('#tagging'), $('#profilebox').dataset.open !== 'true');

async function people() {
  try {
    const artists = await api('/api/artists');
    $('#people').innerHTML = artists.length
      ? `<ul class="people">${artists.map(artist =>
          `<li><b>${esc(artist.artist_name)}</b> <span>${esc(artist.tags.join(', '))}</span></li>`).join('')}</ul>`
      : '<p class="dim">Import a file of artists and their tags. New downloads by those artists get the tags.</p>';
  } catch (error) {
    fail(said(error));
  }
}

$('#profiles').onsubmit = event => {
  event.preventDefault();
  busy(event.target, async () => {
    await api('/api/profiles', { method: 'POST', body: new FormData(event.target) });
    event.target.reset();
    await people();
    toast('Artists imported.');
  });
};
