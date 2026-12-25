/*
 * MixCrate web UI.
 *
 * One page, no framework and no build step. The server (mixcrate/web.py) does the
 * work. This file keeps the list of pasted links ("sources"), asks the server what
 * each one contains, and shows downloads as they happen.
 *
 * Reading order
 *   1. Helpers            small DOM and fetch wrappers
 *   2. Words and states   how the server's statuses map to what the page says
 *   3. Reading a paste    turning pasted text into links and searches
 *   4. Lookups            asking the server what a link contains
 *   5. Downloads          starting a job and following its progress
 *   6. Drawing            HTML for a card, its crate strip and its track rows
 *   7. Patching the DOM   redraws that keep focus, scroll and selection
 *   8. Remembering        the list survives a reload and follows other tabs
 *   9. Events             paste, drag and drop, clicks
 *  10. Folders            where music is saved, how it is split up, which folders are checked
 *  11. Tabs
 *
 * The other tabs have files of their own, loaded after this one: parts.js holds what
 * they share (player, sliders, dragging), library.js and set.js the screens.
 */

/* ---------- 1. Helpers ---------- */

const $ = selector => document.querySelector(selector);

/** Text made safe to place inside HTML. */
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

/** A URL is only written into markup when it is plain http(s). */
const web = url => (/^https?:/.test(url || '') ? esc(url) : '');

const count = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

/** Show a problem at the top of the page. Called with nothing, it clears the last one. */
function fail(message) {
  const box = $('#error');
  box.hidden = !message;
  box.textContent = message || '';
  if (message && box.getBoundingClientRect().top < 0) box.scrollIntoView({ block: 'center' });
}

/** Call the server. Errors carry the server's own wording and, when it has one, a hint. */
async function api(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw Object.assign(Error('MixCrate is not running.'), { hint: 'Start it again, then retry.' });
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw Object.assign(Error(data.error || 'Something went wrong.'), { hint: data.hint, status: response.status });
  }
  return data;
}

const post = (url, body) =>
  api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

/** An error as the page words it: what happened, then what to do about it. */
const said = error => [error.message, error.hint].filter(Boolean).join('\n');

/** Tell screen readers what just happened. */
const say = message => { $('#say').textContent = message; };

/** Run a form's action with its buttons disabled, showing any error it raises. */
async function busy(form, action) {
  fail();
  // aria-disabled rather than disabled, so the button that was pressed keeps the keyboard focus.
  if (form.dataset.busy) return;
  form.dataset.busy = 'true';
  const buttons = [...form.querySelectorAll('button')];
  buttons.forEach(button => { button.ariaDisabled = 'true'; });
  try {
    await action();
  } catch (error) {
    fail(said(error));
  } finally {
    delete form.dataset.busy;
    buttons.forEach(button => { button.ariaDisabled = null; });
  }
}

/** Open or close a folding panel. What is folded away is out of reach of the keyboard too. */
function fold(panel, button, open) {
  panel.dataset.open = String(open);
  panel.inert = !open;
  button.setAttribute('aria-expanded', String(open));
}

const reveal = path => post('/api/reveal', { path }).catch(error => fail(said(error)));

/* ---------- 2. Words and states ---------- */

/** Every status the server reports is drawn as one of five kinds of spine. */
const BUCKET = {
  would_import: 'ready', would_download: 'ready',
  skipped: 'have', duplicate: 'have', owned: 'have', imported: 'have', downloaded: 'have',
  missing: 'find',
  failed: 'failed',
  working: 'working',
};

/** What a track row says for each status. */
const WORD = {
  would_import: 'Ready', would_download: 'Ready',
  skipped: 'In library', duplicate: 'In library', owned: 'On your device',
  imported: 'Added', downloaded: 'Downloaded',
  missing: 'Not found', failed: 'Failed', working: 'Downloading', waiting: 'Waiting',
};

/** The counts under a crate strip, in the order they appear. Each one filters the rows. */
const TALLY = [['ready', 'Ready'], ['have', 'Already have'], ['find', 'Not found'], ['failed', 'Failed']];

const KIND = { user: 'Profile', search: 'Search result', setlist: 'Setlist' };
/** A pasted path to a list of tracks: a CSV, M3U, PLS or text file. */
const LIST_FILE = /\.(csv|m3u8?|pls|txt)$/i;
/** What stands in for a cover while there is none. */
const MARK = { Spotify: 'SP', SoundCloud: 'SC', YouTube: 'YT', 'Internet Archive': 'IA', Deezer: 'DZ', Search: '?' };
const HOSTS = [[/spotify/, 'Spotify'], [/soundcloud/, 'SoundCloud'], [/youtu\.?be/, 'YouTube'], [/deezer/, 'Deezer'],
  [/archive\.org/, 'Internet Archive']];

/** Track rows drawn before "Show all" is pressed. */
const ROWS = 300;

/**
 * One entry per pasted link or search, newest first:
 *   { id, url, state, data, live, job, open, filter, finished, error, ... }
 * state is 'waiting' (queued for a lookup), 'reading', 'ready', 'adding' (downloading) or 'error'.
 * data is the server's preview of the link; live holds results from a running download.
 */
let sources = [];

/** What the server told us about this computer: the library folder, the folders it checks, the audio formats. */
let setup = { library: '', formats: [], checks: [] };

let nextId = 1;

/* ---------- 3. Reading a paste ---------- */

/** Where a pasted line comes from, as its card shows it: "Spotify", a host name, or "Search". */
function origin(url) {
  if (LIST_FILE.test(url.trim())) return 'Setlist';
  if (!/^(https?:|spotify:)/i.test(url)) return 'Search';
  if (/^spotify:/i.test(url)) return 'Spotify';
  let host = '';
  try { host = new URL(url).hostname; } catch {}
  const known = HOSTS.find(([pattern]) => pattern.test(host));
  return known ? known[1] : host.replace(/^www\./, '') || 'Link';
}

