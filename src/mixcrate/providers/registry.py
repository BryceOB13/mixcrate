from __future__ import annotations

from pathlib import Path

from ..errors import ConfigError, UnsupportedURL
from ..models import Resolved, TrackIntent
from ..setlists import read_setlist
from .base import Provider


class Registry:
    """Routes any input to the first provider that accepts it. Order matters: the generic one is last."""

    def __init__(self, providers: list[Provider]):
        self.providers = providers

    def for_url(self, url: str) -> Provider:
        for p in self.providers:
            if p.can_handle(url):
                return p
        raise UnsupportedURL(f"No provider can handle {url}")

    def for_intent(self, intent: TrackIntent) -> Provider | None:
        return next((p for p in self.providers if p.name == intent.source_platform), None)

    def resolve(self, ref: str) -> Resolved:
        ref = ref.strip()
        if ref.startswith(("http://", "https://", "spotify:")):
            return self.for_url(ref).resolve(ref)
        if ref.lower().endswith((".csv", ".m3u", ".m3u8")):
            return self._setlist(Path(ref).expanduser())
        hits = self.search(ref, limit=1)
        if not hits:
            raise UnsupportedURL(f"Nothing found for {ref!r}")
        return Resolved(kind="search", key=f"search:{ref.lower()}", title=ref, intents=hits)

    def _setlist(self, path: Path) -> Resolved:
        intents = []
        for i in read_setlist(path):
            if i.source_url.startswith(("http://", "https://", "spotify:")):
                found = self.for_url(i.source_url).resolve(i.source_url).intents
                intents += found
            else:
                intents.append(i)
        intents = [i.model_copy(update={"order": n}) for n, i in enumerate(intents, 1)]
        return Resolved(kind="setlist", key=f"setlist:{path.resolve()}", title=path.stem, url=str(path), intents=intents)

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
