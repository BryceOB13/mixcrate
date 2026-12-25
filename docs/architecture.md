# MixCrate architecture

MixCrate turns links and setlists into an organized, tagged, analyzed music library on your
computer, then plans sets from it.

## Sources

| Source | Metadata | Audio |
|---|---|---|
| Spotify | Public embed pages, or Web API: track, album, playlist, artist | Crate match, or a native YouTube/SoundCloud match with bundled yt-dlp fallback |
| YouTube | Public pages, or Data API v3: video, playlist, channel | Crate match, direct native audio URL, or bundled yt-dlp fallback |
| SoundCloud | Public web API, or OAuth API: track, playlist, user, likes, reposts | Uploader's file, native progressive/HLS stream, crate match, or bundled yt-dlp fallback |
| Deezer | Public API: track, album, playlist, artist | Crate match, or a native YouTube/SoundCloud match with bundled yt-dlp fallback |
| Internet Archive | Metadata API for items, collections and searches | File download |
| Direct links, RSS and Atom feeds, web M3U and PLS files, pages | HTTP, crawled pages | File download |
| Setlist (CSV, M3U, PLS, text) | File | Linked/local files, crate matches, or native/fallback search for metadata-only rows |

`providers/public.py` reads the JSON already present in public pages: Spotify's `__NEXT_DATA__`,
SoundCloud's `__sc_hydration`, and YouTube's `ytInitialPlayerResponse` / `ytInitialData`.
SoundCloud's public pages also publish the client id its web API expects. No registered app is
needed for these paths. Spotify's public playlist page lists 100 tracks and its artist page the
first releases of each kind. YouTube lists are followed page by page, up to 5,000 videos or 100
releases. SoundCloud completes id-only set entries and follows collection pagination without
dropping the query parameters in each page link. `Resolved.warnings` says what was left unread, and
`Resolved.partial` marks the listing, so a sync adds the tracks it sees and removes none.

A page URL is crawled breadth-first, from the seed out to `crawl.depth` link hops
and at most `crawl.max_pages` fetched pages, links under the seed's own folder first.
It stays on the seed host and its subdomains unless `crawl.same_host` is false, while an
audio file a page links to counts on any host. Links are filtered by the optional
`crawl.include` / `crawl.exclude` regexes, feeds and playlist files found along the way
add their entries, and only audio links become `TrackIntent`s. What a link is comes from
its declared type first and its first bytes second, so a large file is never read to find
out it is not a page. The crawl reads pages; the pipeline fetches the files afterwards.
Cycles are cut by a seen set.

A field that was read from a file name or a page rather than stated by the source is listed
in `TrackIntent.guessed`, and the downloaded file's own tags replace it before it is filed.

When `download.enabled` is set (always the case for `mixcrate web`), native provider acquisition
fills in the audio those sources cannot serve themselves, with bundled yt-dlp as a fallback.
Spotify and Deezer have no full-length file in these
metadata paths, and a metadata-only setlist row has no source URL, so their metadata is used as a
query against the sources in `download.sources` (YouTube and SoundCloud by default) and a
candidate is accepted only if it
clears `match_threshold`; the same scorer that matches crate files decides, so search hits are
split into artist and title the same way every other source is. Search runs flat, without opening
the videos it lists: resolving every hit costs one player request per result, which is both slower
and the first thing YouTube's bot check refuses. One unavailable catalogue does not hide the other's
hits. The combined ranking is then walked in order, so a blocked or deleted upload hands over to
the next candidate instead of losing the track.
SoundCloud prefers the uploader's own download, then reads the public progressive or HLS stream,
assembling fragmented-MP4 init and media segments locally. YouTube uses only directly supplied
audio URLs; signature-protected responses are left to the optional fallback and are never
deciphered. One `Downloader` is shared by Spotify, SoundCloud, Deezer, YouTube and the
metadata-only setlist fallback. It delegates first to providers attached to the same paced,
retrying `Http` transport, then to yt-dlp if installed, so cookies, proxy and bitrate are
configured once. Every provider answers `can_download` before a pull; individual recordings can
still fail when private, removed, region-locked, rate-limited or unsupported.

Crate folders are the places you already keep music, such as a downloads or record
pool folder. Tracks with no audio yet are listed as `missing`.

