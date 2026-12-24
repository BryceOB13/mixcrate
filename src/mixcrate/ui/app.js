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
 *  10. Uploads            files sent from this computer
 *  11. Folders            where music is saved and which folders are checked
 *  12. Library, set plans and artists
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
  missing: 'Needs a file', failed: 'Failed', working: 'Downloading', waiting: 'Waiting',
};

/** The counts under a crate strip, in the order they appear. Each one filters the rows. */
const TALLY = [['ready', 'Ready'], ['have', 'Already have'], ['find', 'Need a file'], ['failed', 'Failed']];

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
  } else if (bucket(item) === 'failed') {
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
  const missing = totals.find || 0;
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
        + (finished.removed.length ? ` No longer in the source: ${esc(finished.removed.join(', '))}.` : '')
        + '</p>'
      : '';
    const needs = missing && !busy && !rereading
      ? `<p class="note">${count(missing, 'track')} here ${missing === 1 ? 'has' : 'have'} no file to download. <button class="link" data-act="files">Upload files</button> and they fill in here.</p>`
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
      + outcome + needs + warnings
      + `<div class="fold" data-open="${!!source.open}"${source.open && !rereading ? '' : ' inert'}><div class="fold-in">${rows}</div></div>`;
  } else if (source.state === 'ready') {
    body = '<p class="note">No tracks here.</p>';
  }

  const look = reading ? (rereading ? ' rereading' : ' loading') : '';
  return `<article class="src${look}" id="s${source.id}" tabindex="-1" aria-label="${esc(title)}" aria-busy="${busy || source.state === 'reading'}" data-state="${source.state}">`
    + `<header class="head"><div class="sleeve">${art}${sticker}</div><div class="title"><h3 title="${esc(title)}">${esc(title)}</h3><p class="meta">${line}</p></div><div class="acts">${actions}</div></header>`
    + body + '</article>';
}

