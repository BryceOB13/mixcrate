# Working on MixCrate

## Set up

Needs Python 3.11+, ffmpeg and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/BryceOB13/mixcrate.git
cd mixcrate
uv sync
cp examples/config.yaml mixcrate.yaml
```

## Run it

```bash
uv run mixcrate web --open
```

```bash
uv run pytest
```

```bash
uv run ruff check src tests
```

The tests finish in well under a minute. They use mocked HTTP and synthesized audio, so they
run the same with or without a connection.

## Where things live

| Path | What is there |
|---|---|
| `src/mixcrate/providers/` | One module per source: `spotify`, `soundcloud`, `youtube`, `deezer`, `internet_archive`, `direct` (feeds, pages and plain links) |
| `src/mixcrate/providers/registry.py` | Sends a link to the first provider that accepts it |
| `src/mixcrate/pipeline.py` | Decides what happens to each track: skip, match, download or list as missing |
| `src/mixcrate/organizer.py`, `template.py`, `tagging.py` | Folder layout, file names, tags and cover art |
| `src/mixcrate/analysis/` | BPM, key, loudness, structure and cue points |
| `src/mixcrate/planning.py` | Set ordering and the reason given for each transition |
| `src/mixcrate/web.py` | The local server and its JSON API |
| `src/mixcrate/ui/` | The page: `index.html`, `app.css`, `app.js`, with no build step |
| `src/mixcrate/cli.py` | The `mixcrate` command |
| `tests/` | One file per area; `conftest.py` builds the synthesized tracks and the mocked services |

[docs/architecture.md](docs/architecture.md) has the longer tour.

## Add a source

1. Add a module in `src/mixcrate/providers/` with a class that extends `Extractor` (or `Provider`
   when the source is not link-driven). Give it a `name`, a `_VALID_URL` pattern and a
   `_real_extract` that returns a `Resolved` with one `TrackIntent` per track.
2. If the source offers files, implement `extract_info` so it lists them under `"formats"`. The
   shared code picks the best format and downloads it.
3. Register the provider in `src/mixcrate/app.py`, ahead of `DirectProvider`, which accepts any
   link the others leave.
4. Add tests with mocked responses. `tests/test_public.py` shows the pattern: a list of
   `(url pattern, response)` routes and a call to `resolve`.

## Change the page

Edit the three files in `src/mixcrate/ui/` and reload the browser. `app.css` starts with the
color, type and motion tokens. `app.js` is plain JavaScript in the order the page works: reading
links, drawing crates, the Download bar, then the Library, Plan a set and Artists tabs.