## Flow

    input -> Registry.resolve -> [TrackIntent] -> Pipeline
                                                   |- already added from this source? -> skipped
                                                   |- same recording in the library?  -> duplicate
                                                   |- in a crate folder?              -> owned (browser) or import copy (terminal)
                                                   |- source has a file?              -> download
                                                   '- otherwise                       -> missing
                      acquired file -> hash -> quality -> organize -> tag -> analyze -> index

Each track is fetched through a single source. A recording counts as the same when its ISRC
matches, or when artist, title, album and duration score above `match_threshold`.

## Contracts

```python
class Provider(ABC):
    def can_handle(self, url: str) -> bool
    def resolve(self, url: str) -> Resolved            # .intents: list[TrackIntent] + collection identity
    def extract_info(self, intent: TrackIntent) -> dict # includes "formats"
    def can_download(self, intent: TrackIntent) -> bool # a file can be produced right now
    def no_audio(self, intent: TrackIntent) -> str      # what to say when it cannot
    def download(self, intent, dest: Path, quality="best", progress=None) -> Path
    def search(self, query: str, limit: int = 10) -> list[TrackIntent]

class Organizer(ABC):
    def path_for(self, intent, ext, quality="", analysis=None, playlist="", origin=None) -> Path
    def write_metadata(self, path, intent, analysis) -> None
    def write_playlist(self, path, entries) -> None
```

`resolve` returns `Resolved` rather than a bare list because sync needs a stable
collection key and title. `Provider.download` raises `AcquisitionUnavailable`
when a source has no file for a track.

`Extractor` (in `providers/base.py`) is the shared base for URL-driven providers:
`_VALID_URL`, `suitable()`, `_match_id()`, `_real_extract()`, `_download_json()`,
`_download_webpage()`, plus format sorting and selection.

`app.py` wires everything. Tests inject an `httpx.MockTransport`.

## Modules

| Module | Responsibility |
|---|---|
| `app` | Builds the store, providers, pipeline and analyzer from one config |
| `config`, `errors` | Settings from `mixcrate.yaml` and the environment; errors that carry a hint |
| `models` | `TrackIntent`, `Resolved`, `Analysis`, `Format` |
| `providers` | One module per source, plus `registry` (routing) and `public` (data read from public pages) |
| `setlists` | CSV, M3U, PLS and text track lists |
| `http` | Retries, `Retry-After`, per-host rate limit, resumable downloads, cookies, proxy |
| `matching`, `crate` | Scoring, and the index of your crate folders |
| `pipeline` | Routing, dedup, concurrency, sync/prune, dry run, events |
| `organizer`, `template`, `tagging`, `audio` | Paths, sidecars, tags, art, lyrics, format and quality of a file |
| `store` | SQLite: tracks, archive, collections, artists, analysis cache |
| `analysis` | Decode, loudness, beats, key, structure, cues |
| `planning`, `exports` | Set ordering, reference-mix emulation, M3U8 / Rekordbox XML |
| `cli`, `web` | Interfaces |
| `desktop` | Folder dialog, file manager and browser, for the web UI |
| `ui/` | The page itself: `index.html`, `app.css`, `app.js` |

## Matching

Score 0-100 from artist, title, album and duration. An exact ISRC match scores 100.
Version words (remix, clean, live, acoustic, instrumental, sped-up...) present on one side only
cost 25 points, and a duration gap over 5 s caps the score at 60. After a candidate downloads, its
actual audio duration is checked against the request again; a mismatch is deleted and the next
candidate gets a turn. Between candidates within 3 points, the higher-quality file wins.

## Sync

Each playlist/album is a collection of `(platform, platform_id)`. A rerun adds new
tracks and reports ones no longer upstream. `--prune` deletes a removed track only if
its file is inside the library and no other collection uses it. Prune is
refused if the source resolves to nothing or was read only in part. Files in crate folders are only read: the
terminal copies a match into the library, and the browser marks it On your device.

## Analysis

| Field | Method |
|---|---|
| BPM, beat grid | Spectral flux, autocorrelation, dynamic-programming beat tracking, linear grid fit. librosa is used when installed |
| Key | Chroma correlated with Krumhansl-Kessler profiles, as musical, Camelot and Open Key |
| LUFS, loudness range, true peak | ffmpeg `ebur128` |
| Segments, drops, cues | Level change between neighbouring 4-bar spans, placed on downbeats |
| Energy, danceability, valence, vocal presence | **Heuristics**, listed in `analysis.heuristic_fields`, used for relative ordering |
| Genre / instrumentation | Empty unless a `TagModel` is injected into `Analyzer` |

