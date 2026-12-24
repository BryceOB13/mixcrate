"""Small native stream readers shared by providers."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from ..errors import ProviderError
from ..http import Http, Progress

EXTENSIONS = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "video/mp4": "m4a",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
    "audio/webm": "opus",
    "video/webm": "opus",
    "audio/flac": "flac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}
MAP = re.compile(r'^#EXT-X-MAP:.*URI="([^"]+)"', re.I)
BANDWIDTH = re.compile(r"\bBANDWIDTH=(\d+)", re.I)


def audio_extension(mime: str, url: str = "") -> str:
    """The file suffix an audio MIME type calls for, without trusting a CDN's path."""
    kind = (mime or "").split(";", 1)[0].strip().lower()
    if kind in EXTENSIONS:
        return EXTENSIONS[kind]
    suffix = Path(urlsplit(url).path).suffix.lower().lstrip(".")
    if suffix in {"mp3", "m4a", "aac", "ogg", "oga", "opus", "flac", "wav", "aiff"}:
        return suffix
    raise ProviderError(f"The source offered an unsupported audio type ({kind or 'not stated'}).")


def _media_playlist(http: Http, url: str) -> tuple[str, str]:
    """Read a media playlist, following a master playlist to its highest-bandwidth audio variant."""
    text = http.get(url).text
    variants: list[tuple[int, str]] = []
    bandwidth = None
    for line in (line.strip() for line in text.splitlines()):
        if line.startswith("#EXT-X-STREAM-INF:"):
            m = BANDWIDTH.search(line)
            bandwidth = int(m[1]) if m else 0
        elif line and not line.startswith("#"):
            if bandwidth is not None:
                variants.append((bandwidth, urljoin(url, line)))
                bandwidth = None
    if variants:
        chosen = max(variants, key=lambda item: item[0])[1]
        return chosen, http.get(chosen).text
    return url, text


def download_hls(http: Http, url: str, dest: Path, progress: Progress | None = None) -> Path:
    """Assemble an unencrypted HLS audio playlist locally, including a fragmented-MP4 init segment."""
    url, text = _media_playlist(http, url)
    if re.search(r"^#EXT-X-(?:SESSION-)?KEY:.*METHOD=(?!NONE\b)", text, re.I | re.M):
        raise ProviderError("The source's HLS stream is encrypted; the native downloader cannot read it.")
    if re.search(r"^#EXT-X-BYTERANGE:", text, re.I | re.M):
        raise ProviderError("The source's byte-ranged HLS stream is not supported natively.")
    init = None
    segments: list[str] = []
    for line in (line.strip() for line in text.splitlines()):
        if m := MAP.match(line):
            init = urljoin(url, m[1])
        elif line and not line.startswith("#"):
            segments.append(urljoin(url, line))
    if not segments:
        raise ProviderError("The source returned an HLS playlist with no audio segments.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    done = 0
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=dest.name + ".hls-") as tmp:
        try:
            with part.open("wb") as out:
                for n, segment in enumerate(([init] if init else []) + segments):
                    target = Path(tmp) / f"{n:06d}"
                    base = done

                    def report(got: int, total: int | None, base: int = base) -> None:
                        if progress:
                            progress(base + got, None)

                    http.download(segment, target, progress=report if progress else None)
                    data = target.read_bytes()
                    out.write(data)
                    done += len(data)
            part.replace(dest)
        finally:
            part.unlink(missing_ok=True)
    if progress:
        progress(done, done)
    return dest