/* A link with its scheme, or a bare "site.com/path". Links run together with , ; | are split apart. */
const LINK = /(?:https?:\/\/|spotify:(?=\w+:))(?:(?![,;|]+(?:https?:\/\/|spotify:\w+:))[^\s<>"\[\]])+|(?<![\w@.\/-])(?:[\w-]+\.)+[a-z]{2,}\/[^\s<>"\[\]]+/gi;

/** Pull every link out of whatever was pasted. A line without one is a song to search for. */
function readLinks(text) {
  const out = [];
  for (const line of text.split(/\r?\n/)) {
    const found = line.match(LINK);
    if (found) {
      for (let url of found) {
        // Drop the punctuation that follows a link in a sentence, and a bracket that closes nothing.
        while (/[.,;:!?']$/.test(url) || (url.endsWith(')') && url.split(')').length > url.split('(').length)) {
          url = url.slice(0, -1);
        }
        out.push(/^(https?:|spotify:)/i.test(url) ? url : 'https://' + url);
      }
    } else if (line.trim()) {
      out.push(line.trim());
    }
  }
  return [...new Set(out)];
}

const hasLink = text => readLinks(text).some(url => /^(https?:|spotify:)/i.test(url));

/* ---------- 4. Lookups ---------- */

/** A source's tracks: the preview, with results from a running download laid over it. */
function items(source) {
  const live = new Map((source.live || []).map(item => [item.key, item]));
  const base = source.data?.items || source.live || [];
  return base.map(item => {
    const update = live.get(item.key);
    if (update) return { ...item, ...update };
    const queued = source.state === 'adding' && BUCKET[item.status] === 'ready';
    return queued ? { ...item, waiting: true } : item;
  });
}

const bucket = item => BUCKET[item.status] || 'find';

/** How many tracks fall in each bucket, for example { ready: 12, have: 3 }. */
const tally = list => list.reduce((totals, item) => {
  totals[bucket(item)] = (totals[bucket(item)] || 0) + 1;
  return totals;
}, {});

/** Tracks the Download button would fetch from this source right now. */
const readyIn = source =>
  source.state === 'ready' ? items(source).filter(item => bucket(item) === 'ready').length : 0;

/** Add everything in a paste to the list and start looking it up. */
function add(text) {
  const fresh = [];
  const repeats = [];
  for (const url of readLinks(text)) {
    const old = sources.find(source => source.url === url);
    if (old) { repeats.push(old); continue; }
    fresh.push({ id: nextId++, url, state: 'waiting', filter: null, open: false });
  }
  sources = [...fresh, ...sources];
  if (sources.length === 1 && fresh.length) fresh[0].open = true;  // a lone link shows its tracks straight away
  save();
  draw();
  if (repeats.length) flash(repeats[0], repeats.length, !fresh.length);
  pump();
}

/** Point at a card that is already in the list. The page goes to it unless the paste also brought new links. */
function flash(source, repeats = 1, go = true) {
  const show = () => {
    const card = $('#s' + source.id);
    card?.scrollIntoView({ block: 'center', behavior: calm.matches ? 'auto' : 'smooth' });
    card?.focus({ preventScroll: true });
    pulse(card);
  };
  const text = repeats > 1 ? `${repeats} of those links are already here.` : 'That link is already here.';
  if (go) {
    pulse($('#s' + source.id));
    $('#s' + source.id)?.scrollIntoView({ block: 'center', behavior: calm.matches ? 'auto' : 'smooth' });
    notice(text);
  } else {
    notice(text, { label: 'Show', run: show });
  }
}

/** Ring a card twice in ink and sticker yellow. */
function pulse(card) {
  if (calm.matches || !card?.animate) return;
  const ring = spread => `0 0 0 2px var(--ink), 0 0 0 ${spread}px var(--accent)`;
  card.animate([{ boxShadow: ring(7) }, { boxShadow: ring(2) }, { boxShadow: ring(7) }, { boxShadow: ring(2), opacity: 1 }],
    { duration: 900, easing: 'ease-out' });
}

let noticeTimer;

/** Say something in the dock for a few seconds, with one optional action. */
function notice(text, action) {
  const box = $('#notice');
  clearTimeout(noticeTimer);
  box.querySelector('span').textContent = text;
  const button = box.querySelector('button');
  button.hidden = !action;
  button.textContent = action?.label || '';
  button.onclick = action ? () => { hush(); action.run(); } : null;
  box.dataset.open = 'true';
  box.inert = false;
  say(text);
  noticeTimer = setTimeout(hush, action ? 8000 : 5000);
}

function hush() {
  clearTimeout(noticeTimer);
  if ($('#notice').contains(document.activeElement)) $('#paste').focus({ preventScroll: true });  // never leave focus in a closed box
  $('#notice').dataset.open = 'false';
  $('#notice').inert = true;
}

/* A notice waits while the pointer is on it, so there is time to reach its button. */
$('#notice').addEventListener('pointerenter', () => clearTimeout(noticeTimer));
$('#notice').addEventListener('pointerleave', () => { noticeTimer = setTimeout(hush, 3000); });

const byAge = () => [...sources].sort((a, b) => a.id - b.id);

let active = 0;  // lookups in flight
let era = 0;     // goes up when a folder changes, so lookups that began before it are redone

function broke(source, error) {
  source.state = 'error';
  source.error = error;
  say(`${source.data?.title || source.url}: ${said(error)}`);
  if (sources.includes(source)) drawOne(source);
}

/** Run a few lookups at a time, oldest first. */
function pump() {
  while (active < 3) {
    const source = byAge().find(candidate => candidate.state === 'waiting');
    if (!source) return;
    active++;
    look(source).finally(() => { active--; pump(); });
  }
}

/** Ask the server what a link contains, without downloading anything. */
async function look(source) {
  source.state = 'reading';
  source.error = null;
  source.slow = false;
  drawOne(source);
  const began = era;
  const slow = setTimeout(() => {
    source.slow = true;
    if (sources.includes(source)) drawOne(source);
  }, 8000);
  try {
    const data = await post('/api/preview', { url: source.url });
    if (!sources.includes(source)) return;  // removed while it was being read
    if (source.state !== 'reading') {  // another tab started its download meanwhile
      source.data = data;
      return drawOne(source);
    }
    if (began !== era) { source.state = 'waiting'; drawOne(source); return; }
    const twin = sources.find(other => other !== source && other.data?.key === data.key);
    if (twin) {  // two different links to the same thing
      sources = sources.filter(other => other !== source);
      save();
      draw();
      flash(twin);
      return;
    }
    source.data = data;
    source.live = null;
    source.state = 'ready';
    source.filter = null;
    const totals = tally(data.items);
    const summary = TALLY.filter(([key]) => totals[key]).map(([key, word]) => `${totals[key]} ${word.toLowerCase()}`).join(', ');
    say(`${data.title}: ${summary || 'no tracks'}.`);
  } catch (error) {
    if (sources.includes(source) && source.state === 'reading') broke(source, error);
    return;
  } finally {
    clearTimeout(slow);
    source.slow = false;
  }
  if (sources.includes(source)) {
    drawOne(source);
    fillCrate(source);
  }
}

/* ---------- 5. Downloads ---------- */

async function start(source) {
  source.state = 'adding';
  source.stopping = false;
  source.live = [];
  source.filter = null;
  source.finished = null;
  drawOne(source);
  try {
    source.job = (await post('/api/jobs', { url: source.url })).id;
    save();
    await follow(source);
  } catch (error) {
    source.job = null;
    if (!sources.includes(source)) return;
    save();
    broke(source, error);
  }
}

/** Look a link up again after its download, in turn with any others. */
function again(source) {
  source.state = 'waiting';
  drawOne(source);
  pump();
}

/** Poll a download until it ends, redrawing the card as tracks finish. */
async function follow(source) {
  for (let misses = 0; ;) {
    let job;
    try {
      job = await api('/api/jobs/' + source.job);
      misses = 0;
    } catch (error) {
      // A reply with a status is final. A dropped connection is retried a few times.
      if (error.status || ++misses > 4) throw error;
      await pause(1000);
      continue;
    }
    if (!sources.includes(source)) return;  // removed, here or in another tab
    source.queued = job.queued;
    source.live = job.report ? job.report.results : job.items;

    if (job.state === 'stopped') {
      const added = source.live.filter(item => ['imported', 'downloaded'].includes(item.status)).length;
      source.finished = { added, failed: 0, removed: [], stopped: true };
      source.job = null;
      save();
      say(`Stopped. ${count(added, 'track')} downloaded.`);
      return again(source);
    }
    if (job.state === 'failed') throw Object.assign(Error(job.error), { hint: job.hint });
    if (job.state === 'done') {
      const counts = job.report.counts;
      source.finished = {
        added: (counts.imported || 0) + (counts.downloaded || 0),
        failed: counts.failed || 0,
        removed: job.report.removed,
        folder: job.report.folder,
      };
      source.job = null;
      source.state = 'ready';
      save();
      say(`${job.title}: ${count(source.finished.added, 'track')} downloaded.${source.finished.failed ? ` ${count(source.finished.failed, 'track')} failed.` : ''}`);
      if (!source.data) return again(source);
      source.data.warnings = job.report.warnings;
      return drawOne(source);
    }
    drawOne(source);
    await pause(700);
  }
}

/* ---------- 6. Drawing ---------- */

/** 215 seconds -> "3:35". */
const length = seconds =>
  (seconds ? `${Math.floor(Math.round(seconds) / 60)}:${String(Math.round(seconds) % 60).padStart(2, '0')}` : '');

/** 8040 seconds -> "2 h 14 min". */
function runtime(seconds) {
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} sec`;
  const minutes = Math.round(seconds / 60);
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, '0')} min`;
}

