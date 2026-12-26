/*
 * Pieces the Library and Plan a set share.
 *
 *   1. Small marks      covers, keys, energy meters, dates
 *   2. Toast            a line at the foot of the page, with a way back
 *   3. Player           plays any list of tracks and stays while tabs change
 *   4. Range            a slider with two handles over a picture of the values
 *   5. Sortable         drag to reorder, along a strip or down a table
 */

/* ---------- 1. Small marks ---------- */

/** 0.109 -> "0.11", and nothing at all for a track that has not been analysed. */
const fixed = (value, digits) => (value == null ? '' : Number(value).toFixed(digits));

/** Energy from 0 to 1, as a small level meter beside the number. */
const meter = energy => (energy == null ? ''
  : `<span class="meter" style="--v:${Number(energy) || 0}"></span>${fixed(energy, 2)}`);

const initials = track => (track.artist || track.title || '?').split(/\s+/).slice(0, 2).map(word => word[0]).join('').toUpperCase();

/** A track's picture. Its artist's initials stand in until it loads, and stay when there is none. */
const coverOf = track =>
  `<span class="cover" aria-hidden="true">${esc(initials(track))}<img src="/api/tracks/${track.id}/cover" alt="" loading="lazy" decoding="async"></span>`;

/* Neither event bubbles, so they are caught on the way down. */
document.addEventListener('load', event => event.target.matches?.('.cover img') && event.target.classList.add('in'), true);
document.addEventListener('error', event => event.target.matches?.('.cover img') && event.target.remove(), true);

const DAY = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
const MOMENT = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
const dated = (format, value) => (value ? format.format(new Date(value)) : '');

const ICON = {
  play: '<path class="solid" d="M8 5v14l11-7z"/>',
  pause: '<path class="solid" d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z"/>',
};

/** Play and pause in one place, so one can turn into the other. */
const playIcon = size => `<span class="swap" aria-hidden="true">${['play', 'pause'].map(name =>
  `<svg class="${name}" viewBox="0 0 24 24" width="${size}" height="${size}">${ICON[name]}</svg>`).join('')}</span>`;

/** The cover at the start of a row, which is also its play button. */
const playCover = track =>
  `<button type="button" class="play" data-play="${track.id}" aria-label="Play ${esc(track.title)}">${coverOf(track)}${playIcon(18)}</button>`;

const trackCell = track => `<td class="track">${playCover(track)}<span class="names"><b>${esc(track.title)}</b>`
  + `<span class="by">${esc((track.artists || [track.artist]).join(', '))}</span></span></td>`;

/* ---------- 2. Toast ---------- */

let toastTimer;

/** Say something at the foot of the page. `action` is { label, run }. */
function toast(text, action) {
  const box = $('#toast');
  const button = box.querySelector('button');
  clearTimeout(toastTimer);
  box.querySelector('span').textContent = text;
  button.hidden = !action;
  button.textContent = action?.label || '';
  button.onclick = () => { untoast(); action?.run(); };
  box.inert = false;
  box.dataset.open = 'true';
  toastTimer = setTimeout(untoast, action ? 8000 : 4000);
}

function untoast() {
  clearTimeout(toastTimer);
  $('#toast').dataset.open = 'false';
  $('#toast').inert = true;
}
/* It waits while it is being read or reached for. */
$('#toast').addEventListener('pointerenter', () => clearTimeout(toastTimer));
$('#toast').addEventListener('pointerleave', () => { toastTimer = setTimeout(untoast, 3000); });
$('#toast').addEventListener('focusin', () => clearTimeout(toastTimer));

/* ---------- 3. Player ---------- */

