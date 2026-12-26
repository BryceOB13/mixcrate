# MixCrate

**Paste links. Get an organized music library on your computer.**

MixCrate is a free, open source music library manager and DJ set planner that runs on your own
computer. Paste playlist, album, artist, podcast or web page links into a local page. MixCrate reads
every track, saves the audio into tagged artist and album folders, and leaves out the songs already
on your computer. Then it finds each track's BPM, key and energy, and orders a playlist into a set
with a reason for every transition.

![Pasting an album link into MixCrate, downloading its tracks into tagged folders, then ordering them into a DJ set](docs/images/demo.gif)

- **Paste anything.** Playlists, albums and artist pages from Spotify, SoundCloud, YouTube and
  Deezer, Internet Archive items and collections, podcast feeds, any web page with audio files, a
  CSV, M3U, PLS or text setlist, or just a song name.
- **Download into folders.** Audio from YouTube, SoundCloud, Internet Archive, podcast feeds, web
  pages and direct links goes straight into your library. Spotify and Deezer track lists are matched
  to downloadable recordings, with weak matches rejected instead of saved as the wrong song.
- **No duplicates.** MixCrate checks the folders you pick and skips songs you already have.
- **Organized and tagged.** One folder layout by artist and album, with tags, cover art and
  playlist files.
- **Analyzed.** BPM, beat grid, key in musical, Camelot and Open Key notation, loudness, energy,
  structure and cue points.
- **Set planning.** Orders tracks by tempo, harmonic mixing and an energy curve, explains each
  transition, and exports M3U8 or Rekordbox XML.

## Quick start

Needs Python 3.11+ and ffmpeg (`brew install ffmpeg` on a Mac, `sudo apt install ffmpeg` on Linux).

```bash
git clone https://github.com/BryceOB13/mixcrate.git
cd mixcrate
python3 -m venv .venv && source .venv/bin/activate
pip install ".[web,analysis]"
cp examples/config.yaml mixcrate.yaml
mixcrate web --open
```

The page opens in your browser. Paste a link, press **Look up**, then **Download**. On a Mac you
can start it the next time by double-clicking `MixCrate.command`.

`web` adds the browser page. SoundCloud and directly exposed YouTube streams download natively;
yt-dlp is included in every installation as a fallback for stream forms the native reader cannot
handle. `analysis` adds librosa for beat and key detection; without it MixCrate uses its built-in analyzer.

Music is saved to `~/Downloads/MixCrate`, and `~/Downloads` and `~/Desktop` are checked for songs
you already have. Both are yours to change, in the page or in `mixcrate.yaml`.

## Use it in the browser

`mixcrate web --open` starts a page on your computer with four tabs.

![The Add music page: pasted links shown as crates of tracks, with one Download button](docs/images/add-music.png)

**Add music.** Paste or drop any number of links, or type a song name. Each link becomes a crate
with one spine per track, taller for longer tracks, and a count of what is ready. Every track is
**Ready**, **Already have**, **Not found** or **Failed**, with the acquisition reason shown when
something cannot be fetched. **Download** saves the ready tracks into the folder shown at the bottom
of the page, tagged and analyzed.

- **Folders to check** picks where MixCrate looks for songs you already have. They are marked **On
  your device** and not downloaded again. Files kept only in iCloud are matched by name.
