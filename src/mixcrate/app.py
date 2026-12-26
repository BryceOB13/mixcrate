"""Wires the components together, plus operations shared by the CLI and web UI."""
from __future__ import annotations

from pathlib import Path

import httpx

from .advisor import BUILT_IN, Advisor
from .analysis import Analyzer, TagModel
from .config import Config
from .crate import Crate, intent_from_file
from .errors import MixCrateError
from .exports import rekordbox_xml
from .http import Http
from .matching import best, slug
from .models import LibraryTrack, Resolved
from .organizer import LibraryOrganizer, write_atomic
from .pipeline import Pipeline
from .planning import Plan, analyze_mix, emulate, in_order
from .providers import (DeezerProvider, DirectProvider, Downloader, InternetArchiveProvider, Registry,
                        SoundCloudProvider, SpotifyProvider, YouTubeProvider)
from .setlists import ArtistProfile
from .store import Store
from .template import sanitize


class App:
    def __init__(self, cfg: Config, transport: httpx.BaseTransport | None = None, tag_model: TagModel | None = None,
                 download: bool | None = None):
        self.cfg, self._options = cfg, {"transport": transport, "tag_model": tag_model, "download": download}
        self.store = Store(cfg.db_path)
        network = cfg.network.model_copy(update={
            "cookies_file": cfg.download.cookies_file or cfg.network.cookies_file,
            "proxy": cfg.download.proxy or cfg.network.proxy,
        })
        self.http = Http(network, transport)
        wanted = cfg.download.enabled if download is None else download
        self.downloader = Downloader(cfg.download, cookies_file=cfg.network.cookies_file, proxy=cfg.network.proxy,
                                     threshold=cfg.match_threshold) if wanted else None
        soundcloud = SoundCloudProvider(self.http, cfg.soundcloud, self.downloader)
        youtube = YouTubeProvider(self.http, cfg.youtube, self.downloader)
        if self.downloader is not None:
            self.downloader.attach(youtube, soundcloud)
        self.registry = Registry([
            SpotifyProvider(self.http, cfg.spotify, self.downloader), soundcloud,
            DeezerProvider(self.http, self.downloader), youtube,
            InternetArchiveProvider(self.http), DirectProvider(self.http, cfg.crawl)], self.downloader)
        self.organizer = LibraryOrganizer(cfg)
        self.analyzer = Analyzer(cfg.analysis, tag_model)
        self.advisor = Advisor(cfg.planner, transport)
        self.pipeline = Pipeline(cfg, self.store, self.http, self.registry, self.organizer,
                                 Crate(cfg.crate_folders, self.store, cfg.library), self.analyzer)

    def with_settings(self, **changes) -> App:
        """The same setup with some settings changed. Imported artists come along to a new library."""
        other = App(self.cfg.model_copy(update=changes), **self._options)
        known = {a["artist_name"] for a in other.store.artists()}
        other.import_artists([p for a in self.store.artists() if a["artist_name"] not in known
                              for p in [ArtistProfile.model_validate(a)]])
        return other

    def close(self) -> None:
        self.http.close()
        self.store.close()

    def import_artists(self, profiles: list[ArtistProfile]) -> None:
        for p in profiles:
            self.store.save_artist(p.artist_name, p.model_dump_json())

    def artist_tags(self) -> dict[str, list[str]]:
        return {a["artist_name"].lower(): a["tags"] for a in self.store.artists() if a["tags"]}

    def missing(self) -> list[dict]:
        """Songs on the lists pulled so far that are not here. Lists pulled before outcomes were kept say nothing
        about songs found in the checked folders, so those are looked up by name among the files seen there."""
        songs = self.store.missing()
        if not any(s["status"] == "unknown" for s in songs):
            return songs
        seen: dict[str, list[Path]] = {}
        for path, tags in self.store.crate_files():
            seen.setdefault(slug(intent_from_file(path, tags).label), []).append(path)
        return [s for s in songs if s["status"] != "unknown" or not any(p.is_file() for p in seen.get(slug(s["label"]), []))]

    def tracks_for(self, resolved: Resolved) -> tuple[list[LibraryTrack], list[str]]:
        """Library tracks for a playlist or setlist, and labels of those not in the library."""
        found, missing, library = [], [], self.store.tracks()
        for i in resolved.intents:
            t = self.store.by_key(i.key) or self.store.by_isrc(i.isrc)
            if not t and i.source_platform == "setlist" and i.source_url:
                t = self.store.by_path(Path(i.source_url))
            if not t and (hit := best(i, library, self.cfg.match_threshold)):
                t = hit[0]
            if t:
                found.append(t)
            else:
                missing.append(i.label)
        return found, missing

    def plan(self, playlist: str | None = None, curve: str = "rising", limit: int | None = None,
             reference: Path | None = None, planner: str = BUILT_IN, brief: str = "",
             ids: list[int] | None = None) -> Plan:
        missing: list[str] = []
        if ids is not None:
            tracks = [t for t in map(self.store.by_id, dict.fromkeys(ids)) if t]
        elif playlist:
            tracks, missing = self.tracks_for(self.registry.resolve(playlist))
            if not tracks:
                raise MixCrateError("None of that playlist is in the library yet.",
                                    f'Run: mixcrate pull playlist "{playlist}"')
        else:
            tracks = self.store.tracks()
        if reference:
            if not reference.expanduser().is_file():
                raise MixCrateError(f"Reference mix not found: {reference}")
            plan = emulate(analyze_mix(reference.expanduser(), self.analyzer), tracks)
        else:
            plan = self.advisor.plan(planner, tracks, curve, limit, brief)
        plan.skipped += missing
        return plan

    def sequence(self, ids: list[int]) -> Plan:
        """A plan for library tracks in the order given. Tracks that are gone are left out."""
        found = [t for t in map(self.store.by_id, dict.fromkeys(ids)) if t and t.analysis]
        gone = len(set(ids)) - len(found)
        return in_order(found, message=f"{gone} track{'s are' if gone > 1 else ' is'} not in the library any more."
                        if gone else None)

    def save_set(self, name: str, ids: list[int], replace: Path | None = None) -> Path:
        """Write an ordered set as a playlist. Another set with this name is kept unless it is the one to `replace`."""
        folder, plan = self.cfg.library / "playlists" / "sets", self.sequence(ids)
        if not plan.steps:
            raise MixCrateError("There are no tracks in this set to save.")
        base = sanitize(name) or "Set"
        path, n = folder / f"{base}.m3u8", 1
        while path.exists() and path != replace:
            n += 1
            path = folder / f"{base} ({n}).m3u8"
        return self.export(plan, path)

    def export(self, plan: Plan, path: Path) -> Path:
        path = path.expanduser().resolve()
        tracks = [s.track for s in plan.steps]
        if path.suffix.lower() == ".xml":
            write_atomic(path, rekordbox_xml(tracks, path.stem))
        elif path.suffix.lower() in {".m3u8", ".m3u"}:
            self.organizer.write_playlist(path, [(Path(t.path), t.intent) for t in tracks])
        else:
            raise MixCrateError(f"Cannot export to {path.name}.", "Use a .m3u8 or .xml (Rekordbox) filename.")
        return path