/** How a track is drawn: a track queued behind a running download still looks ready. */
const kindOf = item => (item.waiting ? 'ready' : bucket(item));

function statusOf(item) {
  if (item.waiting) return WORD.waiting;
  if (item.status === 'working' && item.percent >= 100) return 'Finishing';
  return (WORD[item.status] || item.status) + (item.percent != null ? ` ${item.percent}%` : '');
}

/** A spine's height follows the track's length: two minutes is short, eight is full height. */
function spineHeight(item) {
  if (!item.duration) return 0.8;
  const clamped = Math.min(480, Math.max(120, item.duration));
  return (0.58 + 0.42 * (clamped - 120) / 360).toFixed(2);
}

/** Placeholder spines get uneven heights, so an empty crate still looks like a crate. */
const ghostHeight = index => (0.55 + 0.4 * Math.abs(Math.sin(index * 1.7))).toFixed(2);

/** Ticks for the ruler under a strip: one per track, with the first and every fifth (or tenth) numbered. */
const ruler = (tracks, every = 5) => Array.from({ length: tracks }, (_, index) =>
  (index === 0 || (index + 1) % every === 0 ? `<i data-t="${String(index + 1).padStart(2, '0')}"></i>` : '<i></i>')).join('');

/** A strip with this much room per track prints each title along its spine. */
const ROOMY = 26;

/**
 * The crate strip: one spine per track, like records seen edge-on.
 * Short lists print each title along its spine, long lists draw slimmer spines,
 * and very long ones show how the crate divides instead.
 */
function strip(source, list) {
  const room = $('#sources').clientWidth - (matchMedia('(max-width: 640px)').matches ? 50 : 66);  // inside a tray
  const slot = room / list.length;
  const filter = source.filter ? ` data-filter="${source.filter}"` : '';
  if (slot < 3) {
    const totals = {};
    list.forEach(item => { totals[kindOf(item)] = (totals[kindOf(item)] || 0) + 1; });
    const bands = ['have', 'working', 'ready', 'failed', 'find'].filter(kind => totals[kind])
      .map(kind => `<i class="${kind}" style="flex-grow:${totals[kind]}"></i>`).join('');
    return `<div class="tray"${filter} aria-hidden="true"><div class="crate many">${bands}</div></div>`;
  }
  const dense = slot < 9;
  const roomy = slot >= ROOMY;
  const spines = list.map((item, index) => {
    const fill = item.percent != null ? `;--p:${item.percent}%` : '';
    const name = roomy ? `<b>${esc(item.title || item.label)}</b>` : '';
    return `<i class="${kindOf(item)}${source.peek === index ? ' peek' : ''}" data-n="${index}" style="--h:${spineHeight(item)}${fill}">${name}</i>`;
  }).join('');
  return `<div class="tray${dense ? ' dense' : ''}${roomy ? ' roomy' : ''}"${filter} aria-hidden="true">`
    + `<div class="crate">${spines}</div><div class="ruler">${ruler(list.length, roomy ? 1 : dense ? 10 : 5)}</div></div>`;
}

/** The line under a strip: the track under the pointer, or how long the whole crate runs. */
function readout(source, list) {
  const item = list[source.peek];
  if (item) {
    const name = item.title ? `<b>${esc(item.title)}</b> ${esc(item.artist)}` : `<b>${esc(item.label)}</b>`;
    return `<p class="readout" aria-hidden="true"><span class="n">${String(source.peek + 1).padStart(2, '0')}</span><span class="what">${name}</span><span class="n">${length(item.duration)}</span><span class="st ${kindOf(item)}">${esc(statusOf(item))}</span></p>`;
  }
  const seconds = list.reduce((total, track) => total + (track.duration || 0), 0);
  return '<p class="readout" aria-hidden="true">'
    + `<span class="what">${seconds ? runtime(seconds) + ' of music' : ''}</span>`
    + (seconds ? '<span class="scale">Taller = longer</span>' : '')
    + '</p>';
}

/** A file's path as the page shows it, with the home folder written as ~. */
const tidy = path => (setup.home && path.startsWith(setup.home + '/') ? '~' + path.slice(setup.home.length) : path);

function row(item, number, peeked) {
  const kind = kindOf(item);
  const name = item.title
    ? `<b>${esc(item.title)}</b> <span class="by">${esc(item.artist)}</span>`
    : `<b>${esc(item.label)}</b>`;
  let detail = '';
  if (item.path && bucket(item) === 'have') {
    detail = `<button class="link" data-act="reveal" data-path="${esc(item.path)}">Show file</button>`;
  } else if (item.status === 'owned') {
    detail = `<span class="path" title="${esc(item.detail)}">${esc(tidy(item.detail))}</span>`;
  } else if (['failed', 'find'].includes(kind)) {
    detail = esc(item.detail);
  }
  return `<li class="${kind}${peeked ? ' peek' : ''}" data-n="${number - 1}">`
    + `<span class="n">${String(number).padStart(2, '0')}</span>`
    + `<span class="what">${name}</span>`
    + `<span class="len n">${length(item.duration)}</span>`
    + `<span class="st"><i class="sw ${kind}"></i>${esc(statusOf(item))}</span>`
    + (detail ? `<span class="why">${detail}</span>` : '')
    + '</li>';
}

