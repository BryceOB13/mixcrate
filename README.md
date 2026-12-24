# MixCrate

MixCrate gets a DJ from a playlist to a set. Give it a playlist, album, setlist or list of
artists and it builds an organized, tagged library with BPM, key, energy and cue points,
then orders the tracks into a mix and explains every transition.

- **Build** a library from Spotify, SoundCloud, YouTube, Internet Archive, podcast feeds, web pages and setlists
- **Organize** everything into one folder layout with tags, cover art and lyrics
- **Analyze** BPM, beat grid, key, loudness, energy, structure and cue points
- **Plan** sets by tempo, harmony and energy, or follow the shape of a recorded mix
- **Export** to M3U8 or Rekordbox XML

## Install

Needs Python 3.11+ and ffmpeg.

```bash
brew install ffmpeg
```

```bash
pip install ".[web,analysis]"
```

`analysis` adds librosa for beat and key detection; without it MixCrate uses its built-in analyzer.
`web` adds the browser UI.

```bash
cp examples/config.yaml mixcrate.yaml
```

```bash
mixcrate config validate
```

### No API keys needed

Public links work out of the box. MixCrate reads the metadata each service already sends to
logged-out visitors, so registering an app is optional:

- **Spotify:** tracks, albums, playlists and artist pages. Public playlist pages expose up to
  50 tracks and artist pages their top 10; MixCrate warns when a listing is capped rather than
  silently treating it as complete.
- **SoundCloud:** tracks, sets, uploads, likes and reposts, including paginated collections.
- **YouTube:** videos, playlists and channels. A public page may show only the first part of a
  large playlist or channel; MixCrate warns about that too.
- **Search:** free-text search falls back to SoundCloud when Spotify refuses an anonymous query.

Registered apps add complete Spotify and YouTube listings and, for Spotify, search and full track
metadata. Set `MIXCRATE_SPOTIFY_CLIENT_ID` and `MIXCRATE_SPOTIFY_CLIENT_SECRET`,
`MIXCRATE_SOUNDCLOUD_CLIENT_ID` and `MIXCRATE_SOUNDCLOUD_CLIENT_SECRET`, or
`MIXCRATE_YOUTUBE_API_KEY` only when you need those extras. SoundCloud's original uploader file
still requires OAuth; otherwise MixCrate uses its public stream.

For private Spotify playlists, set `MIXCRATE_SPOTIFY_ACCESS_TOKEN` to a user token with `playlist-read-private`.

### Point it at your crates

`crate_folders` lists the places you already keep music: downloads, record pool folders, an old
library. MixCrate matches playlist tracks against them by ISRC, artist, title, album and duration,
and copies the best-quality match into the library. SoundCloud downloads, Internet Archive items and
direct links are fetched for you. Anything still to find is listed as `missing`, with a store link
when there is one.

## Use

```bash
mixcrate artists import examples/profiles.yaml
```

```bash
mixcrate pull playlist "https://open.spotify.com/playlist/<id>" --dry-run
```

```bash
mixcrate pull album "https://archive.org/details/<item>"
```

```bash
mixcrate pull track "artist and title"
```

```bash
mixcrate pull artist "https://soundcloud.com/<user>"
```

```bash
mixcrate download --profile examples/profiles.yaml --playlist examples/setlist.csv
```

```bash
mixcrate analyze ./library
```

```bash
mixcrate library search --bpm-min 120 --bpm-max 128 --key 8A
```

```bash
mixcrate plan --playlist examples/setlist.csv --target-energy rising --export set.m3u8 --export set.xml
```

```bash
mixcrate plan --reference recorded-mix.mp3
```

```bash
mixcrate web
```

`download` with a profile and a playlist pulls the playlist and applies each artist's tags. Add
`--catalog` to pull the artists' catalogs too, or leave out `--playlist` to pull only those.
Every command takes `--json`.

### Keep a playlist in sync

Run the same `pull` again. New tracks are added and existing ones skipped, and tracks no longer in
the playlist are reported. Add `--prune` to delete those from the library.

### Crawl a site

Point MixCrate at any page and it follows the links, collecting every audio file it finds.

```bash
mixcrate crawl "https://example.com/music" --depth 3 --max-pages 500 \
  --include "\.mp3$|\.flac$" --dry-run
```

`pull playlist <page-url>` crawls the same way, using the `crawl` config defaults. Pages are
followed breadth-first, same host only unless you pass `--any-host`, and feeds found along the
way contribute their enclosures. Hosts handled by their own providers, such as YouTube and
Spotify, are skipped. Every setting can live in the config file:

```yaml
crawl:
  depth: 2         # link hops to follow from the page you pass
  max_pages: 200   # pages to fetch at most
  same_host: true  # stay on the seed host and its subdomains
  include: []      # regexes a link must match, e.g. ['\.mp3$']
  exclude: []      # regexes that skip a link
```

### Download the audio

Spotify and YouTube host no files, so by default MixCrate only matches them against your crate
folders. Install the download extra and it fetches the audio too, through yt-dlp:

```bash
pip install "mixcrate[download]"
mixcrate pull track "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT" --download
```

Spotify metadata is matched against YouTube and SoundCloud search results, and only a candidate
that clears `match_threshold` is downloaded, so a weak match fails loudly instead of saving the
wrong song. `download.sources` controls which catalogues are searched and their order. Searching
never opens the videos it lists. When one catalogue is unavailable, the other still answers; when
the best match is blocked or taken down, the next candidate gets a turn before the track is
reported missing. SoundCloud uses the uploader's own file when there is one and streams the track
otherwise.
Everything comes out as MP3 at `mp3_bitrate`, then goes through the normal tagging and analysis.

```yaml
download:
  enabled: true      # or pass --download per command
  cookies_from_browser: chrome  # only needed when a site asks you to sign in
  cookies_file: ./cookies.txt   # Netscape format, an alternative to the line above
  proxy: null
  mp3_bitrate: 320
  search_results: 5
  sources: [youtube, soundcloud]  # tried in this order
```

YouTube throttles anonymous requests from servers and asks for a sign-in. Point
`cookies_from_browser` at the browser you are logged into YouTube with, or export a Netscape
`cookies.txt` and set `cookies_file`; the same file is reused for ordinary HTTP fetches. When the
block follows the server's address rather than the track, `proxy` is the way around it: send yt-dlp
through an HTTP proxy and the same download goes through.

### Track statuses

| Status | Meaning |
|---|---|
| `imported` | Copied from a crate folder |
| `downloaded` | Fetched from the source |
| `skipped` | Already added from this source |
| `duplicate` | Same recording is already in the library |
| `missing` | No audio found yet |
| `failed` | Something went wrong; the reason is shown |

## What you get

    library/
      playlists/Friday Warmup.m3u8
      Example Artist/album/2024 - Example Album/
        01-01 - Example Artist - Example Title [FLAC].flac
        cover.jpg  metadata.json  analysis.json  playlist.m3u8

Naming is configurable; see [architecture.md](architecture.md#folder-layout-and-naming).

Energy, danceability, valence and vocal presence are estimates, best used to compare tracks with each
other. Set `quality: mp3-320` to convert lossless files to MP3, or `lossless` to use only lossless ones.

## Docker

```bash
docker build -t mixcrate .
```

```bash
docker run --rm -p 127.0.0.1:8765:8765 --env-file .env -v "$PWD/library:/data/library" -v "$PWD/crates:/data/crates:ro" mixcrate
```

## Develop

```bash
uv sync
```

```bash
uv run pytest
```

Tests use mocked HTTP and synthesized audio. Design notes are in [architecture.md](architecture.md).