const player = {
  audio: new Audio(),
  queue: [],   // the tracks it plays through, in order
  track: null,
  seeking: false,

  /** Play a track, and the rest of the list it was picked from after it. Picking the one that is on pauses it. */
  pick(track, list) {
    if (list) this.queue = list;
    if (this.track?.id === track.id) return this.toggle();
    this.track = track;
    this.audio.src = `/api/tracks/${track.id}/audio`;
    this.start();
    this.draw();
  },

  start() {
    // Chosen again before it could start: not a problem. A file that will not play is told by the error event.
    this.audio.play().catch(() => {});
  },

  toggle() {
    if (!this.track) return;
    if (this.audio.paused) this.start(); else this.audio.pause();
  },

  /** The track `by` places on in the list, or undefined at either end. */
  beside(by) {
    const at = this.queue.findIndex(track => track.id === this.track?.id);
    return at < 0 ? undefined : this.queue[at + by];
  },

  step(by) {
    if (by < 0 && (this.audio.currentTime > 3 || !this.beside(-1))) {
      this.audio.currentTime = 0;
      return;
    }
    const track = this.beside(by);
    if (track) this.pick(track);
  },

  close() {
    this.audio.pause();
    this.audio.removeAttribute('src');
    this.audio.load();
    this.track = null;
    this.draw();
  },

  /** How long the track runs. The file knows best, once it has been read. */
  get length() {
    return Number.isFinite(this.audio.duration) ? this.audio.duration : this.track?.duration || 0;
  },

  draw() {
    const { track } = this;
    $('#player').hidden = !track;
    if (track) {
      $('#nowcover').outerHTML = coverOf(track).replace('class="cover"', 'class="cover" id="nowcover"');
      $('#nowtitle').textContent = $('#nowtitle').title = track.title;
      $('#nowartist').textContent = (track.artists || [track.artist]).join(', ');
      $('#nowbpm').textContent = track.bpm == null ? '' : `${fixed(track.bpm, 1)}\u00a0BPM`;
      $('#nowkey').textContent = track.camelot || '';
      if ('mediaSession' in navigator) {
        navigator.mediaSession.metadata = new MediaMetadata({
          title: track.title, artist: track.artist, album: track.album || '',
          artwork: [{ src: `/api/tracks/${track.id}/cover`, sizes: '512x512' }],
        });
      }
    }
    this.reach();
    this.tick();
    this.mark();
  },

  /** Which way there is still to go. The list can change while a track plays. */
  reach() {
    $('#next').setAttribute('aria-disabled', String(!this.beside(1)));
  },

  tick() {
    const { length } = this;
    const now = this.seeking ? $('#seek').value / 1000 * length : this.audio.currentTime || 0;
    if (!this.seeking) $('#seek').value = length ? now / length * 1000 : 0;
    $('#seek').style.setProperty('--at', `${$('#seek').value / 10}%`);
    setText($('#at'), clock(now));
    setText($('#total'), length ? clock(length) : '');
    $('#seek').setAttribute('aria-valuetext', `${clock(now)} of ${clock(length)}`);
  },

  /** Show what is playing wherever the track appears: its row, its cover, its spine. */
  mark() {
    const on = !!this.track && !this.audio.paused;
    $('#player').dataset.playing = String(on);
    $('#toggle').setAttribute('aria-label', on ? 'Pause' : 'Play');
    document.querySelectorAll('[data-track]').forEach(element => {
      const mine = Number(element.dataset.track) === this.track?.id;
      if (mine) element.dataset.now = on ? 'playing' : 'paused';
      else delete element.dataset.now;
      const button = element.querySelector('[data-play]');
      const label = button?.getAttribute('aria-label').replace(/^\w+/, mine && on ? 'Pause' : 'Play');
      if (label && label !== button.getAttribute('aria-label')) button.setAttribute('aria-label', label);
    });
  },
};

/** Seconds as 3:07, or 1:02:07 past the hour. */
function clock(seconds) {
  const s = Math.floor(seconds || 0);
  const tail = `${String(Math.floor(s / 60) % 60).padStart(s >= 3600 ? 2 : 1, '0')}:${String(s % 60).padStart(2, '0')}`;
  return s >= 3600 ? `${Math.floor(s / 3600)}:${tail}` : tail;
}

$('#toggle').innerHTML = playIcon(24);
$('#toggle').onclick = () => player.toggle();
$('#prev').onclick = () => player.step(-1);
$('#next').onclick = () => player.step(1);
$('#closeplayer').onclick = () => {
  const { id } = player.track;
  player.close();
  const from = [...document.querySelectorAll(`[data-play="${id}"]`)].find(button => button.checkVisibility());
  (from || $('#nav [aria-current]')).focus({ preventScroll: true });
};
$('#seek').addEventListener('input', () => { player.seeking = true; player.tick(); });
$('#seek').addEventListener('change', () => {
  player.audio.currentTime = $('#seek').value / 1000 * player.length;
  player.seeking = false;
  player.tick();
});

for (const type of ['play', 'pause']) player.audio.addEventListener(type, () => player.mark());
for (const type of ['timeupdate', 'loadedmetadata', 'seeked']) player.audio.addEventListener(type, () => player.tick());
player.audio.addEventListener('ended', () => player.step(1));
player.audio.addEventListener('error', () => {
  const { track } = player;
  if (!track) return;
  player.mark();
  toast(`This browser cannot play ${track.title}.`, { label: 'Show file', run: () => reveal(track.path) });
});

if ('mediaSession' in navigator) {
  const media = navigator.mediaSession;
  media.setActionHandler('play', () => player.start());
  media.setActionHandler('pause', () => player.audio.pause());
  media.setActionHandler('previoustrack', () => player.step(-1));
  media.setActionHandler('nexttrack', () => player.step(1));
}