/** One pasted link, as a card. */
function card(source) {
  const data = source.data;
  const from = origin(source.url);
  const list = items(source);
  const totals = tally(list);
  const busy = source.state === 'adding';
  const reading = source.state === 'waiting' || source.state === 'reading';
  const rereading = reading && !!data;  // being checked again: keep showing what was found last time
  const listFile = from === 'Setlist';
  const title = data?.title
    || (listFile ? source.url.trim().split(/[\\/]/).pop()
      : source.state === 'error' && from !== 'Search' ? 'This link could not be read' : source.url.replace(/^https?:\/\/(www\.)?/, ''));

  const art = web(data?.artwork)
    ? `<img class="art" src="${web(data.artwork)}" alt="" referrerpolicy="no-referrer">`
    : `<div class="art" aria-hidden="true">${esc(listFile ? source.url.trim().split('.').pop().slice(0, 3).toUpperCase() : MARK[from] || from[0].toUpperCase())}</div>`;

  const sticker = totals.ready && !busy ? `<span class="sticker n" aria-hidden="true">${totals.ready}</span>` : '';

  // Under the title: where the link is from, and what is happening to it.
  let line = esc(from);
  if (data) {
    const what = from === 'Search' ? 'Search result' : (KIND[data.kind] || data.kind).toLowerCase();
    line = `${from === 'Search' || listFile ? '' : esc(from) + ' '}${esc(listFile ? 'Setlist' : what)}, ${count(list.length, 'track')}`;
  }
  if (source.state === 'waiting') line += ', waiting';
  if (source.state === 'reading') line += ', reading tracks…';
  if (busy) {
    const done = (source.live || []).filter(item => item.status !== 'working').length;
    line = source.queued ? 'Waiting for the link before it' : data ? `Downloading, ${done} of ${list.length} done` : 'Downloading';
  }

  let actions;
  if (busy && !source.queued) {
    actions = `<button class="link" data-act="stop" aria-disabled="${!!source.stopping}">${source.stopping ? 'Stopping…' : 'Stop'}</button>`;
  } else {
    const again = busy ? '' : `<button class="link" data-act="again" aria-disabled="${!['error', 'ready'].includes(source.state)}">${source.state === 'error' ? 'Try again' : 'Check again'}</button>`;
    actions = `${again}<button class="link" data-act="remove" aria-label="Remove ${esc(title)}">Remove</button>`;
  }

  let body = '';
  if (reading && !rereading) {
    const ghosts = Array.from({ length: 32 }, (_, index) => `<i style="--i:${index};--h:${ghostHeight(index)}"></i>`).join('');
    let slow = '';
    if (source.slow) {
      slow = '<p class="note">Still working.'
        + (setup.checks.length
          ? ` Checking ${esc(setup.checks.join(' and '))} for songs you already have can take a while the first time.`
          : ' Long pages take a while.')
        + (setup.picker ? ' If your Mac asks for access, choose Allow.' : '')
        + '</p>';
    }
    // The placeholder has the shape of a finished card, so nothing below it moves when the tracks arrive.
    body = `<div class="tray" aria-hidden="true"><div class="crate reading">${ghosts}</div></div>`
      + '<p class="readout" aria-hidden="true"></p>'
      + '<div class="tally" aria-hidden="true"><i class="chip blank"></i><i class="chip blank"></i></div>' + slow;
  }
  if (source.state === 'error') {
    body = `<p class="note error">${esc(said(source.error))}</p>`
      + (from === 'Search' ? '' : `<p class="note url">${esc(source.url)}</p>`);
  }
  if (list.length && (rereading || !['error', 'reading', 'waiting'].includes(source.state))) {
    if (source.filter && !totals[source.filter]) source.filter = null;
    if (source.open) source.seen = true;  // rows stay in the page once shown, so closing them can animate
    const shown = source.filter ? list.filter(item => bucket(item) === source.filter) : list;
    const part = source.all ? shown : shown.slice(0, ROWS);
    const finished = source.finished;
    const numbers = new Map(list.map((item, index) => [item, index + 1]));

    const chips = TALLY.filter(([key]) => totals[key]).map(([key, word]) =>
      `<button class="chip" data-act="filter" data-k="${key}" aria-pressed="${source.filter === key}"><i class="sw ${key}"></i><span class="n">${totals[key]}</span> ${word.toLowerCase()}</button>`).join('');
    const toggle = `<button class="link toggle" data-act="open" aria-expanded="${source.open}">${source.open ? 'Hide tracks' : 'Show tracks'}</button>`;

    const outcome = finished && !busy
      ? `<p class="note outcome"><b>${finished.stopped ? 'Stopped. ' : ''}${finished.added ? count(finished.added, 'track') + ' downloaded.' : 'Nothing new to download.'}</b>`
        + (finished.failed ? ' ' + count(finished.failed, 'track') + ' failed.' : '')
        + (finished.folder ? ` <button class="link" data-act="reveal" data-path="${esc(finished.folder)}">Show folder</button>` : '')
        + (finished.removed.length ? ` No longer in the source: ${esc(finished.removed.join(', '))}.` : '')
        + '</p>'
      : '';
    const warnings = (data?.warnings || []).map(warning => `<p class="note">${esc(warning)}</p>`).join('');

    let rows = '';
    if (source.open || source.seen) {
      const more = part.length < shown.length
        ? `<li class="more"><span></span><button class="link" data-act="all">Show all ${shown.length} tracks</button></li>`
        : '';
      rows = `<ol class="rows" tabindex="0" aria-label="Tracks in ${esc(title)}">`
        + part.map(item => row(item, numbers.get(item), source.peek === numbers.get(item) - 1)).join('')
        + more + '</ol>';
    }

    body = strip(source, list) + readout(source, list)
      + `<div class="tally">${chips}<span class="gap"></span>${toggle}</div>`
      + outcome + warnings
      + `<div class="fold" data-open="${!!source.open}"${source.open && !rereading ? '' : ' inert'}><div class="fold-in">${rows}</div></div>`;
  } else if (source.state === 'ready') {
    body = '<p class="note">No tracks here.</p>';
  }

  const look = reading ? (rereading ? ' rereading' : ' loading') : '';
  return `<article class="src${look}" id="s${source.id}" tabindex="-1" aria-label="${esc(title)}" aria-busy="${busy || source.state === 'reading'}" data-state="${source.state}">`
    + `<header class="head"><div class="sleeve">${art}${sticker}</div><div class="title"><h3 title="${esc(title)}">${esc(title)}</h3><p class="meta">${line}</p></div><div class="acts">${actions}</div></header>`
    + body + '</article>';
}

/* ---------- 7. Patching the DOM ---------- */

/*
 * Redraws change only what differs, so focus, selection, scroll position and a click
 * that is half made all survive them. A node is replaced outright only when it turned
 * into a different kind of node, or into a different button.
 */
function morph(old, fresh) {
  if (old.nodeType !== fresh.nodeType || old.nodeName !== fresh.nodeName || old.dataset?.act !== fresh.dataset?.act) {
    old.replaceWith(fresh);
    return;
  }
  if (old.nodeType !== Node.ELEMENT_NODE) {
    if (old.data !== fresh.data) old.data = fresh.data;
    return;
  }
  for (const { name } of [...old.attributes]) if (!fresh.hasAttribute(name)) old.removeAttribute(name);
  for (const { name, value } of fresh.attributes) if (old.getAttribute(name) !== value) old.setAttribute(name, value);
  const before = [...old.childNodes];
  const after = [...fresh.childNodes];
  after.forEach((node, index) => (before[index] ? morph(before[index], node) : old.append(node)));
  before.slice(after.length).forEach(node => node.remove());
}

/** Bring an element in line with new HTML, keeping keyboard focus inside it. */
function swap(old, html) {
  const focused = old.contains(document.activeElement);
  const box = document.createElement('template');
  box.innerHTML = html;
  morph(old, box.content.firstElementChild);
  if (focused && !old.contains(document.activeElement)) old.focus({ preventScroll: true });
}

/** Redraw one card, if anything about it changed. */
function drawOne(source) {
  const element = $('#s' + source.id);
  const html = card(source);
  if (element && source.html !== html) swap(element, html);
  source.html = html;
  drawBar();
}

/** Bring the list of cards in line with `sources`: drop, add and reorder. */
function draw() {
  rearrange(() => {
    const box = $('#sources');
    const keep = new Set(sources.map(source => 's' + source.id));
    [...box.children].forEach(element => keep.has(element.id) || element.remove());
    sources.forEach((source, index) => {
      let element = $('#s' + source.id);
      if (!element) {
        source.html = card(source);
        const template = document.createElement('template');
        template.innerHTML = source.html;
        element = template.content.firstElementChild;
      }
      if (box.children[index] !== element) box.insertBefore(element, box.children[index] || null);
    });
  });
  drawBar();
}

