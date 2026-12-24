"""Native audio acquisition, with the bundled yt-dlp as a fallback."""
from __future__ import annotations

import glob
import re
import shutil
from pathlib import Path
from typing import Any

from .. import audio
from ..config import Download
from ..errors import AcquisitionUnavailable, AnalysisError, MissingDependency, ProviderError
from ..http import Progress
from ..matching import MAX_DURATION_DIFFERENCE, clean_title, ranked
from ..models import TrackIntent
from .base import AUDIO_EXTS, split_title

ANSI = re.compile(r"\x1b\[[0-9;]*m")
# yt-dlp's search prefixes: the same free-text query against either catalogue.
SEARCH = {"youtube": "ytsearch", "soundcloud": "scsearch"}
WATCH = "https://www.youtube.com/watch?v={}"
COOKIE_HINT = ("YouTube is asking for a logged-in session. Set `download.cookies_from_browser` to the "
               "browser you are signed into (chrome, firefox, edge, safari) or export a Netscape "
               "cookies.txt and set `download.cookies_file`.")
UNAVAILABLE = re.compile(r"video unavailable|private video|has been removed|not available in your country|"
                         r"members-only|confirm your age|age-restricted", re.I)


def _clean(message: str) -> str:
    return ANSI.sub("", message).removeprefix("ERROR: ").strip()


def _bitrate(value: str) -> str:
    return re.sub(r"[^0-9]", "", str(value)) or "320"


def _browser(value: str) -> tuple:
    """'chrome' / 'firefox:work' / 'chrome:/path/to/profile' -> what yt-dlp wants."""
    parts = [p for p in str(value).split(":", 1) if p] or ["chrome"]
    return tuple(parts) if len(parts) > 1 else (parts[0],)


def _hook(progress: Progress):
    def report(d: dict) -> None:
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d.get("status") == "downloading":
            progress(int(d.get("downloaded_bytes") or 0), int(total) if total else None)
        elif d.get("status") == "finished" and total:
            progress(int(total), int(total))
    return report


