# MixCrate architecture

MixCrate turns playlists, setlists and artist profiles into an organized, tagged,
analyzed DJ library, then plans mixes from it.

## Sources

| Source | Metadata | Audio |
|---|---|---|
| Spotify | Public embed pages, or Web API: track, album, playlist, artist | Matched to your crate folders, or downloaded with yt-dlp |
| YouTube | Public pages, or Data API v3: video, playlist, channel | Matched to your crate folders, or downloaded with yt-dlp |
| SoundCloud | Public web API, or OAuth API: track, playlist, user, likes, reposts | Uploader's file, yt-dlp stream, or matched to your crate folders |
| Internet Archive | Metadata API | File download |
| Direct URL / RSS / page links | HTTP, crawled pages | File download |
| Setlist (CSV, M3U) | File | Matched to your crate folders |

`providers/public.py` reads the JSON already present in public pages: Spotify's `__NEXT_DATA__`,
SoundCloud's `__sc_hydration`, and YouTube's `ytInitialPlayerResponse` / `ytInitialData`.
SoundCloud's public pages also publish the client id its web API expects. No registered app is
needed for these paths. Public Spotify playlists are capped at 50 entries, artist pages at their
top 10, and large YouTube pages can be partial; `Resolved.warnings` carries those limits into the
pull report. SoundCloud completes id-only set entries and follows collection pagination without
dropping the query parameters in each page link.

A page URL is crawled breadth-first, from the seed out to `crawl.depth` link hops
and at most `crawl.max_pages` fetched pages, staying on the seed host and its
subdomains unless `crawl.same_host` is false. Links are filtered by the optional
`crawl.include` / `crawl.exclude` regexes, feeds found along the way are parsed for
enclosures, and only audio links become `TrackIntent`s: nothing is downloaded or
HEADed during the crawl, and cycles are cut by a seen set.

When `download.enabled` is set, yt-dlp fills in the audio those sources cannot serve
themselves. Spotify has no file at all, so its metadata is used as a query against the sources
in `download.sources` (YouTube and SoundCloud by default) and a candidate is accepted only if it
clears `match_threshold`; the same scorer that matches crate files decides, so search hits are
split into artist and title the same way every other source is. Search runs flat, without opening
the videos it lists: resolving every hit costs one player request per result, which is both slower
and the first thing YouTube's bot check refuses. One unavailable catalogue does not hide the other's
hits. The combined ranking is then walked in order, so a blocked or deleted upload hands over to
the next candidate instead of losing the track.
SoundCloud prefers the uploader's own download and falls back to the public stream. One
`Downloader` is shared by all three providers, so cookies, proxy and bitrate are configured
once, and every provider answers `can_download` so a dry run reports `would_download` only
when a file is genuinely reachable.

Crate folders are the places you already keep music, such as a downloads or record
pool folder. Tracks with no audio yet are listed as `missing`, with a store link when
the source provides one.

## Flow

    input -> Registry.resolve -> [TrackIntent] -> Pipeline
                                                   |- already archived / same ISRC?  -> skipped
                                                   |- already in library (fuzzy)?     -> duplicate
                                                   |- in a crate folder?             -> import copy
                                                   |- source has a file?             -> download
                                                   '- otherwise                      -> missing
                      acquired file -> hash -> quality -> organize -> tag -> analyze -> index

Each track is fetched through a single source.

## Contracts

```python
class Provider(ABC):
    def can_handle(self, url: str) -> bool
    def resolve(self, url: str) -> Resolved            # .intents: list[TrackIntent] + collection identity
    def extract_info(self, intent: TrackIntent) -> dict # includes "formats"
    def download(self, intent: TrackIntent, dest: Path) -> Path

class Organizer(ABC):
    def path_for(self, intent, ext, quality) -> Path
    def ensure_release_folder(self, intent) -> Path
    def write_metadata(self, path, intent, analysis) -> None
    def write_playlist(self, path, entries) -> None
```