const calm = matchMedia('(prefers-reduced-motion: reduce)');

const SPRING = 'cubic-bezier(0.2, 0.9, 0.3, 1)';
const POP = 'cubic-bezier(0.3, 1.4, 0.5, 1)';  // overshoots a little, then settles

/**
 * Make a change that adds, removes or moves cards, then animate it: new cards rise in,
 * removed ones fade where they stood, and the rest slide to their new places.
 */
function rearrange(change) {
  const view = $('#add');
  if (calm.matches || view.hidden || !view.animate) return change();
  const cards = () => [...view.querySelectorAll('.src:not(.leaving)')];
  const before = new Map(cards().map(element => [element, element.getBoundingClientRect()]));
  const frame = view.getBoundingClientRect();
  change();

  for (const element of cards()) {
    const was = before.get(element);
    if (!was) {
      element.animate(
        [{ opacity: 0, transform: 'translateY(10px) scale(0.985)', filter: 'blur(4px)' }, { opacity: 1, transform: 'none', filter: 'blur(0)' }],
        { duration: 320, easing: SPRING });
      continue;
    }
    const moved = was.top - element.getBoundingClientRect().top;
    if (moved) element.animate([{ transform: `translateY(${moved}px)` }, { transform: 'none' }], { duration: 360, easing: SPRING });
  }
  for (const [element, was] of before) {
    if (element.isConnected) continue;
    // A removed card fades out where it stood, out of the way of the cards that take its place.
    element.removeAttribute('id');
    element.classList.add('leaving');
    element.inert = true;
    Object.assign(element.style, {
      left: `${was.left - frame.left}px`, top: `${was.top - frame.top}px`, width: `${was.width}px`,
    });
    view.append(element);
    element.animate(
      [{ opacity: 1, transform: 'none', filter: 'blur(0)' }, { opacity: 0, transform: 'scale(0.97)', filter: 'blur(6px)' }],
      { duration: 180, easing: 'ease-in' })
      .finished.then(() => element.remove(), () => element.remove());
  }
}

/** A crate that has just been read fills with its spines, left to right. */
function fillCrate(source) {
  if (calm.matches) return;
  const spines = document.querySelectorAll(`#s${source.id} .crate:not(.many) i`);
  const step = Math.min(38, 520 / spines.length);
  spines.forEach((spine, index) => spine.animate?.(
    [{ transform: 'scaleY(0.1)', opacity: 0 }, { opacity: 1, offset: 0.3 }, { transform: 'scaleY(1)', opacity: 1 }],
    { duration: 420, delay: index * step, easing: POP, fill: 'backwards' },
  ));
}

/** Change a label, with a small rise when the words change. */
function setText(element, text) {
  if (element.textContent === text) return;
  element.textContent = text;
  if (calm.matches || !element.animate) return;
  element.animate(
    [{ opacity: 0, transform: 'translateY(0.4em)', filter: 'blur(3px)' }, { opacity: 1, transform: 'none', filter: 'blur(0)' }],
    { duration: 240, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)' },
  );
}

/** How far the running downloads are, from 0 to 1, or null when nothing is downloading. */
function progress() {
  let total = 0;
  let done = 0;
  for (const source of sources) {
    if (source.state !== 'adding') continue;
    const live = new Map((source.live || []).map(item => [item.key, item]));
    const wanted = source.data ? source.data.items.filter(item => BUCKET[item.status] === 'ready') : source.live || [];
    for (const item of wanted) {
      const now = live.get(item.key);
      total++;
      if (now) done += now.status === 'working' ? (now.percent || 0) / 100 : 1;
    }
  }
  return total ? done / total : null;
}

/** The bar at the bottom: where music goes, and the one button that fetches it. */
function drawBar() {
  const ready = sources.reduce((total, source) => total + readyIn(source), 0);
  const busy = sources.some(source => source.state === 'adding');
  const reading = sources.some(source => ['waiting', 'reading'].includes(source.state));

  $('#go').setAttribute('aria-disabled', String(!ready));
  setText($('#go .label'), ready ? `Download ${count(ready, 'track')}`
    : busy ? 'Downloading…'
    : reading ? 'Looking up…'
    : sources.length ? 'Nothing to download'
    : 'Download');

  $('#dest').title = setup.library;
  $('#dest').textContent = setup.library;
  $('#checks').textContent = setup.checks.length
    ? `Skips songs already in ${setup.checks.join(' and ')}`
    : 'Skips songs already in your library';
  $('#change').setAttribute('aria-disabled', String(busy || choosing));

  const fraction = progress();
  $('#bar').dataset.state = ready ? 'ready' : busy ? 'busy' : reading ? 'reading' : 'idle';
  $('#bar').style.setProperty('--progress', fraction ?? 0);
  $('#add').dataset.empty = String(!sources.length);
  drawChecked();
}

/** The folders checked for songs already on this computer, under "Folders to check". */
function drawChecked() {
  const locked = off($('#change'));
  const folders = setup.checks.map(folder =>
    `<li><span>${esc(folder)}</span><button class="link" data-path="${esc(folder)}" aria-label="Stop checking ${esc(folder)}" aria-disabled="${locked}">Remove</button></li>`).join('');
  swap($('#checked'), `<div id="checked" class="fold" data-open="${checksOpen}"${checksOpen ? '' : ' inert'} tabindex="-1"><div class="fold-in"><div class="checked">`
    + `<p>Songs found in these folders are not downloaded again.</p><ul>${folders}</ul>`
    + `<button class="link" data-add aria-disabled="${locked}">Add a folder</button></div></div></div>`);
  $('#choose').setAttribute('aria-expanded', String(checksOpen));
}

/* ---------- 8. Remembering ---------- */

/* Links survive a reload. What they contain is looked up again, so it is never stale. */
const save = () => {
  try {
    localStorage.mixcrate = JSON.stringify(sources.map(({ url, job, open }) => ({ url, job, open })));
  } catch {}
};

const stored = text => {
  try {
    return JSON.parse(text || '[]').filter(entry => typeof entry?.url === 'string');
  } catch {
    return [];
  }
};

const adopt = entry => ({
  id: nextId++,
  url: entry.url,
  open: !!entry.open,
  job: entry.job,
  filter: null,
  state: entry.job ? 'adding' : 'waiting',
});

/** Pick a download back up after a reload. */
const resume = source =>
  follow(source).catch(error => {
    source.job = null;
    if (!sources.includes(source)) return;
    save();
    if (error.status === 404) {  // MixCrate was restarted since, so the job is gone: look the link up afresh
      source.state = 'waiting';
      drawOne(source);
      pump();
    } else {
      broke(source, error);
    }
  });

function restore() {
  let text = '';
  try { text = localStorage.mixcrate; } catch {}
  sources = stored(text).map(adopt);
  draw();
  sources.filter(source => source.job).forEach(resume);
  pump();
}

/* Another tab changed the list: follow it. A link removed there is removed here too. */
addEventListener('storage', event => {
  if (event.key !== 'mixcrate') return;
  const now = stored(event.newValue);
  const fresh = [];
  sources = sources.filter(source => now.some(entry => entry.url === source.url));
  for (const entry of now) {
    const source = sources.find(candidate => candidate.url === entry.url);
    if (!source) {
      fresh.push(adopt(entry));
    } else if (entry.job && source.state !== 'adding') {
      source.job = entry.job;
      source.state = 'adding';
      source.live = [];
      source.finished = null;
      drawOne(source);
      resume(source);
    }
  }
  sources = [...fresh, ...sources];
  draw();
  fresh.filter(source => source.job).forEach(resume);
  pump();
});