class Downloader:
    """Native provider acquisition and the bundled yt-dlp fallback, shared by every source."""

    def __init__(self, cfg: Download, cookies_file: Path | None = None, proxy: str | None = None,
                 threshold: float = 80):
        self.cfg = cfg
        self.cookies_file = cfg.cookies_file or cookies_file
        self.proxy = cfg.proxy or proxy
        self.threshold = threshold
        self._module = None
        self.native: dict[str, Any] = {}

    def attach(self, *providers) -> None:
        """Use each provider's public search and stream support before reaching for yt-dlp."""
        self.native |= {p.name: p for p in providers}

    def _optional_module(self):
        if self._module is None:
            try:
                import yt_dlp
            except ImportError:
                return None
            self._module = yt_dlp
        return self._module

    @property
    def module(self):
        if (yt := self._optional_module()) is None:
            raise MissingDependency(
                "The yt-dlp fallback is not installed.",
                "Reinstall MixCrate, or install it directly: pip install yt-dlp")
        return yt

    def options(self, dest: Path | None = None, progress: Progress | None = None) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True, "no_warnings": True, "noprogress": True,
            "noplaylist": True, "socket_timeout": self.cfg.timeout,
            "retries": 3, "extractor_retries": 2, "ignoreerrors": False,
        }
        if self.cookies_file:
            opts["cookiefile"] = str(Path(self.cookies_file).expanduser())
        if self.cfg.cookies_from_browser:
            opts["cookiesfrombrowser"] = _browser(self.cfg.cookies_from_browser)
        if self.proxy:
            opts["proxy"] = self.proxy
        if dest is None:
            opts |= {"skip_download": True}
            return opts
        opts |= {
            "format": "bestaudio/best",
            "outtmpl": f"{dest}.%(ext)s",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                "preferredquality": _bitrate(self.cfg.mp3_bitrate)}],
        }
        if shutil.which("ffmpeg") is None:
            raise MissingDependency("ffmpeg is required to write MP3s.", "brew install ffmpeg")
        if progress:
            opts["progress_hooks"] = [_hook(progress)]
        return opts

    def extract(self, url: str, flat: bool = False) -> dict:
        """Flat extraction lists a playlist or channel without opening any of its videos."""
        yt = self.module
        opts = self.options() | ({"extract_flat": "in_playlist", "noplaylist": False} if flat else {})
        try:
            with yt.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False) or {}
        except yt.utils.DownloadError as e:
            raise self._explain(_clean(str(e)), url) from None

    def _native_search(self, query: str, limit: int, source: str) -> list[TrackIntent] | None:
        provider = self.native.get(source)
        if provider is None:
            return None
        try:
            hits = provider.search(query, limit)
        except ProviderError:
            if self._optional_module() is None:
                raise
            return None  # the optional extractor may understand a changed page
        if hits or self._optional_module() is None:
            return hits[:limit]
        return None

    def search(self, query: str, limit: int | None = None, source: str = "youtube") -> list[TrackIntent]:
        """Resolve a free-text query to candidate recordings without opening any of them."""
        limit = limit or self.cfg.search_results
        if (native := self._native_search(query, limit, source)) is not None:
            return native
        yt = self.module
        if not (prefix := SEARCH.get(source)):
            raise ProviderError(f"{source} is not a search source.", f"Use one of {', '.join(SEARCH)}.")
        # Flat extraction stops at the search page. Resolving every hit would spend one player request
        # per result, and those are the requests a bot check rejects.
        opts = self.options() | {"playlistend": limit, "noplaylist": False, "extract_flat": "in_playlist"}
        try:
            with yt.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"{prefix}{limit}:{query}", download=False) or {}
        except yt.utils.DownloadError as e:
            raise self._explain(_clean(str(e)), query) from None
        out = []
        for entry in info.get("entries") or []:
            if not (entry or {}).get("id"):
                continue
            url = entry.get("webpage_url") or (WATCH.format(entry["id"]) if source == "youtube" else "")
            if not url:  # without a page to open there is nothing to fetch
                continue
            uploader = entry.get("uploader") or entry.get("channel") or "Unknown Artist"
            # Search hits are titled "Artist - Track (Official Video)", so the same split the API path
            # uses keeps the comparison against Spotify metadata honest.
            artist, title = split_title(entry.get("title") or "", uploader)
            out.append(TrackIntent(
                source_platform=source, platform_id=entry["id"], source_url=url,
                title=title or entry.get("title") or "", primary_artist=artist, all_artists=[artist],
                duration=entry.get("duration"), artwork_url=entry.get("thumbnail")))
        return out

    def _native_download(self, url: str, dest: Path, quality: str,
                         progress: Progress | None) -> Path | None:
        provider = next((p for p in self.native.values() if p.suitable(url)), None)
        if provider is None:
            return None
        try:
            raw = provider.native_download(url, dest, quality, progress)
            return self._native_mp3(raw, dest)
        except AcquisitionUnavailable:
            raise
        except ProviderError:
            if self._optional_module() is None:
                raise
        return None  # protected, expired or changed stream: let the optional extractor try

    def _native_mp3(self, raw: Path, dest: Path) -> Path:
        """Keep native downloads consistent with the optional backend without re-encoding MP3s."""
        from ..audio import to_mp3

        try:
            info = audio.probe(raw)
            if info.ext == "mp3":
                return raw if raw.suffix.lower() == ".mp3" else raw.replace(dest.with_name(f"{dest.name}.mp3"))
            out = dest.with_name(f"{dest.name}.mp3")
            to_mp3(raw, out, _bitrate(self.cfg.mp3_bitrate) + "k")
            raw.unlink(missing_ok=True)
            return out
        except AnalysisError as e:
            raw.unlink(missing_ok=True)
            raise ProviderError(f"The downloaded stream could not be read as audio: {e.message}") from e

    def download(self, url: str, dest: Path, quality: str = "best",
                 progress: Progress | None = None) -> Path:
        if quality == "lossless":
            raise AcquisitionUnavailable(
                "YouTube and SoundCloud streams are lossy, so there is no lossless copy to fetch.",
                "Set quality: best to accept the lossy stream.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._clear(dest)
        if (native := self._native_download(url, dest, quality, progress)) is not None:
            return native
        opts = self.options(dest, progress)
        yt = self.module
        try:
            with yt.YoutubeDL(opts) as ydl:
                if ydl.download([url]):
                    raise ProviderError(f"yt-dlp could not download {url}.")
        except yt.utils.DownloadError as e:
            raise self._explain(_clean(str(e)), url) from None
        return self._produced(dest, url)

    def alternatives(self, intent: TrackIntent, avoid: frozenset[str] = frozenset(),
                     query: str | None = None) -> list[TrackIntent]:
        """Every recording on every configured source that matches this intent, best first."""
        query = query or f"{intent.primary_artist} {intent.title}"
        hits: list[TrackIntent] = []
        failure: ProviderError | None = None
        for source in self.cfg.sources:
            try:
                hits += self.search(query, source=source)
            except ProviderError as e:  # one catalogue being down must not stop the other
                failure = failure or e
        usable = [h for h in hits if h.platform_id not in avoid and h.source_url not in avoid]
        if not usable:
            if not hits:  # nothing came back at all, which reads the same as nothing matching
                return ranked(intent, [], self.threshold)
            raise ProviderError(f"Every candidate for {intent.label} was already tried.",
                                failure.hint if failure else None)
        candidates = ranked(intent, usable, self.threshold)
        return sorted(candidates, key=lambda h: h.preview_only)  # a full stream beats a better-named preview

    def fetch(self, intent: TrackIntent, dest: Path, quality: str = "best",
              progress: Progress | None = None, avoid: frozenset[str] = frozenset()) -> Path:
        """Walk every match until a verified file appears, instead of giving up on the first refusal."""
        failures: list[tuple[TrackIntent, ProviderError]] = []
        tried = set(avoid)
        missing: AcquisitionUnavailable | None = None
        exhausted: ProviderError | None = None
        queries = [f"{intent.primary_artist} {intent.title}",
                   f"{clean_title(intent.title)} {intent.primary_artist} topic"]
        for query in queries:
            try:
                candidates = self.alternatives(intent, frozenset(tried), query)
            except AcquisitionUnavailable as e:
                missing = e
                continue  # an artist's Topic uploads can hold the recording the ordinary results missed
            except ProviderError as e:
                exhausted = e
                continue  # the follow-up query found no fresh candidate; keep the original failures
            for hit in candidates:
                tried |= {hit.platform_id, hit.source_url}
                try:
                    made = self.download(hit.source_url, dest, quality, progress)
                    self._verify_duration(intent, made)
                    return made
                except AcquisitionUnavailable as e:
                    if quality == "lossless":
                        raise
                    failures.append((hit, e))  # one preview does not rule out a full upload elsewhere
                except ProviderError as e:  # blocked, removed or wrong upload: the next one gets a turn
                    failures.append((hit, e))
        if not failures and (missing or exhausted):
            raise missing or exhausted
        count = len(failures)
        details = " | ".join(f"{h.source_platform} '{h.title}': {e.message}" for h, e in failures[-3:])
        hint = next((e.hint for _, e in reversed(failures) if e.hint), None)
        message = f"None of the {count} candidates for {intent.label} could be fetched."
        raise ProviderError(f"{message} {details}" if details else message, hint)

    def _verify_duration(self, intent: TrackIntent, path: Path) -> None:
        """Reject a mislabeled upload when the real audio length contradicts the requested recording."""
        if not intent.duration:
            return
        try:
            actual = audio.probe(path).duration
        except AnalysisError as e:
            path.unlink(missing_ok=True)
            raise ProviderError(f"The downloaded candidate could not be verified: {e.message}", e.hint) from e
        difference = abs(actual - intent.duration)
        if not actual or difference > MAX_DURATION_DIFFERENCE:
            path.unlink(missing_ok=True)
            raise ProviderError(
                f"Rejected a different recording or edit: the downloaded audio is {actual:.1f}s, "
                f"but {intent.label} is {intent.duration:.1f}s (difference {difference:.1f}s; "
                f"limit {MAX_DURATION_DIFFERENCE:.0f}s).")

    @staticmethod
    def _clear(dest: Path) -> None:
        """Forget a finished file from an earlier attempt, but keep `.part` so a resume still works."""
        for p in dest.parent.glob(f"{glob.escape(dest.name)}.*"):
            if p.suffix.lower().lstrip(".") in AUDIO_EXTS and not p.name.endswith(".part"):
                p.unlink(missing_ok=True)

    @staticmethod
    def _produced(dest: Path, url: str) -> Path:
        made = [p for p in dest.parent.glob(f"{glob.escape(dest.name)}.*")
                if p.suffix.lower().lstrip(".") in AUDIO_EXTS and not p.name.endswith(".part")]
        if not made:
            raise ProviderError(f"yt-dlp finished but wrote no audio file for {url}.")
        return min(made, key=lambda p: p.suffix.lower() != ".mp3")

    @staticmethod
    def _explain(message: str, source: str) -> ProviderError:
        if "sign in to confirm" in message.lower() or "not a bot" in message.lower():
            return ProviderError(f"yt-dlp was blocked while fetching {source}.", COOKIE_HINT)
        if UNAVAILABLE.search(message):
            return ProviderError(f"That recording is not playable for this account or region: {message}")
        if "is not a valid url" in message.lower() or "unsupported url" in message.lower():
            return ProviderError(f"No yt-dlp extractor handles {source}.")
        return ProviderError(message)
