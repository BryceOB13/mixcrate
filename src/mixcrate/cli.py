from __future__ import annotations

import json
import sqlite3
import sys
import webbrowser
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import desktop, origins
from .advisor import BUILT_IN
from .app import App
from .config import SEARCH_PATHS, Crawl, find_config, load_config
from .errors import MissingDependency, MixCrateError
from .models import Event, LibraryTrack
from .pipeline import Report
from .providers import DirectProvider
from .setlists import load_profiles

cli = typer.Typer(no_args_is_help=True, help="Build, organize, analyze and sequence a DJ library.",
                  pretty_exceptions_enable=False)
pull = typer.Typer(no_args_is_help=True, help="Add a playlist, album, track or artist to the library.")
artists = typer.Typer(no_args_is_help=True, help="Manage artist profiles.")
library = typer.Typer(no_args_is_help=True, help="Browse the library.")
config = typer.Typer(no_args_is_help=True, help="Check configuration.")
for sub, name in ((pull, "pull"), (artists, "artists"), (library, "library"), (config, "config")):
    cli.add_typer(sub, name=name)

out, err = Console(soft_wrap=True), Console(stderr=True, soft_wrap=True)
state: dict = {"config": None}
Json = Annotated[bool, typer.Option("--json", help="Print JSON.")]
Dry = Annotated[bool, typer.Option("--dry-run", help="Show what would happen without changing anything.")]
Prune = Annotated[bool, typer.Option("--prune", help="Delete library files for tracks no longer in the source.")]
Fetch = Annotated[bool, typer.Option("--download", help="Fetch audio with yt-dlp when the source hosts none.")]


@cli.callback()
def _root(config_file: Annotated[Optional[Path], typer.Option("--config", "-c", help="Config file.")] = None):
    state["config"] = config_file


@contextmanager
def app(download: bool = False):
    cfg = load_config(state["config"])
    a = App(cfg, download=True) if download else App(cfg)
    try:
        yield a
    finally:
        a.close()