/* ---------- 9. Events ---------- */

$('#drop').onsubmit = event => {
  event.preventDefault();
  const box = $('#paste');
  if (!box.value.trim()) return box.focus();
  add(box.value);
  box.value = '';
  box.focus();
};

/* Enter looks up; Shift+Enter makes a new line. */
$('#paste').onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $('#drop').requestSubmit();
  }
};

/* A link pasted anywhere on the Add music screen is looked up straight away. */
document.addEventListener('paste', event => {
  const target = event.target;
  const inPasteBox = target.id === 'paste';
  if ($('#add').hidden || (!inPasteBox && target.matches?.('input,textarea'))) return;
  const text = event.clipboardData.getData('text/plain');
  if (!hasLink(text) || (inPasteBox && target.value.trim())) return;  // plain words, or adding to a draft: leave it alone
  event.preventDefault();
  add(text);
});

/* Links can be dropped anywhere on the Add music screen. */
const dragged = event =>
  !$('#add').hidden && [...event.dataTransfer.types].some(type => type === 'text/uri-list' || type === 'text/plain');

document.addEventListener('dragover', event => {
  if (dragged(event)) {
    event.preventDefault();
    document.body.classList.add('dropping');
  }
});
document.addEventListener('dragleave', event => {
  if (!event.relatedTarget) document.body.classList.remove('dropping');  // left the window
});
document.addEventListener('drop', event => {
  document.body.classList.remove('dropping');
  if (!dragged(event)) return;
  event.preventDefault();
  const text = event.dataTransfer.getData('text/uri-list') || event.dataTransfer.getData('text/plain');
  add(text.split(/\r?\n/).filter(line => !line.startsWith('#')).join('\n'));
});

const off = button => button.getAttribute('aria-disabled') === 'true';

/* Every button inside a card carries data-act. */
$('#sources').onclick = async event => {
  const button = event.target.closest('[data-act]');
  if (!button) return;
  const source = sources.find(candidate => 's' + candidate.id === button.closest('.src').id);
  const act = button.dataset.act;
  fail();
  if (off(button)) return;

  if (act === 'stop') {
    source.stopping = true;
    drawOne(source);
    post(`/api/jobs/${source.job}/stop`).catch(error => {
      source.stopping = false;
      drawOne(source);
      fail(said(error));
    });
    return;
  }
  if (act === 'remove') {
    if (source.job) post(`/api/jobs/${source.job}/stop`).catch(() => {});
    sources = sources.filter(other => other !== source);
    save();
    draw();
    $('#paste').focus();
    say(`Removed ${source.data?.title || origin(source.url)}.`);
    return;
  }
  if (act === 'again') {
    source.finished = null;
    source.state = 'waiting';
    drawOne(source);
    pump();
    return;
  }
  if (act === 'reveal') {
    try { await post('/api/reveal', { path: button.dataset.path }); } catch (error) { fail(said(error)); }
    return;
  }
  if (act === 'open') source.open = !source.open;
  if (act === 'all') source.all = true;
  if (act === 'filter') {
    source.filter = source.filter === button.dataset.k ? null : button.dataset.k;
    source.open = true;
  }
  save();
  drawOne(source);
};

/* Pointing at a spine or a row names that track under the strip and lifts its spine. */
$('#sources').addEventListener('pointerover', event => {
  const element = event.target.closest('.src');
  const source = element && sources.find(candidate => 's' + candidate.id === element.id);
  if (!source) return;
  const mark = event.target.closest('.crate i[data-n], .rows li[data-n]');
  const inside = event.target.closest('.crate, .rows');
  const next = mark ? +mark.dataset.n : inside ? source.peek : null;  // between two spines, keep the last one
  if (source.peek === next) return;
  source.peek = next;
  drawOne(source);
});
$('#sources').addEventListener('pointerleave', () => {
  sources.forEach(source => {
    if (source.peek == null) return;
    source.peek = null;
    drawOne(source);
  });
});

$('#go').onclick = () => {
  fail();
  byAge().filter(readyIn).forEach(start);
};

/* ---------- 10. Folders ---------- */

let choosing = false;            // a folder request is on its way to the server
let typing = 'library-folder';   // which request the typed-path form is for
let checksOpen = false;          // the "Folders to check" panel is showing

/** Ask for a folder path in the page, where the computer has no folder dialog to offer. */
function typeFolder(route) {
  typing = route;
  $('#folder').hidden = false;
  $('#path').placeholder = route === 'library-folder' ? '~/Downloads/MixCrate' : '~/Desktop';
  $('#path').value = '';
  $('#path').focus();
}

/**
 * Change where music is saved ('library-folder'), or which folders are checked for songs
 * already on this computer ('check-folders' adds one, 'check-folders/remove' drops one).
 * With no path the server opens the system's folder dialog.
 */
/** Look every link up again: what counts as "already have", or where it is, may have changed. */
function lookAgain() {
  era++;
  sources.forEach(source => {
    if (source.state === 'ready') {
      source.finished = null;
      source.state = 'waiting';
    }
  });
  sources.forEach(drawOne);
  pump();
}

async function useFolder(route, path) {
  if (choosing) return;
  if (!path && !setup.picker) return typeFolder(route);
  choosing = true;
  drawBar();
  fail();
  try {
    const result = await post('/api/' + route, { path });
    if (result.cancelled) return;
    if (setup.id !== result.id) newLibrary();
    setup = result;
    if (!$('#folder').hidden) {
      $('#folder').hidden = true;
      $(route === 'library-folder' ? '#change' : '#choose').focus();
    }
    drawBar();
    drawLayouts();
    say(route === 'library-folder' ? `Saving to ${result.library}.` : $('#checks').textContent + '.');
    if (result.note) fail(result.note);
    lookAgain();
  } catch (error) {
    if (!path) typeFolder(route);
    fail(said(error));
  } finally {
    choosing = false;
    drawBar();
  }
}

$('#change').onclick = event => {
  if (!off(event.currentTarget)) useFolder('library-folder');
};
$('#choose').onclick = () => {
  checksOpen = !checksOpen;
  if (checksOpen) fold($('#layouts'), $('#arrange'), false);  // one panel at a time
  drawBar();
};
$('#checked').onclick = event => {
  const button = event.target.closest('button');
  if (!button || off(button)) return;
  useFolder(button.dataset.path ? 'check-folders/remove' : 'check-folders', button.dataset.path);
};
$('#folder').onsubmit = event => {
  event.preventDefault();
  useFolder(typing, $('#path').value);
};
$('#nofolder').onclick = () => {
  $('#folder').hidden = true;
  $('#change').focus();
};
/* Escape closes whatever the dock has open and hands focus back to what opened it. */
$('#bar').addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (!$('#folder').hidden) {
    $('#nofolder').click();
  } else if (checksOpen) {
    checksOpen = false;
    drawBar();
    $('#choose').focus();
  } else if ($('#layouts').dataset.open === 'true') {
    fold($('#layouts'), $('#arrange'), false);
    $('#arrange').focus();
  }
});

/* How the library is split into folders. Picking a ready-made structure uses it from the next download on. */

