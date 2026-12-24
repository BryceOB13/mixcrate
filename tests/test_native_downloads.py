"""Native acquisition works without importing yt-dlp, and protected streams stay untouched."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httpx
import pytest

from mixcrate.audio import AudioInfo
from mixcrate.config import Download, Network, OAuthCredentials, YouTubeCredentials
from mixcrate.errors import ProviderError
from mixcrate.http import Http
from mixcrate.models import TrackIntent
from mixcrate.providers import SoundCloudProvider, YouTubeProvider
from mixcrate.providers.streams import download_hls
from mixcrate.providers.ytdlp import Downloader

SC_TRACK = "https://soundcloud.com/artist-one/night-drive"
YT_TRACK = "https://www.youtube.com/watch?v=video000001"
HOME = b'''<script>window.__sc_hydration = [
{"hydratable":"apiClient","data":{"id":"public-client"}}
];</script>'''


def web(routes: list[tuple[str, object]]) -> tuple[Http, list[str]]:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        for pattern, reply in routes:
            if re.search(pattern, str(request.url)):
                if isinstance(reply, httpx.Response):
                    return reply
                if isinstance(reply, bytes):
                    return httpx.Response(200, content=reply)
                return httpx.Response(200, json=reply)
        raise AssertionError(f"unexpected request: {request.url}")

    http = Http(Network(requests_per_second=10000, retries=0), httpx.MockTransport(handler))
    http.sleep = lambda seconds: None
    return http, asked


def soundcloud(routes: list[tuple[str, object]]) -> tuple[SoundCloudProvider, list[str]]:
    http, asked = web(routes)
    return SoundCloudProvider(http, OAuthCredentials()), asked


def youtube(routes: list[tuple[str, object]]) -> tuple[YouTubeProvider, list[str]]:
    http, asked = web(routes)
    return YouTubeProvider(http, YouTubeCredentials()), asked


def downloader(*providers, sources: list[str] | None = None, bitrate: str = "320") -> Downloader:
    d = Downloader(Download(enabled=True, sources=sources or ["youtube", "soundcloud"], mp3_bitrate=bitrate))
    d.attach(*providers)
    return d


def sc_track(*transcodings: dict) -> dict:
    return {
        "id": 1,
        "kind": "track",
        "title": "Night Drive",
        "permalink_url": SC_TRACK,
        "duration": 240000,
        "user": {"username": "Artist One"},
        "media": {"transcodings": list(transcodings)},
    }


def transcoding(protocol: str, mime: str, preset: str, number: int = 1) -> dict:
    return {
        "url": f"https://api-v2.soundcloud.com/media/transcode/{number}",
        "preset": preset,
        "format": {"protocol": protocol, "mime_type": mime},
    }


def video_renderer(vid: str, title: str = "Artist One - Night Drive") -> dict:
    return {"videoRenderer": {
        "videoId": vid,
        "title": {"runs": [{"text": title}]},
        "ownerText": {"runs": [{"text": "Artist One"}]},
        "lengthText": {"simpleText": "4:00"},
        "thumbnail": {"thumbnails": []},
    }}


def youtube_page(player: dict | None = None, initial: dict | None = None) -> bytes:
    scripts = []
    if player is not None:
        scripts.append(f"var ytInitialPlayerResponse = {json.dumps(player)};")
    if initial is not None:
        scripts.append(f"var ytInitialData = {json.dumps(initial)};")
    return f"<html><script>{';'.join(scripts)}</script></html>".encode()


def player(*formats: dict) -> dict:
    return {
        "playabilityStatus": {"status": "OK"},
        "streamingData": {"adaptiveFormats": list(formats)},
    }


def direct(url: str, mime: str = "audio/mpeg", bitrate: int = 128000) -> dict:
    return {"url": url, "mimeType": mime, "bitrate": bitrate}


def test_native_youtube_search_needs_no_ytdlp(monkeypatch):
    provider, asked = youtube([(r"youtube\.com/results", youtube_page(initial={"contents": [video_renderer("abc")]}))])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    hits = downloader(provider).search("Artist One Night Drive", source="youtube")
    assert [(h.platform_id, h.primary_artist, h.title, h.duration) for h in hits] == [
        ("abc", "Artist One", "Night Drive", 240.0)]
    assert "search_query=Artist+One+Night+Drive" in asked[0]


def test_native_soundcloud_search_needs_no_ytdlp(monkeypatch):
    provider, _ = soundcloud([
        (r"^https://soundcloud\.com/$", HOME),
        (r"api-v2\.soundcloud\.com/search/tracks", {"collection": [sc_track()]}),
    ])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    hits = downloader(provider).search("Artist One Night Drive", source="soundcloud")
    assert [(h.source_url, h.primary_artist, h.title) for h in hits] == [
        (SC_TRACK, "Artist One", "Night Drive")]


def test_native_soundcloud_progressive_download_needs_no_ytdlp(tmp_path, songs, monkeypatch):
    provider, asked = soundcloud([
        (r"^https://soundcloud\.com/$", HOME),
        (r"api-v2\.soundcloud\.com/resolve", sc_track(transcoding("progressive", "audio/mpeg", "mp3_128k"))),
        (r"api-v2\.soundcloud\.com/media/transcode/1", {"url": "https://cdn.example/song.mp3"}),
        (r"cdn\.example/song\.mp3", (songs / "06.mp3").read_bytes()),
    ])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    got = downloader(provider).download(SC_TRACK, tmp_path / "track")
    assert got.name == "track.mp3"
    assert got.read_bytes() == (songs / "06.mp3").read_bytes()
    assert any("api-v2.soundcloud.com/resolve" in url for url in asked)


def test_native_soundcloud_refuses_a_preview_before_opening_its_stream(tmp_path):
    track = sc_track(transcoding("progressive", "audio/mpeg", "mp3_128k")) | {
        "duration": 30000, "full_duration": 240000, "policy": "SNIP",
    }
    provider, asked = soundcloud([
        (r"^https://soundcloud\.com/$", HOME),
        (r"api-v2\.soundcloud\.com/resolve", track),
    ])
    with pytest.raises(ProviderError, match="only a preview"):
        downloader(provider).download(SC_TRACK, tmp_path / "track")
    assert not any("transcode" in url for url in asked)


def test_native_soundcloud_hls_assembles_init_and_segments_then_converts(tmp_path, monkeypatch):
    playlist = b"""#EXTM3U