/* Space plays and pauses, unless it already means something where the focus is. */
document.addEventListener('keydown', event => {
  if (event.key !== ' ' || event.repeat || event.ctrlKey || event.metaKey || event.altKey || !player.track) return;
  if (event.target.closest('input, textarea, select, button, a, summary, [contenteditable]')) return;
  event.preventDefault();
  player.toggle();
});

/* Everything that sits at the foot of the page leaves room for the player. */
new ResizeObserver(() => document.documentElement.style.setProperty('--player-room',
  $('#player').hidden ? '0px' : `${$('#player').offsetHeight + 8}px`)).observe($('#player'));

/* ---------- 4. Range ---------- */

const BARS = 32;

/**
 * Two handles over a small picture of how the values are spread. Built on two real sliders, so the
 * keyboard, touch and screen readers work the way they do everywhere else.
 * Returns { values(list), get(), clear() }. get() is null while the whole range is taken.
 */
function range(box, { label, step, digits = 0, change }) {
  box.innerHTML = `<p class="range-head"><span>${label}</span><output class="n"></output></p>`
    + `<div class="range-body"><div class="bars" aria-hidden="true">${'<i></i>'.repeat(BARS)}</div>`
    + `<input type="range" aria-label="Lowest ${label}"><input type="range" aria-label="Highest ${label}"></div>`;
  const [low, high] = box.querySelectorAll('input');
  const bars = [...box.querySelectorAll('.bars i')];
  const whole = () => +low.value <= +low.min && +high.value >= +high.max;

  function draw() {
    const [from, to, min, max] = [+low.value, +high.value, +low.min, +low.max];
    const share = value => (max > min ? (value - min) / (max - min) : 0);
    box.style.setProperty('--from', share(from));
    box.style.setProperty('--to', share(to));
    // Pushed to the same end, the handle that can still move goes on top.
    low.style.zIndex = share(from) > 0.5 ? 2 : 1;
    bars.forEach((bar, index) => {
      const middle = (index + 0.5) / BARS;
      bar.classList.toggle('in', middle >= share(from) && middle <= share(to));
    });
    box.querySelector('output').textContent = `${from.toFixed(digits)}–${to.toFixed(digits)}`;
  }

  box.addEventListener('input', event => {
    // The handles stop at each other instead of crossing.
    if (event.target === low && +low.value > +high.value) low.value = high.value;
    if (event.target === high && +high.value < +low.value) high.value = low.value;
    draw();
    change();
  });

  return {
    /** Fit the slider to the values there are. A range that was chosen stays chosen. */
    values(list) {
      const known = list.filter(value => value != null);
      const kept = low.max && !whole() ? [low.value, high.value] : null;
      const min = known.length ? Math.floor(Math.min(...known) / step) * step : 0;
      const max = known.length ? Math.ceil(Math.max(...known) / step) * step : 1;
      for (const input of [low, high]) Object.assign(input, { min: min.toFixed(digits), max: max.toFixed(digits), step });
      [low.value, high.value] = kept || [low.min, high.max];
      box.dataset.off = String(!known.length);
      low.disabled = high.disabled = max <= min || !known.length;
      const totals = Array(BARS).fill(0);
      known.forEach(value => { totals[Math.min(BARS - 1, Math.floor((value - min) / (max - min || 1) * BARS))]++; });
      const top = Math.max(...totals, 1);
      // The square root keeps a lone track visible beside a crowd.
      bars.forEach((bar, index) => bar.style.setProperty('--h', totals[index] ? Math.max(0.12, Math.sqrt(totals[index] / top)) : 0));
      draw();
    },
    get: () => (whole() || low.disabled ? null : [+low.value, +high.value]),
    clear() {
      low.value = low.min;
      high.value = high.max;
      draw();
    },
  };
}

/* ---------- 5. Sortable ---------- */

/** A list in its new order, after one item has moved. */
function moved(list, from, to) {
  const next = [...list];
  next.splice(to, 0, ...next.splice(from, 1));
  return next;
}

/**
 * Let the children of `list()` be dragged into another order. One listener on `root` serves
 * every redraw. Options:
 *   axis    'x' along a strip, 'y' down a table
 *   list    the element whose children move
 *   handle  what a drag starts on
 *   over    called with (from, to) each time the gap moves, before anything is let go
 *   drop    called with (from, to) at the end
 *   cancel  called when a drag ends where it began
 * A press that never travels stays a click. The arrow keys do the same on a focused handle.
 */