let picked = '';     // the structure whose example is showing, which may not be in use yet
let applying;        // waits for the arrow keys to settle on a choice
let trialled = 0;
let arranging = false;
const layoutNow = () => setup.layouts?.find(layout => layout.id === setup.layout);

/**
 * Paths as the rows of a folder tree, sorted as a file browser sorts them. Folders that hold nothing but
 * another folder share a row. A track keeps its key in every structure, so its row can travel.
 */
function treeRows(paths) {
  const root = { folders: new Map(), files: [] };
  paths.forEach((path, index) => {
    const names = path.split('/');
    const file = names.pop();
    let here = root;
    for (const name of names) {
      if (!here.folders.has(name)) here.folders.set(name, { folders: new Map(), files: [] });
      here = here.folders.get(name);
    }
    here.files.push({ key: `track ${index}`, name: file });
  });
  const rows = [];
  const sorted = (list, name) => list.sort((a, b) => name(a).localeCompare(name(b), undefined, { numeric: true }));
  const walk = (folder, path, depth) => {
    for (let [name, inside] of sorted([...folder.folders], entry => entry[0])) {
      while (inside.folders.size === 1 && !inside.files.length) {
        const [[next, deeper]] = inside.folders;
        name += ` / ${next}`;
        inside = deeper;
      }
      rows.push({ key: `folder ${path}/${name}`, name, depth, folder: true });
      walk(inside, `${path}/${name}`, depth + 1);
    }
    for (const file of sorted(folder.files, entry => entry.name)) rows.push({ ...file, depth });
  };
  walk(root, '', 0);
  return rows;
}

const INDENT = 18;
const TRAVEL = 'cubic-bezier(0.5, 0, 0.15, 1)';  // away gently, home softly
let drawnTree = '';
let pouring = { timer: 0, into: '' };  // a pile that is about to be sorted

/** Show the folders some paths make. Tracks travel from where they are now, even halfway through a move. */
function drawTree(paths, still = false) {
  const tree = $('#treeview');
  const wanted = JSON.stringify(paths);
  if (wanted === drawnTree || wanted === pouring.into) return;
  clearTimeout(pouring.timer);
  pouring.into = '';
  drawnTree = wanted;
  tree.querySelectorAll('.gone').forEach(row => row.remove());
  const before = new Map([...tree.children].map(row => [row.dataset.key, { row, box: row.getBoundingClientRect(), depth: Number(row.dataset.depth) }]));
  const top = tree.getBoundingClientRect().top;
  tree.getAnimations({ subtree: true }).forEach(motion => motion.cancel());

  const rows = treeRows(paths).map(({ key, name, depth, folder }) => {
    const row = before.get(key)?.row || document.createElement('li');
    row.className = folder ? 'dir' : 'file';
    row.dataset.key = key;
    row.dataset.depth = depth;
    row.style.setProperty('--d', depth);
    row.textContent = row.title = name;
    return row;
  });
  tree.replaceChildren(...rows);
  if (still || calm.matches || !before.size || $('#layouts').dataset.open !== 'true') return;

  const after = rows.map(row => row.getBoundingClientRect());
  let track = 0;
  let opening = 0;
  rows.forEach((row, index) => {
    const was = before.get(row.dataset.key);
    const folder = row.className === 'dir';
    if (was) {
      const x = was.box.left - after[index].left + (was.depth - row.dataset.depth) * INDENT;
      const y = was.box.top - after[index].top;
      const delay = folder ? 0 : 45 * track++;
      if (Math.abs(x) < 1 && Math.abs(y) < 1) return;
      row.animate([{ transform: `translate(${x}px, ${y}px)` }, { transform: 'none' }], { duration: 460, delay, easing: TRAVEL, fill: 'backwards' });
      // Lit while it travels, then back among the others.
      if (!folder) row.animate([{ color: 'var(--accent)' }, { color: 'var(--accent)', offset: 0.7 }, {}], { duration: 900, delay, fill: 'backwards' });
    } else {
      const timing = { duration: 320, delay: 120 + 55 * opening++, fill: 'backwards' };
      row.animate([{ opacity: 0, transform: 'translateX(-8px)' }, {}], { ...timing, easing: 'ease-out' });
      row.animate([{ transform: 'scale(0.2)' }, {}], { ...timing, easing: POP, pseudoElement: '::before' });
    }
  });
  // Folders nothing is in any more fade where they stood.
  const here = new Set(rows);
  for (const { row, box } of before.values()) {
    if (here.has(row)) continue;
    row.classList.add('gone');
    row.ariaHidden = 'true';
    row.style.top = `${box.top - top}px`;
    tree.append(row);
    row.animate([{}, { opacity: 0, transform: 'translateX(8px)' }], { duration: 160, easing: 'ease-in', fill: 'forwards' }).onfinish = () => row.remove();
  }
}

/** The same tracks in one loose pile, then sorted into their folders. */
function pourTree() {
  if (calm.matches || pouring.into || !drawnTree) return;
  const into = drawnTree;
  const paths = JSON.parse(into);
  drawTree(paths.map(path => path.split('/').pop()), true);
  pouring = {
    into,
    timer: setTimeout(() => { pouring.into = ''; drawTree(paths); }, 320),
  };
}

/** The pieces a structure of your own can use, in words. */
const PIECES = { playlist: 'Playlist', artist: 'Artist', title: 'Title', album: 'Release', genre: 'Genre', 'bpm:03d': 'BPM',
  tempo: 'Tempo range', camelot: 'Key', month: 'Month added', year: 'Year', source: 'Source', 'track:02d': 'Track number', quality: 'Quality' };

function drawLayouts() {
  if (!setup.layouts) return;
  setText($('#arrange'), `Folders: ${layoutNow().name.toLowerCase()}`);
  picked ||= setup.layout;
  const shown = setup.layouts.find(layout => layout.id === picked);
  const own = picked === 'custom';
  if (!$('#layout label')) {
    $('#layout').insertAdjacentHTML('beforeend', setup.layouts.map(({ id, name }) =>
      `<label><input type="radio" name="layout" value="${id}"><span>${esc(name)}</span></label>`).join(''));
    // Room for the longest example, so the panel keeps its height while structures change.
    $('#treeview').style.setProperty('--rows', Math.max(...setup.layouts.map(layout => treeRows(layout.example).length)));
  }
  $(`#layout [value="${picked}"]`).checked = true;
  let { about, example } = shown;
  const form = $('#own');
  if (own && form.hidden) {
    // Until one has been written, it starts from the structure in use.
    const fresh = setup.layout !== 'custom' && shown.folder === setup.layouts.find(layout => layout.id === 'artist').folder;
    const base = fresh ? layoutNow() : shown;
    example = base.example;
    form.folder.value = base.folder === '.' ? '' : base.folder;
    form.file.value = base.file.replace(/\.\{ext\}$/, '');
    form.extras.checked = base.extras;
  } else if (own && ownEdited()) {
    example = null;  // what is being written stays on show
  }
  form.hidden = !own;
  if (example) {
    setText($('#about'), about);
    drawTree(example);
  }
  offerMove();
  if (!arranging) {
    setText($('#move span'), `New downloads use this. ${count(setup.tracks, 'saved track')} can move into it too.`);
    setText($('#move button'), setup.tracks === 1 ? 'Move it' : 'Move them');
  }
  $('#move button').setAttribute('aria-disabled', String(arranging));
}