/** The files sent from this computer, as one card above the links. */
function drawUps() {
  const having = status => ups.filter(upload => upload.status === status).length;
  const left = having('waiting') + having('working');
  const summary = [
    left ? `${ups.length - left} of ${ups.length} done` : '',
    having('imported') && `${having('imported')} added`,
    having('duplicate') && `${having('duplicate')} already in your library`,
    having('failed') && `${having('failed')} failed`,
  ].filter(Boolean).join(', ');
  const KIND_OF_UPLOAD = { waiting: 'find', working: 'working', imported: 'have', duplicate: 'have', failed: 'failed' };

  const rows = ups.map((upload, index) => {
    const kind = KIND_OF_UPLOAD[upload.status];
    const detail = upload.path
      ? `<span class="why"><button class="link" data-up="reveal" data-path="${esc(upload.path)}">Show file</button></span>`
      : upload.error ? `<span class="why">${esc(upload.error)}</span>` : '';
    return `<li class="${kind}"><span class="n">${String(index + 1).padStart(2, '0')}</span>`
      + `<span class="what"><b>${esc(upload.label || upload.file.name)}</b></span><span class="len n"></span>`
      + `<span class="st"><i class="sw ${kind}"></i>${UP[upload.status]}</span>${detail}</li>`;
  }).join('');

  const retry = !left && having('failed') ? '<button class="link" data-up="retry">Try failed again</button>' : '';
  const html = `<article class="src uploads" tabindex="-1" aria-label="Uploads" aria-busy="${!!left}">`
    + '<header class="head"><div class="art" aria-hidden="true"><svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4m0 0L7 9m5-5 5 5M5 20h14"/></svg></div>'
    + `<div class="title"><h3>Uploads</h3><p class="meta summary">${summary}</p></div>`
    + `<div class="acts">${retry}<button class="link" data-up="clear">${left ? 'Stop' : 'Clear'}</button></div></header>`
    + `<ol class="rows" tabindex="0" aria-label="Uploaded files">${rows}</ol></article>`;

  const old = $('#sent').firstElementChild;
  if (!ups.length) rearrange(() => $('#sent').replaceChildren());
  else if (old) swap(old, html);
  else rearrange(() => { $('#sent').innerHTML = html; });
  drawBar();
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
  $('#change').setAttribute('aria-disabled', String(busy || choosing || sending));

  const fraction = progress();
  $('#bar').dataset.state = ready ? 'ready' : busy ? 'busy' : reading ? 'reading' : 'idle';
  $('#bar').style.setProperty('--progress', fraction ?? 0);
  $('#add').dataset.empty = String(!sources.length && !ups.length);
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

/* Files and links can be dropped anywhere on the Add music screen. */
const dragged = event =>
  !$('#add').hidden && [...event.dataTransfer.types].some(type => type === 'Files' || type === 'text/uri-list' || type === 'text/plain');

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
  if (event.dataTransfer.files.length) return send(event.dataTransfer.files);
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

  if (act === 'files') return $('#files').click();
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

/* ---------- 10. Uploads ---------- */

/* Files go up one at a time. Each is organized, tagged and analyzed the same way a download is. */
let ups = [];
let sending = false;
let upId = 1;
const UP = { waiting: 'Waiting', working: 'Adding…', imported: 'Added', duplicate: 'In library', failed: 'Failed' };

function send(files) {
  fail();
  for (const file of files) {
    const ok = setup.formats.includes(file.name.split('.').pop().toLowerCase());
    ups.push({
      id: upId++,
      file,
      status: ok ? 'waiting' : 'failed',
      error: ok ? '' : `Not an audio file. Use ${setup.formats.join(', ')}.`,
    });
  }
  drawUps();
  pumpUps();
}

async function pumpUps() {
  if (sending) return;
  sending = true;
  let added = 0;
  let upload;
  while ((upload = ups.find(candidate => candidate.status === 'waiting'))) {
    upload.status = 'working';
    drawUps();
    try {
      const body = new FormData();
      body.append('file', upload.file);
      const result = await api('/api/upload', { method: 'POST', body });
      Object.assign(upload, { status: result.status, label: result.label, path: result.path, error: '' });
      added++;
    } catch (error) {
      Object.assign(upload, { status: 'failed', error: said(error) });
    }
    drawUps();
  }
  sending = false;
  drawBar();
  if (ups.length) say($('#sent .summary').textContent);
  if (added) {
    // A new file may be the one a playlist was waiting for: look those links up again.
    sources.forEach(source => {
      if (source.state === 'ready' && items(source).some(item => bucket(item) === 'find')) {
        source.state = 'waiting';
        drawOne(source);
      }
    });
    pump();
  }
}

$('#pick').onclick = () => $('#files').click();
$('#files').onchange = event => {
  const picked = [...event.target.files];
  event.target.value = '';
  if (picked.length) send(picked);
};

$('#sent').onclick = async event => {
  const button = event.target.closest('[data-up]');
  if (!button) return;
  fail();
  if (button.dataset.up === 'reveal') return post('/api/reveal', { path: button.dataset.path }).catch(error => fail(said(error)));
  if (button.dataset.up === 'retry') {
    ups.forEach(upload => { if (upload.status === 'failed') upload.status = 'waiting'; });
    drawUps();
    return pumpUps();
  }
  // "Stop" keeps what is done and the file being added; "Clear" empties the list.
  const left = ups.some(upload => upload.status === 'waiting' || upload.status === 'working');
  ups = left ? ups.filter(upload => upload.status !== 'waiting') : [];
  drawUps();
  if (!ups.length) $('#pick').focus();
};

/* ---------- 11. Folders ---------- */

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
async function useFolder(route, path) {
  if (choosing) return;
  if (!path && !setup.picker) return typeFolder(route);
  choosing = true;
  drawBar();
  fail();
  try {
    const result = await post('/api/' + route, { path });
    if (result.cancelled) return;
    setup = result;
    era++;
    if (!$('#folder').hidden) {
      $('#folder').hidden = true;
      $(route === 'library-folder' ? '#change' : '#choose').focus();
    }
    drawBar();
    say(route === 'library-folder' ? `Saving to ${result.library}.` : $('#checks').textContent + '.');
    if (result.note) fail(result.note);
    // What counts as "already have" may have changed, so every link is looked up again.
    sources.forEach(source => {
      if (source.state === 'ready') {
        source.finished = null;
        source.state = 'waiting';
      }
    });
    sources.forEach(drawOne);
    pump();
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
  }
});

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

/* ---------- 12. Library, set plans and artists ---------- */

const table = (heads, rows, name = '') =>
  `<div class="table ${name}"><table><thead><tr>${heads.map(head => `<th>${head}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;

/** Run a form's action with its buttons disabled, showing any error it raises. */
async function busy(form, action) {
  fail();
  // aria-disabled rather than disabled, so the button that was pressed keeps the keyboard focus.
  const buttons = [...form.querySelectorAll('button')];
  if (buttons.some(button => button.ariaDisabled === 'true')) return;
  buttons.forEach(button => { button.ariaDisabled = 'true'; });
  try {
    await action();
  } catch (error) {
    fail(said(error));
  } finally {
    buttons.forEach(button => { button.ariaDisabled = null; });
  }
}