function sortable(root, { axis, list, handle, over, drop, cancel }) {
  const along = axis === 'x' ? 'clientX' : 'clientY';
  const shift = by => (axis === 'x' ? `translateX(${by}px)` : `translateY(${by}px)`);
  let drag = null;

  root.addEventListener('pointerdown', event => {
    const grip = event.target.closest(handle);
    if (!grip || drag || event.button || !root.contains(grip)) return;
    const items = [...list().children];
    const from = items.findIndex(item => item.contains(grip));
    if (from < 0 || items.length < 2) return;
    drag = { id: event.pointerId, start: event[along], last: event[along], scroll: scrollY, items, from, to: from, live: false };
  });

  /** The press has travelled: lift the item and learn where the others stand. */
  function lift() {
    const boxes = drag.items.map(item => item.getBoundingClientRect());
    drag.near = boxes.map(box => (axis === 'x' ? box.left : box.top));
    drag.size = boxes.map(box => (axis === 'x' ? box.width : box.height));
    // What the others give way by: this item and the gap beside it.
    const next = drag.from + 1 < boxes.length ? drag.from : drag.from - 1;
    const gap = drag.near[next + 1] - drag.near[next] - drag.size[next];
    drag.room = drag.size[drag.from] + gap;
    drag.live = true;
    root.setPointerCapture(drag.id);
    root.classList.add('sorting');
    drag.items[drag.from].classList.add('held');
    if (axis === 'y') drag.frame = requestAnimationFrame(creep);
  }

  function follow() {
    const { from, items, near, size } = drag;
    const last = items.length - 1;
    const travelled = drag.last - drag.start + (axis === 'y' ? scrollY - drag.scroll : 0);
    // Past either end it follows the hand less and less, instead of stopping dead.
    const least = near[0] - near[from];
    const most = near[last] + size[last] - near[from] - size[from];
    const soft = past => Math.sign(past) * Math.sqrt(Math.abs(past)) * 2;
    const by = travelled < least ? least + soft(travelled - least) : travelled > most ? most + soft(travelled - most) : travelled;
    items[from].style.transform = shift(by);

    const middle = near[from] + size[from] / 2 + by;
    let to = 0;
    for (let n = 0; n <= last; n++) if (n !== from && middle > near[n] + size[n] / 2) to++;
    if (to === drag.to) return;
    drag.to = to;
    items.forEach((item, n) => {
      if (n === from) return;
      const aside = n > from && n <= to ? -drag.room : n < from && n >= to ? drag.room : 0;
      item.style.transform = aside ? shift(aside) : '';
    });
    over(from, to);
  }

  /** Near the top or foot of the window the page scrolls along. */
  function creep() {
    if (!drag?.live) return;
    const foot = innerHeight - $('#player').offsetHeight - 70;
    const heading = drag.last - drag.start;  // only the way the hand is going: a row may be picked up at the edge
    const speed = drag.last < 80 && heading < 0 ? Math.max(-14, (drag.last - 80) / 6)
      : drag.last > foot && heading > 0 ? Math.min(14, (drag.last - foot) / 6) : 0;
    if (speed) {
      scrollBy({ top: speed, behavior: 'instant' });
      follow();
    }
    drag.frame = requestAnimationFrame(creep);
  }

  root.addEventListener('pointermove', event => {
    if (event.pointerId !== drag?.id) return;
    drag.last = event[along];
    if (!drag.live && Math.abs(drag.last - drag.start) < 5) return;
    if (!drag.items[drag.from].isConnected) return end(false);  // redrawn under the hand
    if (!drag.live) lift();
    follow();
  });

  function end(keep) {
    if (!drag) return;
    const { live, items, from, to, id, frame } = drag;
    drag = null;
    if (!live) return;
    cancelAnimationFrame(frame);
    if (root.hasPointerCapture(id)) root.releasePointerCapture(id);
    root.classList.remove('sorting');
    items.forEach(item => { item.style.transform = ''; item.classList.remove('held'); });
    // The click that follows a drag is not a click.
    addEventListener('click', event => { event.stopPropagation(); event.preventDefault(); }, { capture: true, once: true, signal: AbortSignal.timeout(50) });
    if (keep && from !== to) drop(from, to); else cancel?.();
  }
  root.addEventListener('pointerup', event => { if (event.pointerId === drag?.id) end(true); });
  root.addEventListener('pointercancel', event => { if (event.pointerId === drag?.id) end(false); });
  addEventListener('keydown', event => {
    if (event.key === 'Escape' && drag?.live) end(false);
  });

  root.addEventListener('keydown', event => {
    const grip = event.target.closest(handle);
    const by = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
    if (!grip || !by || drag) return;
    const items = [...list().children];
    const from = items.findIndex(item => item.contains(grip));
    const to = from + by;
    event.preventDefault();
    if (from >= 0 && to >= 0 && to < items.length) drop(from, to, true);
  });
}