/** Whether the form holds something other than the structure of your own that is saved. */
function ownEdited() {
  const form = $('#own');
  const saved = setup.layouts.find(layout => layout.id === 'custom');
  return form.folder.value.trim().replace(/^\/+|\/+$/g, '') !== saved.folder.replace(/^\.$/, '')
    || form.file.value.trim().replace(/\.\{ext\}$/, '') !== saved.file.replace(/\.\{ext\}$/, '') || form.extras.checked !== saved.extras;
}

/** Moving is offered for the structure in use, so not while a different one is being written. */
function offerMove() {
  const own = picked === 'custom';
  const offered = picked === setup.layout && !(own && ownEdited());
  $('#move').hidden = !setup.tracks || (own && !offered);
  // A ready-made structure is in use a moment after it is picked. The row keeps its place until then.
  $('#move').classList.toggle('soon', !offered);
}

let layoutTurn = 0;  // goes up with every choice, so a late answer cannot undo a newer one

async function useLayout(body) {
  const mine = ++layoutTurn;
  fail();
  try {
    setup = await post('/api/layout', body);
    if (mine === layoutTurn) picked = setup.layout;
    drawBar();
    drawLayouts();
    say(`New downloads are saved ${layoutNow().name.toLowerCase()}.`);
    if (setup.note) fail(setup.note);
  } catch (error) {
    if (mine === layoutTurn && body.layout !== 'custom') {  // what was typed for a structure of your own stays
      picked = setup.layout;
      drawLayouts();
    }
    fail(said(error));
  }
}

$('#arrange').onclick = () => {
  const show = $('#layouts').dataset.open !== 'true';
  checksOpen = false;
  drawBar();
  picked = '';
  $('#own').hidden = true;
  drawLayouts();
  fold($('#layouts'), $('#arrange'), show);
  if (show) pourTree();
  if (show) refreshSetup();  // the number of saved tracks may have grown
};
async function refreshSetup() {
  try {
    setup = await api('/api/setup');
    drawLayouts();
  } catch {}
}
$('#layout').onchange = event => {
  const choice = picked = event.target.value;
  layoutTurn++;
  drawLayouts();
  clearTimeout(applying);
  if (choice !== 'custom') applying = setTimeout(() => useLayout({ layout: choice }), 350);
};

/* A structure of your own shows what it makes while it is being written. */
const ownLayout = () => ({ layout: 'custom', folder: $('#own').folder.value, file: $('#own').file.value, extras: $('#own').extras.checked });
let writing;
let lastField = $('#own').folder;
$('#pieces').innerHTML = Object.entries(PIECES).map(([field, name]) => `<button type="button" class="chip" data-piece="{${field}}">${name}</button>`).join('');
$('#own').addEventListener('focusin', event => { if (event.target.matches('input[name="folder"], input[name="file"]')) lastField = event.target; });
$('#own').addEventListener('input', () => {
  offerMove();
  clearTimeout(writing);
  writing = setTimeout(async () => {
    const turn = ++trialled;
    try {
      const { example } = await post('/api/layout/preview', ownLayout());
      if (turn !== trialled) return;
      drawTree(example);
      setText($('#about'), 'Folders and names put together from the pieces you choose.');
    } catch (error) {
      if (turn === trialled) setText($('#about'), said(error));
    }
  }, 200);
});
$('#pieces').onclick = event => {
  const piece = event.target.closest('[data-piece]')?.dataset.piece;
  if (!piece) return;
  const { selectionStart: from, selectionEnd: to, value } = lastField;
  // Pieces are kept apart: a new folder level in the folders, a dash in the names.
  const before = value.slice(0, from);
  const joint = !before || /[\s/\-_([]$/.test(before) ? '' : lastField.name === 'folder' ? '/' : ' - ';
  lastField.setRangeText(joint + piece, from, to, 'end');
  lastField.focus();
  lastField.dispatchEvent(new Event('input', { bubbles: true }));
};
$('#own').onsubmit = event => {
  event.preventDefault();
  busy(event.target, () => useLayout(ownLayout()));
};

/** Move what is already saved into the structure in use. */
$('#move button').onclick = async () => {
  if (arranging) return;
  arranging = true;
  $('#treeview').classList.add('busy');
  fail();
  drawLayouts();
  setText($('#move button'), 'Moving…');
  try {
    const { id } = await post('/api/arrange', {});
    let job;
    do {
      await pause(300);
      job = await api('/api/jobs/' + id);
      const done = job.items.filter(item => item.status !== 'working').length;
      setText($('#move span'), job.queued ? 'Waiting for the downloads to finish.' : `${done} of ${count(setup.tracks, 'track')} checked.`);
    } while (job.state === 'running');
    if (job.state !== 'done') throw Object.assign(Error(job.error || 'Moving was stopped.'), { hint: job.hint });
    const { moved = 0, failed = 0 } = job.report.counts;
    notice(moved ? `${count(moved, 'track')} moved. Playlists point to the new places.` : 'Every track is in place already.',
      { label: 'Show folder', run: () => $('#show').click() });
    if (moved) {
      pourTree();
      lookAgain();
    }
    if (failed) fail(`${count(failed, 'track')} could not be moved:\n${job.report.results.filter(result => result.status === 'failed').map(result => `${result.label}: ${result.detail}`).join('\n')}`);
  } catch (error) {
    fail(said(error));
  } finally {
    arranging = false;
    $('#treeview').classList.remove('busy');
    drawLayouts();
  }
};

$('#show').onclick = () => {
  fail();
  post('/api/reveal', {}).catch(error => fail(said(error)));
};

/* The dock covers the foot of the page, so scrolling to a focused control stops above it. */
new ResizeObserver(() => document.documentElement.style.setProperty('--dock-room', `${$('#bar').offsetHeight}px`)).observe($('#bar'));

/* How many spines fit depends on the width, so cards are redrawn after a resize. */
let resized;
addEventListener('resize', () => {
  clearTimeout(resized);
  resized = setTimeout(() => sources.forEach(drawOne), 150);
});

/* ---------- 11. Tabs ---------- */

/** What each tab does when it is opened. The files after this one add theirs. */
const opened = {
  add() { sources.forEach(drawOne); },  // strips are sized to the page, which had no width while hidden
};

function open(view) {
  fail();
  document.querySelectorAll('.view').forEach(section => { section.hidden = section.id !== view; });
  document.querySelectorAll('#nav button').forEach(button =>
    (button.dataset.v === view ? button.setAttribute('aria-current', 'page') : button.removeAttribute('aria-current')));
  opened[view]?.();
}

$('#nav').onclick = event => {
  const tab = event.target.closest('[data-v]');
  if (tab) open(tab.dataset.v);
};

/* ---------- Start ---------- */

if (!CSS.supports('field-sizing', 'content')) {
  // Older browsers: grow the paste box by hand as lines are added.
  $('#paste').addEventListener('input', event => {
    event.target.style.height = 'auto';
    event.target.style.height = `${event.target.scrollHeight}px`;
  });
}

$('#empty .crate').innerHTML = Array.from({ length: 60 }, (_, index) => `<i style="--h:${ghostHeight(index)}"></i>`).join('');
$('#empty .ruler').innerHTML = ruler(60);

api('/api/setup')
  .then(result => {
    setup = result;
    drawLayouts();
    $('#show').textContent = result.picker ? 'Show in Finder' : 'Show folder';
  })
  .catch(error => fail(said(error)))
  .finally(restore);