$('#nav').onclick = event => {
  const tab = event.target.closest('[data-v]');
  if (!tab) return;
  const view = tab.dataset.v;
  fail();
  document.querySelectorAll('.view').forEach(section => { section.hidden = section.id !== view; });
  document.querySelectorAll('#nav button').forEach(button =>
    (button === tab ? button.setAttribute('aria-current', 'page') : button.removeAttribute('aria-current')));
  if (view === 'add') sources.forEach(drawOne);  // strips are sized to the page, which had no width while hidden
  if (view === 'library') load();
  if (view === 'artists') people();
};

/** 0.109 -> "0.11", and nothing at all for a track that has not been analysed. */
const fixed = (value, digits) => (value == null ? '' : Number(value).toFixed(digits));

/** Energy from 0 to 1, as a small level meter beside the number. */
const meter = energy => (energy == null ? '' : `<span class="meter" style="--v:${Number(energy) || 0}"></span>${esc(energy)}`);

const trackCell = track => `<td class="track"><b>${esc(track.title)}</b><span class="by">${esc(track.artist)}</span></td>`;

/* data-l names a figure where the column headings are hidden, on narrow screens. */
function libraryRow(track) {
  return '<tr>'
    + trackCell(track)
    + `<td class="release" data-l="Release">${esc(track.album)}</td>`
    + `<td class="n" data-l="BPM">${esc(track.bpm)}</td>`
    + `<td class="n" data-l="Key"><span class="key">${esc(track.camelot)}</span> <span class="dim">${esc(track.key)}</span></td>`
    + `<td class="n" data-l="Energy">${meter(track.energy)}</td>`
    + `<td class="n dim file" data-l="File">${esc(track.quality)}</td>`
    + `<td class="get"><a class="link" href="/api/tracks/${track.id}/file" download aria-label="Download ${esc(track.title)}">Download</a></td>`
    + '</tr>';
}

function planRow(step) {
  return '<tr>'
    + `<td class="n dim pos">${step.position}</td>`
    + trackCell(step)
    + `<td class="n" data-l="BPM">${esc(step.bpm)}</td>`
    + `<td class="n" data-l="Key"><span class="key">${esc(step.camelot)}</span></td>`
    + `<td class="n" data-l="Energy">${meter(step.energy)}</td>`
    + `<td class="dim why">${esc(String(step.rationale ?? '').replaceAll('->', '→'))}</td>`
    + '</tr>';
}

/** The planned set as a crate: one spine per track in play order, as tall as its energy. */
function planStrip(steps) {
  // Heights run from the set's quietest track to its loudest, so the shape of the set is easy to see.
  const levels = steps.map(step => Number(step.energy) || 0);
  const low = Math.min(...levels);
  const span = Math.max(...levels) - low;
  const height = level => (span < 0.02 ? 0.6 : 0.22 + 0.78 * (level - low) / span).toFixed(2);
  const roomy = ($('#set').clientWidth - 30) / steps.length >= ROOMY;
  const spines = steps.map((step, index) =>
    `<i class="have" style="--h:${height(levels[index])}">${roomy ? `<b>${esc(step.title)}</b>` : ''}</i>`).join('');
  return `<div class="tray plan-strip${roomy ? ' roomy' : ''}" aria-hidden="true">`
    + `<div class="crate">${spines}</div><div class="ruler">${ruler(steps.length, roomy ? 1 : 5)}</div></div>`
    + `<p class="readout" aria-hidden="true"><span class="what">${PLAN_READOUT}</span><span class="scale">Taller = more energy</span></p>`;
}

let asked = 0;  // library searches sent, so a slow early reply never replaces a later one

/** Fill the Library table from the filter form. */
async function load() {
  const turn = ++asked;
  const query = new URLSearchParams([...new FormData($('#filter'))].filter(([, value]) => value));
  try {
    const tracks = await api('/api/library?' + query);
    if (turn !== asked) return;
    fail();
    $('#tracks').innerHTML = tracks.length
      ? `<p class="caption count">${count(tracks.length, 'track')}</p>`
        + table(['Track', 'Release', 'BPM', 'Key', 'Energy', 'File', ''], tracks.map(libraryRow), 'library')
      : `<p class="empty">${query.size ? 'No tracks match.' : 'Your library is empty. Paste a link or upload files under Add music to start it.'}</p>`;
  } catch (error) {
    fail(said(error));
  }
}