- **Change folder** picks where music is saved, and remembers it in your config.
- **Folders** picks how it is split up: by playlist, artist, genre, tempo, key or month, in one
  folder, or in a structure you put together yourself. Saved tracks can move into a new structure
  at any time. See [Folder structures](#folder-structures).

**Library.** Everything you have, as a list or as covers. Drag the BPM and energy sliders, pick keys,
or filter by artist, playlist or tag. Click a track to play it; the player stays while you change
tabs. Open a track's details to see when it was added, where it came from and which playlists it is in.
Songs from your playlists that are not here yet are listed at the top, each with the reason.

**Plan a set.** Orders a playlist, your filtered tracks or the whole library along an energy curve
and says why each track follows the one before it. Drag a spine or a row to change the order. Key
clashes and tempo jumps are marked while you drag. Save the result as a playlist.

![The Plan a set page: an energy strip above a table of tracks with BPM, key and a reason for each step](docs/images/plan-a-set.png)

**Artist tags**, at the foot of the Library, imports artist profiles. Their tags are applied to those
artists' tracks.

## What each link gives you

| You paste | MixCrate reads | Audio |
|---|---|---|
| Internet Archive item, collection or search | Every track of each item, in the best format it offers | Downloaded |
| Podcast, RSS or Atom feed | Every episode, with its show, season, number, date and artwork | Downloaded |
| Web page or directory listing | Audio files linked from the page and from the pages it links to | Downloaded |
| `.m3u`, `.m3u8` or `.pls` playlist on the web | Every audio link in it | Downloaded |
| Direct link to an audio file | The file | Downloaded |
| Spotify link | Tracks, albums, playlists and artist pages | Closest suitable YouTube or SoundCloud recording, or a folder match |
| SoundCloud link | Tracks, sets and profiles | Uploader's file or native public stream, with cross-source fallback |
| YouTube link | Videos, playlists and channels | Native direct stream, bundled yt-dlp fallback, or a folder match |
| Deezer link | Tracks, albums, playlists and artist pages | Closest suitable YouTube or SoundCloud recording, or a folder match |
| CSV, M3U, PLS or text setlist | Every row. Rows that are links are read like pasted ones | Downloaded or matched the same way |
| A song name | The best search result | Downloaded or matched the same way |

Links work with or without `https://`, and so do the short links from each service's Share button.
Names, numbers and covers come from the page or feed first, and the file's own tags fill in the rest.

### No API keys needed

Public links work out of the box. MixCrate reads the metadata each service already sends to
logged-out visitors, so registering an app is optional:

- **Spotify:** tracks, albums, the first 100 tracks of a playlist, and the releases shown on an
  artist page.
- **SoundCloud:** tracks, sets and profiles, with the profile's tracks, albums, sets, popular tracks,
  likes and reposts, read to the end.
- **YouTube:** videos, whole playlists, and a channel's videos, live and releases tabs, up to 5,000
  videos.
- **Deezer:** tracks, albums, playlists, and artist pages with every release.
- **Search:** free-text search falls back to SoundCloud when Spotify refuses an anonymous query.

Registered apps add complete Spotify listings, Spotify search and full track metadata. Set
`MIXCRATE_SPOTIFY_CLIENT_ID` and `MIXCRATE_SPOTIFY_CLIENT_SECRET`, `MIXCRATE_SOUNDCLOUD_CLIENT_ID`
and `MIXCRATE_SOUNDCLOUD_CLIENT_SECRET`, or `MIXCRATE_YOUTUBE_API_KEY` only when you need those
extras. A registered SoundCloud app also brings in the file an uploader offers with a track.

For private Spotify playlists, set `MIXCRATE_SPOTIFY_ACCESS_TOKEN` to a user token with `playlist-read-private`.

When a list can only be read in part, MixCrate says how much it read, and a later sync keeps the
tracks it could not see.

### Setlist files

A CSV needs `artist` and `title` columns, or a `url` column. `album`, `isrc` and `duration` are used
when they are there, and the column names that playlist exporters write are understood too. A text
file takes one `Artist - Title` per line, with or without numbers and times.

```csv
artist,title,url
Example Artist,Example Title,
,,https://archive.org/details/<item>
```

### Folders to check

`crate_folders` lists the places you already keep music: downloads, record pool folders, an old
library. MixCrate matches playlist tracks against them by ISRC, artist, title, album and duration.
In the browser a match is marked **On your device** and stays where it is. From the terminal the
best-quality match is copied into the library. Internet Archive items, feed episodes and direct
links are fetched for you, and anything still to find is listed as `missing`.

## Analyze BPM, key and energy

```bash
mixcrate analyze ~/Downloads/MixCrate
```

```bash
mixcrate library search --bpm-min 120 --bpm-max 128 --key 8A
```

Every track gets BPM and a beat grid, key in musical, Camelot and Open Key notation, loudness in
LUFS, energy, structure and cue points. BPM and Camelot key are also written into the file's tags,
so they show up in other music apps. Energy, danceability, valence and vocal presence are relative
scores for comparing tracks with each other.

## Plan a DJ set with harmonic mixing

```bash
mixcrate plan --target-energy rising --export set.m3u8
```

```text
 7. Dex Ferro - Neon Laundromat
    122.0 -> 124.0 BPM (1.6% pitch), 8A -> 10B (key jump of 3), energy 0.27 -> 0.29
 8. Nadia Quill - Tidewater
    124.0 -> 125.0 BPM (0.8% pitch), 10B -> 10B (same key), energy 0.29 -> 0.30
 9. Low Tide Radio - Soft Machines
    125.0 -> 126.0 BPM (0.8% pitch), 10B -> 11A (key jump of 2), energy 0.30 -> 0.31
10. Ines Vandal - Halfway House Party
    126.0 -> 128.0 BPM (1.5% pitch), 11A -> 11B (compatible key), energy 0.31 -> 0.33
```

`--target-energy` takes `rising`, `falling`, `flat`, `peak` or `wave`. `--playlist` plans one
playlist or setlist instead of the whole library, `--reference recorded-mix.mp3` follows the shape
of a recorded mix, and `--export` writes M3U8 or Rekordbox XML.

### Plan with a model

MixCrate's own planner runs anywhere and needs nothing installed. A language model can plan instead,
from track names, tags, BPM, key and energy, and from a line about what the set is for. Every model
that is available shows up under **Planned by** in the page and in `mixcrate planners`.

- **On your computer:** start [Ollama](https://ollama.com), LM Studio or a llama.cpp server. Its
  models are found by themselves.
- **Claude:** `uv sync --extra web --extra ai`, then sign in:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

- **Any other server with an OpenAI-style API:** set `planner.base_url` and `planner.model`.

```bash
mixcrate plan --planner claude --brief "Sunset rooftop, start warm, peak around track 10"
```

If a model cannot be reached or returns something unusable, MixCrate's own planner makes the set and
says so.

## Use it from the terminal

| Command | What it does |
|---|---|
| `mixcrate pull playlist <link>` | Add a playlist, page, feed or setlist file. Also `pull album`, `pull track` and `pull artist` |
| `mixcrate crawl <page>` | Follow a page's links and collect every audio file |
| `mixcrate search "<artist and title>"` | Search for tracks |
| `mixcrate analyze <folder>` | Analyze every audio file in a folder |
| `mixcrate plan` | Order tracks into a set and explain each transition |
| `mixcrate planners` | List what can plan a set on this computer |
| `mixcrate library search` | Filter the library by BPM, key and energy |
| `mixcrate library arrange` | Move saved tracks into the folder structure that is set. `--dry-run` shows the moves first |
| `mixcrate artists import <file>` | Import artist profiles. `artists list` shows them |
| `mixcrate download --profile <file>` | Pull a playlist, or whole catalogs, by artist profile |
| `mixcrate config validate` | Check your settings |
| `mixcrate web` | Start the browser page |

```bash
mixcrate pull album "https://archive.org/details/<item>"
```

```bash
mixcrate pull playlist "https://open.spotify.com/playlist/<id>" --dry-run
```

```bash
mixcrate pull artist "https://soundcloud.com/<user>"
```

```bash
mixcrate pull track "artist and title"
```

```bash
mixcrate download --profile examples/profiles.yaml --playlist examples/setlist.csv
```

`--dry-run` shows what a pull would do first. `download` with a profile and a playlist pulls the
playlist and applies each artist's tags. Add `--catalog` to pull the artists' catalogs too, or leave
out `--playlist` to pull only those. Every command except `web` prints JSON with `--json`.

### Keep a playlist in sync

Run the same `pull` again. New tracks are added and existing ones skipped, and tracks no longer in
the playlist are reported. Add `--prune` to delete those from the library.

### Crawl a web page or podcast feed for audio files

Point MixCrate at any page and it follows the links, collecting every audio file it finds.

```bash
mixcrate crawl "https://example.com/music" --depth 3 --max-pages 500 \
  --include "\.mp3$|\.flac$" --dry-run
```

`pull playlist <page-url>` crawls the same way, using the `crawl` config defaults. Pages are
followed breadth-first, on the same host unless you pass `--any-host`, and audio they link to counts
wherever it is hosted. Feeds and playlist files found along the way add their tracks. From a
directory listing only the folders inside it are followed. When all the files come from one page,
they are filed as an album under the page's title, numbered, with the page's cover, and the same
track in several formats is saved once, in the best one. Every setting can live in the config file:

```yaml
crawl:
  depth: 2         # link hops to follow from the page you pass
  max_pages: 200   # pages to fetch at most
  same_host: true  # stay on the seed host and its subdomains
  include: []      # regexes a link must match, e.g. ['\.mp3$']
  exclude: []      # regexes that skip a link
```

### Download the audio

The browser enables native acquisition at startup, so the quick-start installation is enough for
**Look up** and **Download**. Terminal pulls keep downloading opt-in:

```bash
mixcrate pull track "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT" --download
```

For YouTube responses that expose no direct audio URL, and other stream forms the native reader
does not support, the included yt-dlp fallback takes over. Its command is available in the same
virtual environment: run `source .venv/bin/activate`, then `yt-dlp --version`. For a system-wide
macOS command independent of MixCrate, run `brew install yt-dlp ffmpeg`.

Spotify and Deezer provide track metadata rather than full-length audio files. Their tracks and
metadata-only setlist rows are matched against YouTube and SoundCloud search results, and only a
candidate that clears `match_threshold` is downloaded, so a weak match fails loudly instead of saving
the wrong song. Unrequested clean, remix, live, sped-up and other version labels are rejected, and the
recording's duration must be within five seconds both in search metadata and in the actual downloaded
audio. A failed post-download check deletes the file instead of filing it. `download.sources` controls
which catalogues are searched and their order. Searching never opens the videos it lists. When one
catalogue is unavailable, the other still answers; when the best match is blocked, taken down or fails
verification, the next candidate gets a turn before the track is reported missing. SoundCloud uses the uploader's own file when there is one; otherwise its public
progressive and HLS streams are fetched natively. YouTube downloads native audio URLs when the
public player supplies them, without deciphering protected signatures. Native and yt-dlp streams
come out as MP3 at `mp3_bitrate`, then go through the normal tagging and analysis.

Four tracks download concurrently within a link—the recommended balance of speed and rate-limit
safety. Separate links queue one at a time. Longer tracks take longer to fetch, convert and analyze,
so a large playlist is best left running rather than judged by a fixed per-song estimate.

```yaml
download:
  enabled: true      # or pass --download per command
  cookies_from_browser: chrome  # only needed when a site asks you to sign in
  cookies_file: ./cookies.txt   # Netscape format, an alternative to the line above
  proxy: null
  mp3_bitrate: 320
  search_results: 10
  sources: [youtube, soundcloud]  # tried in this order
```

YouTube throttles anonymous requests from servers and asks for a sign-in. Point
`cookies_from_browser` at the browser you are logged into YouTube with, or export a Netscape
`cookies.txt` and set `cookies_file`; the same file is reused for ordinary HTTP fetches. When the
block follows the server's address rather than the track, `proxy` is the way around it: native
requests and yt-dlp both use the configured HTTP proxy. `cookies_from_browser` applies to yt-dlp;
`cookies_file` is shared by native requests and the fallback.

### Track statuses

| Status | Meaning |
|---|---|
| `imported` | Added from a crate folder or a local file |
| `downloaded` | Fetched from the source |
| `skipped` | Already added from this source |
| `owned` | Already in one of your crate folders, so the web page skips it |
| `duplicate` | Same recording is already in the library |
| `missing` | No audio found yet |
| `failed` | Something went wrong; the reason is shown |

## Folder structures

    MixCrate/
      MixCrate library.csv
      Friday Warmup/
        Example Artist - Example Title.flac
        Another Artist - Another Title.mp3
      playlists/Friday Warmup.m3u8

| `layout` | What you get |
|---|---|
| `playlist` | A folder for each playlist or album, with every track in it and nothing else. The default |
| `artist` | Artist, then release, with covers, lyrics, track numbers and details beside the music |
| `genre` | A folder for each genre |
| `tempo` | Folders ten BPM wide. Names start with the BPM and key |
| `key` | A folder for each Camelot key. Names start with the BPM |
| `month` | A new folder every month |
| `flat` | One folder |
| `custom` | Your own templates, from `naming` |

A track in two playlists is in both folders and takes up its space once. A folder can be dragged
into a sampler, a drum rack or a USB stick as it is.

A structure of your own is written with fields such as `{playlist}/{camelot}` and
`{bpm:03d} {artist} - {title}`. The page shows what it makes while you type. All fields are in
[docs/architecture.md](docs/architecture.md#folder-layout-and-naming).

**Where each track came from.** Whatever the structure, `MixCrate library.csv` lists every track with
its BPM, key, energy, length, quality, the date it was added, how it arrived, its link, the playlist it
came with, every playlist it is in and where its file is. The date, link and playlist are also written
into each file's tags. Lyrics found in a file's tags, or beside it as `.lrc`, are carried over.

## Settings

Everything lives in `mixcrate.yaml`; `examples/config.yaml` is a starting point with every option.

| Setting | What it changes |
|---|---|
| `library_path` | Where music is saved. **Change folder** in the page sets it for you |
| `crate_folders` | The folders checked for songs you already have. **Folders to check** in the page sets them |
| `quality` | `best`, `mp3-320` to convert lossless files to MP3, or `lossless` to use only lossless ones |
| `match_threshold` | How close a file has to be to count as the same song, from 50 to 100 |
| `layout` | The [folder structure](#folder-structures). **Folders** in the page sets it |
| `naming` | The folder and file name templates of a structure of your own |
| `planner` | The Claude model, or the server and model, that can plan sets |
| `analysis` | The analyzer to use and the BPM range to look in |
| `crawl` | How far a page crawl goes |
| `network` | Parallel downloads, request rate, retries and proxy |

## Run it with Docker

```bash
docker build -t mixcrate .
```

```bash
docker run --rm -p 127.0.0.1:8765:8765 -v "$PWD/library:/data/library" -v "$PWD/crates:/data/crates:ro" mixcrate
```

Then open <http://127.0.0.1:8765>. To pass the optional `MIXCRATE_*` keys, copy `.env.example` to
`.env`, fill in the ones you have, and add `--env-file .env`.

## Development

```bash
uv sync
```

```bash
uv run pytest
```

```bash
uv run ruff check src tests
```

Tests use mocked HTTP and synthesized audio. How the pieces fit together is in
[docs/architecture.md](docs/architecture.md), and [CONTRIBUTING.md](CONTRIBUTING.md) walks through
adding a new source.