def emit(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


COLORS = {"failed": "red", "missing": "yellow", "imported": "green", "downloaded": "green", "analyzed": "green"}


def listener(quiet: bool):
    def show(e: Event) -> None:
        if e.kind == "done" and not quiet:
            color = COLORS.get(e.status, "dim")
            err.print(f"[{color}]{e.status:>14}[/] {escape(e.label)} [dim]{escape(e.detail)}[/]", highlight=False)
    return show


def finish(reports: list[Report], as_json: bool) -> None:
    if as_json:
        emit([r.model_dump() | {"counts": r.counts} for r in reports])
    else:
        for r in reports:
            out.print(f"\n[bold]{escape(r.title)}[/]: " + (", ".join(f"{n} {s}" for s, n in r.counts.items()) or "no tracks"))
            for label in r.removed:
                note = "pruned" if label in r.pruned else "no longer in source"
                out.print(f"  [yellow]{note}[/] {escape(label)}")
            for w in r.warnings:
                out.print(f"  [yellow]{escape(w)}[/]")
            if r.playlist:
                out.print(f"  Playlist: {escape(r.playlist)}")
    if any(x.status == "failed" for r in reports for x in r.results):
        raise typer.Exit(1)


def _pull(ref: str, dry_run: bool, prune: bool, as_json: bool, kinds: set[str], download: bool = False) -> None:
    with app(download) as a:
        resolved = a.registry.resolve(ref)
        if resolved.kind not in kinds:
            raise wrong_kind(resolved.kind, kinds, ref)
        finish([a.pipeline.pull(resolved, dry_run, prune, listener(as_json), a.artist_tags())], as_json)


ARTIST = {"artist", "user", "tracks"}
# The pull command that takes each kind of link, and a plain name for the kinds that are not a command.
COMMANDS = {"playlist": "playlist", "likes": "playlist", "reposts": "playlist", "setlist": "playlist",
            "album": "album", "track": "track", "search": "track",
            "artist": "artist", "user": "artist", "tracks": "artist"}
NAMES = {"likes": "list of likes", "reposts": "list of reposts", "user": "artist", "tracks": "artist",
         "search": "search for a track"}


def _a(noun: str) -> str:
    return f"{'an' if noun[:1] in 'aeiou' else 'a'} {noun}"


def wrong_kind(kind: str, kinds: set[str], ref: str) -> MixCrateError:
    """Says what was passed, what the command takes, and the pull command that takes it."""
    # The command's own kind comes first: it is the one most of the kinds it takes belong to.
    count = Counter(COMMANDS.get(k, k) for k in kinds)
    takes = " or ".join(_a(c) for c in sorted(count, key=lambda c: (-count[c], c)))
    what = "That" if kind in ("setlist", "search") else "That link"  # a file or typed words, not a link
    command = COMMANDS.get(kind)
    return MixCrateError(f"{what} is {_a(NAMES.get(kind, kind))}, not {takes}.",
                         f'Try: mixcrate pull {command} "{ref}"' if command else None)


@pull.command("playlist")
def pull_playlist(url: str, dry_run: Dry = False, prune: Prune = False, as_json: Json = False,
                  download: Fetch = False):
    """Playlist, likes or reposts URL, web page or feed of audio files, or a CSV, M3U, PLS or text setlist.

    A web page is crawled using the `crawl` config defaults.
    """
    _pull(url, dry_run, prune, as_json, {"playlist", "likes", "reposts", "setlist", "album"}, download)


@pull.command("album")
def pull_album(url: str, dry_run: Dry = False, prune: Prune = False, as_json: Json = False,
               download: Fetch = False):
    """Album or EP URL."""
    _pull(url, dry_run, prune, as_json, {"album", "playlist"}, download)  # SoundCloud albums are playlists


@pull.command("track")
def pull_track(ref: str, dry_run: Dry = False, as_json: Json = False, download: Fetch = False):
    """Track URL, or free text to search for."""
    _pull(ref, dry_run, False, as_json, {"track", "search"}, download)


@pull.command("artist")
def pull_artist(url: str, dry_run: Dry = False, prune: Prune = False, as_json: Json = False,
                download: Fetch = False):
    """Artist, user or channel URL."""
    _pull(url, dry_run, prune, as_json, ARTIST, download)


def _or_config(field: str) -> str:
    """What the help shows as the default of a crawl option: the built-in value, or the one in the config."""
    return f"{getattr(Crawl(), field)}, or crawl.{field} in the config"


@cli.command()
def crawl(url: str,
          depth: Annotated[Optional[int], typer.Option("--depth", "-d", min=0, max=10,
                                                      show_default=_or_config("depth"),
                                                      help="How many link hops to follow.")] = None,
          max_pages: Annotated[Optional[int], typer.Option("--max-pages", min=1, max=5000,
                                                           show_default=_or_config("max_pages"),
                                                           help="Maximum pages to fetch.")] = None,
          any_host: Annotated[bool, typer.Option("--any-host",
                                                 help="Follow links to other hosts too.")] = False,
          include: Annotated[Optional[list[str]], typer.Option("--include", "-i",
                                                               help="Only URLs matching this regex.")] = None,
          exclude: Annotated[Optional[list[str]], typer.Option("--exclude", "-x",
                                                               help="Skip URLs matching this regex.")] = None,
          dry_run: Dry = False, as_json: Json = False):
    """Crawl a page recursively and pull every audio file it links to.

    An option that is left out takes its value from the crawl block of the config.
    """
    with app() as a:
        base = a.cfg.crawl
        settings = Crawl(depth=base.depth if depth is None else depth,
                         max_pages=base.max_pages if max_pages is None else max_pages,
                         same_host=base.same_host and not any_host,
                         include=include or base.include, exclude=exclude or base.exclude)
        resolved = DirectProvider(a.http, settings).resolve(url)
        finish([a.pipeline.pull(resolved, dry_run, False, listener(as_json), a.artist_tags())], as_json)


@cli.command()
def download(profile: Annotated[Optional[Path], typer.Option(help="Artist profile file.")] = None,
             playlist: Annotated[Optional[str], typer.Option(help="Playlist URL or setlist file.")] = None,
             catalog: Annotated[bool, typer.Option(help="With --playlist, also pull each artist's catalog.")] = False,
             dry_run: Dry = False, prune: Prune = False, as_json: Json = False, fetch: Fetch = False):
    """Import profiles and pull a playlist, tagging tracks by those artists. Without --playlist, pull their catalogs."""
    if not profile and not playlist:
        raise MixCrateError("Nothing to download.", "Pass --profile, --playlist, or both.")
    with app(fetch) as a:
        profiles = load_profiles(profile) if profile else []
        a.import_artists(profiles)
        refs = [playlist] if playlist else []
        if catalog or not playlist:
            refs += [u for p in profiles for u in p.urls]
        finish([a.pipeline.pull(a.registry.resolve(r), dry_run, prune, listener(as_json), a.artist_tags())
                for r in refs], as_json)


@cli.command()
def search(query: str, source: Annotated[Optional[str], typer.Option(help="spotify or soundcloud")] = None,
           limit: int = 10, as_json: Json = False):
    """Search for tracks."""
    with app() as a:
        hits = a.registry.search(query, source, limit)
    if as_json:
        return emit([h.model_dump(exclude_none=True) for h in hits])
    for h in hits:
        out.print(f"{escape(h.label)}  [dim]{escape(h.album or '')}  {escape(h.source_url)}[/]")


@artists.command("import")
def artists_import(path: Path, as_json: Json = False):
    """Import artist profiles from YAML, JSON or CSV."""
    profiles = load_profiles(path)
    with app() as a:
        a.import_artists(profiles)
    if as_json:
        emit([p.model_dump() for p in profiles])
    else:
        out.print(f"Imported {len(profiles)} artists: {escape(', '.join(p.artist_name for p in profiles))}")


@artists.command("list")
def artists_list(as_json: Json = False):
    """List imported artists."""
    with app() as a:
        rows = a.store.artists()
    if as_json:
        return emit(rows)
    for r in rows:
        out.print(f"{escape(r['artist_name'])}  [dim]{escape(', '.join(r['tags']))}[/]")


@cli.command()
def analyze(folder: Path, force: Annotated[bool, typer.Option(help="Ignore cached results.")] = False,
            as_json: Json = False):
    """Analyze every audio file in a folder."""
    with app() as a:
        finish([a.pipeline.analyze_folder(folder, listener(as_json), force)], as_json)


@cli.command()
def plan(playlist: Annotated[Optional[str], typer.Option(help="URL, CSV or M3U. Default: the whole library.")] = None,
         target_energy: Annotated[str, typer.Option(help="rising, falling, flat, peak or wave")] = "rising",
         reference: Annotated[Optional[Path], typer.Option(help="Recorded mix to emulate.")] = None,
         limit: Annotated[Optional[int], typer.Option(min=1, help="Maximum tracks.")] = None,
         planner: Annotated[str, typer.Option(help="Who orders the set. See: mixcrate planners")] = BUILT_IN,
         brief: Annotated[str, typer.Option(help="What the set is for, in your own words. Read by models.")] = "",
         export: Annotated[Optional[list[Path]], typer.Option(help="Write .m3u8 or Rekordbox .xml. Repeatable.")] = None,
         as_json: Json = False):
    """Order tracks into a set and explain each transition."""
    with app() as a:
        p = a.plan(playlist, target_energy, limit, reference, planner, brief)
        written = [str(a.export(p, e)) for e in export or []]
    if as_json:
        steps = [{"position": s.position, "path": s.track.path, "artist": s.track.intent.primary_artist,
                  "title": s.track.intent.title, "bpm": s.track.analysis.bpm, "camelot": s.track.analysis.camelot,
                  "energy": s.track.analysis.energy, "rationale": s.rationale, "cost": s.cost, "note": s.note} for s in p.steps]
        return emit({"title": p.title, "planner": p.planner, "message": p.message, "curve": p.curve, "steps": steps, "skipped": p.skipped, "exports": written})
    if p.message:
        err.print(f"[yellow]{escape(p.message)}[/]\n", highlight=False)
    if p.title:
        out.print(f"[bold]{escape(p.title)}[/]\n", highlight=False)
    for s in p.steps:
        note = f"\n    {escape(s.note)}" if s.note else ""
        out.print(f"[bold]{s.position:>2}. {escape(s.track.intent.label)}[/]{note}\n    [dim]{escape(s.rationale)}[/]",
                  highlight=False)
    if p.skipped:
        out.print(f"\n[yellow]Not included:[/] {escape(', '.join(p.skipped))}")
    for w in written:
        out.print(f"Wrote {escape(w)}")


@cli.command()
def planners(as_json: Json = False):
    """List what can plan a set: MixCrate itself, and any model it can reach."""
    with app() as a:
        found = a.advisor.choices()
    if as_json:
        return emit(found)
    for c in found:
        out.print(f"{escape(c['id'])}  [dim]{escape(c['name'])}, {escape(c['where'])}[/]", highlight=False)


def track_row(t: LibraryTrack) -> dict:
    a, o = t.analysis, origins.of(t)
    return {"id": t.id, "path": t.path, "artist": t.intent.primary_artist, "title": t.intent.title,
            "artists": t.intent.all_artists or [t.intent.primary_artist], "duration": t.intent.duration or (a and a.duration),
            "album": t.intent.album, "quality": t.quality, "tags": t.intent.tags, "bpm": a and a.bpm,
            "key": a and a.key, "camelot": a and a.camelot, "energy": a and a.energy, "lufs": a and a.lufs,
            "genre": t.intent.genre, "added": o.added, "how": o.how, "source": origins.source_name(o.source), "link": o.link,
            "came_with": o.list, "original": o.original, "wanted": o.wanted}


@library.command("search")
def library_search(text: Annotated[str, typer.Argument()] = "", bpm_min: Optional[float] = None,
                   bpm_max: Optional[float] = None, key: Annotated[Optional[str], typer.Option(help="Camelot, e.g. 8A")] = None,
                   energy_min: Optional[float] = None, energy_max: Optional[float] = None, as_json: Json = False):
    """Find tracks by text, BPM, key or energy."""
    with app() as a:
        rows = [track_row(t) for t in a.store.search(text, bpm_min, bpm_max, key, energy_min, energy_max)]
    if as_json:
        return emit(rows)
    table = Table("Artist", "Title", "Album", "BPM", "Key", "Energy")
    for r in rows:
        table.add_row(*(escape(str(v)) if v is not None else "" for v in
                        (r["artist"], r["title"], r["album"], r["bpm"], r["camelot"], r["energy"])))
    out.print(table)


@library.command("arrange")
def library_arrange(dry_run: Dry = False, as_json: Json = False):
    """Move everything saved so far into the folder layout that is set in the config."""
    with app() as a:
        finish([a.pipeline.arrange(listener(as_json), dry_run)], as_json)


@config.command("validate")
def config_validate(as_json: Json = False):
    """Check the config file, tools, folders and credentials."""
    from . import audio
    from .analysis.analyzer import _librosa

    cfg, problems = load_config(state["config"]), []
    for name in ("ffmpeg", "ffprobe"):
        try:
            audio.tool(name)
        except MissingDependency as e:
            problems.append(str(e))
    problems += [f"Crate folder not found: {f}" for f in cfg.crate_folders if not f.expanduser().is_dir()]
    found = find_config(state["config"])
    info = {"config": str(found) if found else None, "library": str(cfg.library),
            "crate_folders": [str(f) for f in cfg.crate_folders], "spotify": cfg.spotify.configured,
            "soundcloud": cfg.soundcloud.configured, "youtube": bool(cfg.youtube.api_key),
            "librosa": _librosa() is not None, "problems": problems}
    if as_json:
        emit(info)
    else:
        for k, v in info.items():
            if k != "problems":
                out.print(f"{k:>14}: {'yes' if v is True else 'no' if v is False else escape(str(v or 'none'))}")
        for p in problems:
            out.print(f"[red]{escape(p)}[/]")
    if problems:
        raise typer.Exit(1)


@cli.command()
def web(host: str = "127.0.0.1", port: int = 8765,
        open_browser: Annotated[bool, typer.Option("--open", help="Open the browser, on the next free port if "
                                                                  "this one is taken.")] = False):
    """Open the web UI server."""
    try:
        import uvicorn

        from .web import create_app
    except ImportError as e:
        raise MissingDependency("The web UI packages are not installed.", 'pip install ".[web]" in the project folder') from e
    if open_browser:
        port, running = desktop.find_port(port)
        if running:
            out.print("MixCrate is already running.")
            webbrowser.open(f"http://127.0.0.1:{port}")
            return
        desktop.open_when_ready(port)
    cfg = load_config(state["config"])
    config_file = find_config(state["config"]) or SEARCH_PATHS[-1].expanduser()
    try:
        a = App(cfg, download=True)
    except (OSError, sqlite3.Error) as e:
        raise MixCrateError(f"MixCrate cannot save to {cfg.library}.",
                            f"Connect that drive, or change library_path in {config_file}") from e
    out.print(f"MixCrate is running at http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}")
    uvicorn.run(create_app(a, config_file.resolve()), host=host, port=port, log_level="warning")


def main() -> None:
    try:
        cli()
    except MixCrateError as e:
        if "--json" in sys.argv:
            emit({"error": e.message, "hint": e.hint})
        else:
            err.print(f"[red]Error:[/] {escape(str(e))}", highlight=False)
        sys.exit(2)


if __name__ == "__main__":
    main()
