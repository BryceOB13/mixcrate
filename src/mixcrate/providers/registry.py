from __future__ import annotations

import os
import re
from pathlib import Path

from ..errors import ConfigError, MixCrateError, UnsupportedURL
from ..models import Resolved, TrackIntent
from ..setlists import read_setlist
from .base import Provider
from .ytdlp import Downloader

# A link pasted without its scheme, as in 'soundcloud.com/name/sets/x': a host name, a slash, a path.
LINK = re.compile(r"https?://|spotify:", re.I)
BARE_LINK = re.compile(r"(?P<host>(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?)(?P<path>/\S*)", re.I)
# What each provider reads, in the words the hint lists for a link that none of them took.
LINK_KINDS = {
    "spotify": "Spotify tracks, albums, playlists and artists",
    "soundcloud": "SoundCloud tracks, sets and profiles",
    "deezer": "Deezer tracks, albums, playlists and artists",
    "youtube": "YouTube videos, playlists and channels",
    "internet_archive": "Internet Archive items and collections",
    "direct": "audio files, podcast feeds, playlist files and pages that list audio",
}


def _as_written(row: TrackIntent, got: TrackIntent) -> TrackIntent:
    """The track a setlist row links to. Names its link could only guess at come from the row, if it has them."""
    known = {f: getattr(row, f) for f in ("title", "primary_artist") if f in got.guessed and f not in row.guessed}
    if "primary_artist" in known:
        known["all_artists"] = row.all_artists
    return got.model_copy(update=known | {"guessed": [f for f in got.guessed if f not in known]})


class _MetadataDownloads(Provider):
    name = "setlist"

    def __init__(self, downloader: Downloader | None):
        self.downloader = downloader

    def can_handle(self, url: str) -> bool:
        return False

    def resolve(self, url: str) -> Resolved:
        raise UnsupportedURL("Setlist files are resolved by the registry.")

    def extract_info(self, intent: TrackIntent) -> dict:
        return intent.model_dump(exclude_none=True) | {"formats": []}

    def can_download(self, intent: TrackIntent) -> bool:
        return self.downloader is not None

    def download(self, intent: TrackIntent, dest: Path, quality="best", progress=None) -> Path:
        if self.downloader is None:
            return super().download(intent, dest, quality, progress)
        return self.downloader.fetch(intent, dest, quality, progress)


class Registry:
    """Routes any input to the first provider that accepts it. Order matters: the generic one is last."""

    def __init__(self, providers: list[Provider], downloader: Downloader | None = None):
        self.providers = providers
        self.metadata_downloads = _MetadataDownloads(downloader)

    def for_url(self, url: str) -> Provider:
        for p in self.providers:
            if p.can_handle(url):
                return p
        kinds = "; ".join(LINK_KINDS.get(p.name, p.name) for p in self.providers)
        raise UnsupportedURL(f"No provider can handle {url}", f"Links that work: {kinds}.")

    def for_intent(self, intent: TrackIntent) -> Provider | None:
        found = next((p for p in self.providers if p.name == intent.source_platform), None)
        if found is None and intent.source_platform == "setlist":
            return self.metadata_downloads
        return found

    def resolve(self, ref: str) -> Resolved:
        ref = ref.strip()
        if m := LINK.match(ref):  # a phone keyboard likes to write 'Https://'
            ref = m[0].lower() + ref[m.end():]
            return self.for_url(ref).resolve(ref)
        kind = Path(ref).suffix.lower()
        # Typed words can end in '.txt' too, so one of those has to be a file.
        if kind in {".csv", ".m3u", ".m3u8", ".pls"} or (kind == ".txt" and Path(ref).expanduser().is_file()):
            return self._setlist(Path(ref).expanduser())
        bare = BARE_LINK.fullmatch(ref)
        if bare and not os.path.exists(ref):  # typed or pasted without https://, and no file of that name
            url = f"https://{bare['host'].lower()}{bare['path']}"
            return self.for_url(url).resolve(url)
        hits = self.search(ref, limit=1)
        if not hits:
            raise UnsupportedURL(f"Nothing found for {ref!r}")
        return Resolved(kind="search", key=f"search:{ref.lower()}", title=ref, intents=hits)

    def _setlist(self, path: Path) -> Resolved:
        intents: list[TrackIntent] = []
        unread: list[MixCrateError] = []
        warnings: list[str] = []
        partial = False
        for i in read_setlist(path):
            if not LINK.match(i.source_url):
                intents.append(i)
                continue
            try:
                got = self.resolve(i.source_url)
                warnings += got.warnings
                partial = partial or got.partial
                intents += [_as_written(i, got.intents[0])] if len(got.intents) == 1 else got.intents
            except MixCrateError as e:  # one dead link costs one row; a row with a name is kept as written
                unread.append(e)
                intents += [i] if i.title and i.title != i.source_url else []
        if unread and not intents:
            raise unread[0]
        n = len(unread)
        warnings += [f"{path.name}: {n} link{'' if n == 1 else 's'} could not be read. The first: "
                    f"{unread[0].message}"] if unread else []
        intents = [i.model_copy(update={"order": n}) for n, i in enumerate(intents, 1)]
        return Resolved(kind="setlist", key=f"setlist:{path.resolve()}", title=path.stem, url=str(path),
                        intents=intents, warnings=warnings, partial=partial or bool(unread))

    def search(self, query: str, source: str | None = None, limit: int = 10) -> list[TrackIntent]:
        names = [source] if source else ["spotify", "soundcloud"]
        error: ConfigError | None = None
        for name in names:
            p = next((p for p in self.providers if p.name == name), None)
            if p is None:
                raise UnsupportedURL(f"Unknown source {name!r}")
            try:
                return p.search(query, limit)
            except ConfigError as e:
                error = error or e
        raise error or UnsupportedURL("No search provider is available.")