Results are cached by a hash of the encoded audio packets, so retagging keeps them.

## Folder layout and naming

`layouts.py` holds the ready-made structures: a folder template, a file template, and whether covers,
lyrics, playlists and JSON files go beside the music. `layout: custom` uses the templates under
`naming`. With no `layout` set, templates you have changed are used, and otherwise `playlist`.

- A playlist's folder is claimed once and kept, even when the playlist is renamed at its source. Two
  playlists with one title get two folders. Loose tracks go in `Singles`.
- Each track has one home file. In structures with `{playlist}`, the other playlists it is in get a
  hard link to it, or a copy on disks without links. The `also` table lists them.
- `Pipeline.arrange` moves a library into the structure in use. It never writes over a file, and
  playlists and saved sets are pointed at the new places.
- `origins.py` keeps how, when and where each track arrived, and writes `MixCrate library.csv`.

The `artist` structure:

    MixCrate/{primary_artist}/{release_type}/{year} - {album}/
      {disc:02d}-{track:02d} - {artist} - {title} [{quality}].{ext}
      cover.jpg  metadata.json  analysis.json  playlist.m3u8  <track>.lrc

- `<...>` marks an optional section, dropped when any field in it is empty. The
  default is `<{disc:02d}-{track:02d} - >{artist} - {title}< [{quality}]>.{ext}`.
  yt-dlp-style `%(title)s` fields also work.
- Fields: `playlist`, `primary_artist`, `album_artist`, `artist`, `title`, `album`, `release_type`,
  `year`, `release_date`, `track`, `disc`, `genre`, `isrc`, `source`, `id`, `order`, `quality`, `ext`,
  and from the analysis `bpm`, `tempo` (a range such as `120-129`) and `camelot`. `month` is when the
  track was added.
- `metadata.json` and `analysis.json` hold every track in the folder, keyed by filename.
- Lyrics are `<track>.lrc` in shared folders because players look for that name, and
  `lyrics.lrc` in the per-track layout.
- Compilations go under `Various Artists`. Collaborations are filed under the first artist.
- Deluxe editions keep their album name, so they get their own folder.
- A track with no album becomes a single named after itself.
- Names are NFC, stripped of `<>:"?*` and control characters, with `/\|` turned into dashes and
  dots and spaces trimmed from both ends. A name that collides with a Windows device name gets a
  leading underscore. Folder names are capped at 120 bytes and file names at 180.
- A different recording at an existing path gets a short content hash appended.

## The web page

`mixcrate web` serves one page from `src/mixcrate/ui/`: `index.html`, `app.css` and four scripts,
with no build step. `app.js` is the Add music tab and the helpers, `parts.js` the player, sliders and
dragging the other tabs share, `library.js` the Library and `set.js` the set editor. The page talks to a small JSON API:

| Route | What it does |
|---|---|
| `POST /api/preview` | Read a link and say what would happen to each track |
| `POST /api/jobs`, `GET /api/jobs/{id}`, `POST /api/jobs/{id}/stop` | Download a link's tracks, follow progress, stop |
| `GET /api/setup`, `POST /api/library-folder`, `POST /api/check-folders` | Where music is saved and which folders are checked |
| `POST /api/layout`, `POST /api/layout/preview`, `POST /api/arrange` | Choose a folder structure, see what a template makes, move saved tracks into it |
| `GET /api/library`, `GET /api/playlists` | Every track, and the playlists they came in |
| `GET /api/tracks/{id}/file`, `/audio`, `/cover` | Fetch a file, play it, show its picture |
| `GET /api/planners`, `POST /api/plan` | What can plan a set, and a planned set with a grade for every pair of tracks |
| `POST /api/plan/check`, `POST /api/plan/save` | Explain a set in a new order, save it as a playlist |
| `GET /api/artists`, `POST /api/profiles` | Artist profiles |

The browser startup path constructs `App` with `download=True`; the quick start and Docker image
include the `download` extra so yt-dlp is present. There is no audio-upload route or control.
Artist-profile import is separate and remains available.

A link's preview and its download share one track order and one set of keys, so the page can
fill a crate in place while a job runs. The page keeps its list of links in the browser's local
storage and picks up running jobs after a reload.

Credentials come from config or the environment. The page is served on 127.0.0.1 by default and
checks `Host` and `Origin` on every request. The Docker image listens on all interfaces inside
the container, and the `-p 127.0.0.1:8765:8765` in the README keeps it on your machine.