let timer;
$('#filter').oninput = () => {
  clearTimeout(timer);
  timer = setTimeout(load, 200);
};
$('#filter').onsubmit = event => {
  event.preventDefault();
  load();
};
for (let number = 1; number <= 12; number++) {
  for (const mode of 'AB') $('#filter').key.add(new Option(number + mode));  // Camelot codes, 1A to 12B
}

$('#planner').onsubmit = event => {
  event.preventDefault();
  const form = event.target;
  busy(form, async () => {
    const plan = await post('/api/plan', {
      playlist: form.playlist.value,
      curve: form.curve.value,
      limit: +form.limit.value || null,
    });
    planned = plan.steps;
    $('#set').innerHTML = (plan.steps.length ? planStrip(plan.steps) : '')
      + table(['', 'Track', 'BPM', 'Key', 'Energy', 'Why here'], plan.steps.map(planRow), 'plan')
      + (plan.skipped.length ? `<p class="dim">Not included: ${esc(plan.skipped.join(', '))}</p>` : '');
    say(`Set planned, ${count(plan.steps.length, 'track')}.`);
  });
};

/* Pointing at a spine of the planned set names that track and marks its row. Pointing at a row lifts its spine. */
let planned = [];
const PLAN_READOUT = 'Energy across the set';

function planPeek(index) {
  const what = $('#set .readout .what');
  if (!what) return;
  document.querySelectorAll('#set .plan-strip .crate i').forEach((spine, n) => spine.classList.toggle('peek', n === index));
  document.querySelectorAll('#set tbody tr').forEach((row, n) => row.classList.toggle('peek', n === index));
  const step = planned[index];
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

/* The energy shapes a set can follow: how far through the set (0 to 1) to how much energy (0 to 1). */
const SHAPES = {
  rising: x => x,
  falling: x => 1 - x,
  flat: () => 0.5,
  peak: x => (x < 0.7 ? x / 0.7 : 1 - (x - 0.7) / 0.6),
  wave: x => 0.5 + 0.5 * Math.sin(2 * Math.PI * (1.5 * x - 0.25)),
};
const SHAPE_SPINES = 64;

/** Until a set is planned, an empty crate stands in the shape the Energy choice asks for. */
function planShape() {
  const shape = SHAPES[$('#planner').curve.value] || SHAPES.rising;
  const height = index => (0.16 + 0.84 * shape(index / (SHAPE_SPINES - 1))).toFixed(2);
  const spines = document.querySelectorAll('#set .crate.ghost i');
  if (spines.length) return spines.forEach((spine, index) => spine.style.setProperty('--h', height(index)));  // glide to the new shape
  $('#set').innerHTML = '<div class="empty-crate shape" aria-hidden="true">'
    + `<div class="tray"><div class="crate ghost">${Array.from({ length: SHAPE_SPINES }, (_, index) => `<i style="--i:${index};--h:${height(index)}"></i>`).join('')}</div>`
    + `<div class="ruler">${ruler(SHAPE_SPINES)}</div></div>`
    + '<div class="guide"><p class="caption">Your set follows this shape, with keys and tempos that mix.</p>'
    + '<p class="caption">Taller = more energy</p></div></div>';
}

/* Choosing another energy reshapes the empty crate. A planned set stays as it is until it is planned again. */
$('#planner').curve.addEventListener('change', () => { if ($('#set .crate.ghost')) planShape(); });

async function people() {
  try {
    const artists = await api('/api/artists');
    $('#people').innerHTML = artists.length
      ? table(['Artist', 'Tags', 'Priority'], artists.map(artist =>
          `<tr><td>${esc(artist.artist_name)}</td><td>${esc(artist.tags.join(', '))}</td><td class="n">${artist.priority}</td></tr>`))
      : '<p class="empty">No artists imported yet.</p>';
  } catch (error) {
    fail(said(error));
  }
}

$('#upload').onsubmit = event => {
  event.preventDefault();
  busy(event.target, async () => {
    await api('/api/profiles', { method: 'POST', body: new FormData(event.target) });
    event.target.reset();
    await people();
    say('Artists imported.');
  });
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
planShape();

api('/api/setup')
  .then(result => {
    setup = result;
    $('#show').textContent = result.picker ? 'Show in Finder' : 'Show folder';
  })
  .catch(error => fail(said(error)))
  .finally(restore);