`resolve` returns `Resolved` rather than a bare list because sync needs a stable
collection key and title. `Provider.download` raises `AcquisitionUnavailable`
when a source has no file for a track.

`Extractor` (in `providers/base.py`) is the shared base for URL-driven providers:
`_VALID_URL`, `suitable()`, `_match_id()`, `_real_extract()`, `_download_json()`,
`_download_webpage()`, plus format sorting and selection.

`container.py` wires everything. Tests inject an `httpx.MockTransport`.

## Modules

| Module | Responsibility |
|---|---|
| `models` | `TrackIntent`, `Resolved`, `Analysis`, `Format` |
| `http` | Retries, `Retry-After`, per-host rate limit, resumable downloads, cookies, proxy |
| `matching`, `crate` | Scoring, and the index of your crate folders |
| `pipeline` | Routing, dedup, concurrency, sync/prune, dry run, events |
| `organizer`, `template`, `tagging` | Paths, sidecars, tags, art, lyrics |
| `store` | SQLite: tracks, archive, collections, artists, analysis cache |
| `analysis` | Decode, loudness, beats, key, structure, cues |
| `planning`, `exports` | Set ordering, reference-mix emulation, M3U8 / Rekordbox XML |
| `cli`, `web` | Interfaces |

## Matching

Score 0-100 from artist, title, album and duration. An exact ISRC match scores 100.
Version words (remix, live, acoustic, instrumental...) present on one side only
cost 25 points, and a duration gap over 20 s caps the score below the threshold.
Between candidates within 3 points, the higher-quality file wins.

## Sync

Each playlist/album is a collection of `(platform, platform_id)`. A rerun adds new
tracks and reports ones no longer upstream. `--prune` deletes a removed track only if
its file is inside the library and no other collection uses it. Prune is
refused if the source resolves to nothing. Files in crate folders are
read and copied, never changed.

## Analysis

| Field | Method |
|---|---|
| BPM, beat grid | Spectral flux, autocorrelation, dynamic-programming beat tracking, linear grid fit. librosa is used when installed |
| Key | Chroma correlated with Krumhansl-Kessler profiles, as musical, Camelot and Open Key |
| LUFS, loudness range, true peak | ffmpeg `ebur128` |
| Segments, drops, cues | Level change between neighbouring 4-bar spans, placed on downbeats |
| Energy, danceability, valence, vocal presence | **Heuristics**, listed in `analysis.heuristic_fields`. Good for relative ordering, not ground truth |
| Genre / instrumentation | Empty unless a `TagModel` is injected into `Analyzer` |

Results are cached by a hash of the encoded audio packets, so retagging does not invalidate them.
madmom is not supported: its last release does not build on Python 3.11+.

## Folder layout and naming

    library/{primary_artist}/{release_type}/{year} - {album}/
      {disc:02d}-{track:02d} - {artist} - {title} [{quality}].{ext}
      cover.jpg  metadata.json  analysis.json  playlist.m3u8  <track>.lrc

- `<...>` marks an optional section, dropped when any field in it is empty. The
  default is `<{disc:02d}-{track:02d} - >{artist} - {title}< [{quality}]>.{ext}`.
  yt-dlp-style `%(title)s` fields also work.
- `metadata.json` and `analysis.json` hold every track in the folder, keyed by filename.
- Lyrics are `<track>.lrc` in shared folders because players look for that name, and
  `lyrics.lrc` in the per-track layout.
- Compilations go under `Various Artists`. Collaborations are filed under the first artist.
- Deluxe editions keep their album name, so they get their own folder.
- A track with no album becomes a single named after itself.
- Names are NFC, stripped of `<>:"/\|?*` and control characters, never end in a dot
  or space, avoid Windows device names, and are capped at 120 bytes per component.
- A different recording at an existing path gets a short content hash appended.

## Security notes

Credentials come from config or environment and are never logged. The web UI binds to
127.0.0.1 and checks `Host` and `Origin`. It is built for use on your own machine.