#EXT-X-MAP:URI=\"init.mp4\"
#EXTINF:4.0,
one.m4s
#EXTINF:4.0,
two.m4s
#EXT-X-ENDLIST
"""
    provider, asked = soundcloud([
        (r"^https://soundcloud\.com/$", HOME),
        (r"api-v2\.soundcloud\.com/resolve", sc_track(transcoding("hls", "audio/mp4", "aac_160k"))),
        (r"api-v2\.soundcloud\.com/media/transcode/1", {"url": "https://cdn.example/list/playlist.m3u8"}),
        (r"cdn\.example/list/playlist\.m3u8", playlist),
        (r"cdn\.example/list/init\.mp4", b"INIT"),
        (r"cdn\.example/list/one\.m4s", b"ONE"),
        (r"cdn\.example/list/two\.m4s", b"TWO"),
    ])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    monkeypatch.setattr("mixcrate.audio.probe", lambda path: AudioInfo("m4a", "aac", 160, 8, False))
    converted = []

    def convert(src: Path, dest: Path, bitrate: str):
        converted.append((src.read_bytes(), bitrate))
        dest.write_bytes(b"ID3 native")
        return dest

    monkeypatch.setattr("mixcrate.audio.to_mp3", convert)
    got = downloader(provider, bitrate="256").download(SC_TRACK, tmp_path / "track")
    assert got.name == "track.mp3" and got.read_bytes() == b"ID3 native"
    assert converted == [(b"INITONETWO", "256k")]
    assert [url.rsplit("/", 1)[-1] for url in asked[-3:]] == ["init.mp4", "one.m4s", "two.m4s"]


def test_native_youtube_uses_the_best_direct_audio_url(tmp_path, songs, monkeypatch):
    watch = player(
        direct("https://media.example/low", "audio/mp4", 64000),
        direct("https://media.example/best", "audio/mpeg", 128000),
        {"signatureCipher": "protected", "mimeType": "audio/webm", "bitrate": 256000},
    )
    provider, asked = youtube([
        (r"youtube\.com/watch", youtube_page(player=watch)),
        (r"media\.example/best", (songs / "06.mp3").read_bytes()),
    ])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    got = downloader(provider).download(YT_TRACK, tmp_path / "track")
    assert got.name == "track.mp3" and got.read_bytes() == (songs / "06.mp3").read_bytes()
    assert asked[-1] == "https://media.example/best"


def test_native_youtube_rejects_signature_protection_instead_of_bypassing_it(tmp_path, monkeypatch):
    provider, _ = youtube([(r"youtube\.com/watch", youtube_page(
        player=player({"signatureCipher": "protected", "mimeType": "audio/webm"})))])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    with pytest.raises(ProviderError, match="no directly downloadable audio URL") as error:
        downloader(provider).download(YT_TRACK, tmp_path / "track")
    assert "yt-dlp fallback" in str(error.value)


def test_native_candidates_fall_through_without_ytdlp(tmp_path, songs, monkeypatch):
    first = player({"signatureCipher": "protected", "mimeType": "audio/webm"})
    second = player(direct("https://media.example/working"))
    search = youtube_page(initial={"contents": [video_renderer("video000001"), video_renderer("video000002")]})
    provider, asked = youtube([
        (r"youtube\.com/results", search),
        (r"youtube\.com/watch\?v=video000001", youtube_page(player=first)),
        (r"youtube\.com/watch\?v=video000002", youtube_page(player=second)),
        (r"media\.example/working", (songs / "06.mp3").read_bytes()),
    ])
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    intent = TrackIntent(source_platform="spotify", platform_id="spotify1", title="Night Drive",
                         primary_artist="Artist One", all_artists=["Artist One"])
    got = downloader(provider, sources=["youtube"]).fetch(intent, tmp_path / "track")
    assert got.name == "track.mp3"
    assert "https://www.youtube.com/watch?v=video000001" in asked
    assert "https://www.youtube.com/watch?v=video000002" in asked


def test_encrypted_hls_is_refused_without_fetching_its_key_or_segments(tmp_path):
    playlist = b"""#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"
#EXTINF:4,
segment.m4s
"""
    http, asked = web([(r"cdn\.example/playlist\.m3u8", playlist)])
    with pytest.raises(ProviderError, match="encrypted"):
        download_hls(http, "https://cdn.example/playlist.m3u8", tmp_path / "track.m4a")
    assert len(asked) == 1
