"""What gets fetched, from where, and what happens when yt-dlp is absent or unconvinced."""
from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

from mixcrate.config import Download, Network, OAuthCredentials
from mixcrate.errors import AcquisitionUnavailable, MissingDependency, ProviderError
from mixcrate.http import Http
from mixcrate.models import Resolved, TrackIntent
from mixcrate.providers import DeezerProvider, SoundCloudProvider, SpotifyProvider, YouTubeProvider
from mixcrate.providers.ytdlp import Downloader

SC_TRACK = "https://soundcloud.com/forss/flickermood"


class FakeYtDlp(Downloader):
    """A stand-in for `Downloader`: the real ranking and walking, no network and no files."""

    def __init__(self, hits: list[TrackIntent] | None = None, sources: list[str] | None = None):
        super().__init__(Download(enabled=True, sources=sources or ["youtube", "soundcloud"]))
        self.hits = hits or []
        self.downloads: list[tuple[str, str]] = []
        self.queries: list[str] = []

    def search(self, query: str, limit: int | None = None, source: str = "youtube") -> list[TrackIntent]:
        self.queries.append(query)
        return [h for h in self.hits if h.source_platform == source]

    def download(self, url: str, dest: Path, quality: str = "best", progress=None) -> Path:
        self.downloads.append((url, quality))
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = dest.with_name(f"{dest.name}.mp3")
        out.write_bytes(b"ID3")
        return out

    @staticmethod
    def _verify_duration(intent: TrackIntent, path: Path) -> None:
        pass


def http_for(cfg: Network, handler=None) -> Http:
    h = Http(cfg, httpx.MockTransport(handler or (lambda r: httpx.Response(500))))
    h.sleep = lambda s: None
    return h


def youtube(downloader=None) -> YouTubeProvider:
    from mixcrate.config import YouTubeCredentials
    return YouTubeProvider(http_for(Network()), YouTubeCredentials(api_key="k"), downloader)


def soundcloud(downloader=None, handler=None) -> SoundCloudProvider:
    return SoundCloudProvider(http_for(Network(), handler), OAuthCredentials(client_id="i", client_secret="s"),
                              downloader)


def spotify(downloader=None) -> SpotifyProvider:
    return SpotifyProvider(http_for(Network()), OAuthCredentials(client_id="i", client_secret="s"), downloader)


def deezer(downloader=None) -> DeezerProvider:
    return DeezerProvider(http_for(Network()), downloader)


def yt_intent(**over) -> TrackIntent:
    base = dict(source_platform="youtube", platform_id="abc", source_url="https://www.youtube.com/watch?v=abc",
                title="Night Drive", primary_artist="Artist One", all_artists=["Artist One"])
    return TrackIntent(**(base | over))


def test_youtube_hands_the_watch_url_to_ytdlp(tmp_path):
    fake = FakeYtDlp()
    p = youtube(fake)
    assert p.can_download(yt_intent())
    got = p.download(yt_intent(), tmp_path / "track")
    assert got.name == "track.mp3"
    assert fake.downloads == [("https://www.youtube.com/watch?v=abc", "best")]


def test_youtube_builds_a_url_when_the_intent_has_none(tmp_path):
    fake = FakeYtDlp()
    youtube(fake).download(yt_intent(source_url=""), tmp_path / "track")
    assert fake.downloads[0][0] == "https://www.youtube.com/watch?v=abc"


def test_youtube_without_downloading_explains_how_to_enable_it(tmp_path):
    p = youtube(None)
    assert not p.can_download(yt_intent())
    with pytest.raises(AcquisitionUnavailable) as e:
        p.download(yt_intent(), tmp_path / "track")
    assert "download.enabled" in str(e.value)


def test_soundcloud_prefers_the_uploaders_own_file(tmp_path, songs):
    body = (songs / "06.mp3").read_bytes()
    fake = FakeYtDlp()

    def handler(request):
        if "oauth/token" in str(request.url):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        assert "download" in str(request.url)
        return httpx.Response(200, content=body)

    p = soundcloud(fake, handler)
    intent = TrackIntent(source_platform="soundcloud", platform_id="1", source_url=SC_TRACK,
                         title="Flickermood", primary_artist="Forss", all_artists=["Forss"],
                         download_url="https://api.soundcloud.com/tracks/1/download")
    got = p.download(intent, tmp_path / "track")
    assert got.suffix == ".mp3"
    assert fake.downloads == [], "the official file must win over a stream"


def test_soundcloud_streams_through_ytdlp_when_there_is_no_download(tmp_path):
    fake = FakeYtDlp()
    p = soundcloud(fake)
    intent = TrackIntent(source_platform="soundcloud", platform_id="1", source_url=SC_TRACK,
                         title="Flickermood", primary_artist="Forss", all_artists=["Forss"],
                         purchase_url="https://forss.bandcamp.com/track/flickermood")
    assert p.can_download(intent)
    p.download(intent, tmp_path / "track")
    assert fake.downloads == [(SC_TRACK, "best")]


def test_soundcloud_without_the_extra_keeps_pointing_at_the_store(tmp_path):
    p = soundcloud(None)
    intent = TrackIntent(source_platform="soundcloud", platform_id="1", source_url=SC_TRACK,
                         title="Flickermood", primary_artist="Forss", all_artists=["Forss"],
                         purchase_url="https://forss.bandcamp.com/track/flickermood")
    assert not p.can_download(intent)
    assert "no download" in p.no_audio(intent)
    with pytest.raises(AcquisitionUnavailable) as e:
        p.download(intent, tmp_path / "track")
    assert "bandcamp" in str(e.value)


def test_spotify_downloads_the_closest_match(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    right = yt_intent(title="Artist One - Night Drive", duration=241)
    wrong = yt_intent(platform_id="zzz", source_url="https://www.youtube.com/watch?v=zzz",
                      title="Something Else Entirely", primary_artist="Nobody", all_artists=["Nobody"],
                      duration=90)
    fake = FakeYtDlp([wrong, right])
    p = spotify(fake)
    assert p.can_download(want)
    p.download(want, tmp_path / "track")
    assert set(fake.queries) == {"Artist One Night Drive"}, "every configured source is asked"
    assert fake.downloads == [("https://www.youtube.com/watch?v=abc", "best")]


def test_full_length_candidates_go_before_better_named_previews(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    preview = yt_intent(title="Night Drive", duration=240, preview_only=True)
    full = yt_intent(platform_id="abc2", source_url="https://www.youtube.com/watch?v=abc2",
                     title="Night Drive", duration=241)
    fake = FakeYtDlp([preview, full])
    got = spotify(fake).download(want, tmp_path / "track")
    assert got.name == "track.mp3"
    assert fake.downloads == [(full.source_url, "best")]


def test_spotify_rejects_the_mislabeled_gotta_blast_recording(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="7de1qGSxUfnKLNqncRksuk",
                       title="Gotta Blast (feat. Diego Money & Bandman Fari)", primary_artist="Tay-K",
                       all_artists=["Tay-K", "Diego Money", "Bandmanfari"], duration=131)
    wrong = TrackIntent(source_platform="soundcloud", platform_id="soundcloud:tracks:597044796",
                        source_url="https://soundcloud.com/bryson-wilbur-579547055/diego-money-ft-tay-k-ft",
                        title="Gotta Blast", primary_artist="Diego money Ft Tay-K Ft Bandman Fari and Lil Bsavage",
                        all_artists=["Diego money Ft Tay-K Ft Bandman Fari and Lil Bsavage"], duration=138.612)
    right = TrackIntent(source_platform="soundcloud", platform_id="soundcloud:tracks:865741696",
                        source_url="https://soundcloud.com/nostrategyplug/tay-k-x-no-strategy-gotta-blast",
                        title="Gotta Blast (feat. Diego Money & Bandmanfari)",
                        primary_artist="Tay-K x No Strategy", all_artists=["Tay-K x No Strategy"], duration=130.819)
    fake = FakeYtDlp([wrong, right])
    got = spotify(fake).download(want, tmp_path / "track")
    assert got.name == "track.mp3"
    assert fake.downloads == [(right.source_url, "best")]


class FlakyYtDlp(FakeYtDlp):
    """Refuses the uploads a bot check would refuse."""

    def __init__(self, hits: list[TrackIntent], broken: set[str]):
        super().__init__(hits)
        self.broken = broken

    def download(self, url: str, dest: Path, quality: str = "best", progress=None) -> Path:
        if url in self.broken:
            self.downloads.append((url, quality))
            raise ProviderError(f"yt-dlp was blocked while fetching {url}.", "Set cookies.")
        return super().download(url, dest, quality, progress)


def test_spotify_falls_through_to_the_next_candidate_when_one_is_blocked(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    best = yt_intent(title="Night Drive", duration=240)
    second = yt_intent(platform_id="abc2", source_url="https://www.youtube.com/watch?v=abc2",
                       title="Night Drive", duration=241)
    fake = FlakyYtDlp([best, second], broken={best.source_url})
    got = spotify(fake).download(want, tmp_path / "track")
    assert got.name == "track.mp3"
    assert [url for url, _ in fake.downloads] == [best.source_url, second.source_url]


class TopicYtDlp(FlakyYtDlp):
    """The ordinary result is blocked; the artist's Topic upload is a second, fresh candidate."""

    def __init__(self, initial: list[TrackIntent], topic: list[TrackIntent]):
        super().__init__(initial, broken={initial[0].source_url})
        self.topic = topic
        self.cfg.sources = ["youtube"]

    def search(self, query: str, limit: int | None = None, source: str = "youtube") -> list[TrackIntent]:
        self.queries.append(query)
        return self.topic if query.endswith(" topic") else self.hits


def test_a_blocked_ordinary_search_gets_one_topic_fallback(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    initial = yt_intent(title="Night Drive", duration=240)
    topic = yt_intent(platform_id="abc2", source_url="https://www.youtube.com/watch?v=abc2",
                      title="Night Drive", duration=241)
    fake = TopicYtDlp([initial], [topic])
    got = spotify(fake).download(want, tmp_path / "track")
    assert got.name == "track.mp3"
    assert fake.queries == ["Artist One Night Drive", "night drive Artist One topic"]
    assert [url for url, _ in fake.downloads] == [initial.source_url, topic.source_url]


def test_spotify_says_so_when_every_candidate_is_blocked(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    hits = [yt_intent(title="Artist One - Night Drive", duration=240),
            yt_intent(platform_id="abc2", source_url="https://www.youtube.com/watch?v=abc2",
                      title="Artist One - Night Drive", duration=240)]
    with pytest.raises(ProviderError) as e:
        spotify(FlakyYtDlp(hits, broken={h.source_url for h in hits})).download(want, tmp_path / "track")
    assert "2 candidates" in str(e.value)


def test_actual_audio_length_is_checked_even_when_candidate_metadata_lies(tmp_path, monkeypatch):
    from types import SimpleNamespace

    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=131)
    wrong = yt_intent(title="Night Drive", duration=131)
    right = yt_intent(platform_id="abc2", source_url="https://www.youtube.com/watch?v=abc2",
                      title="Night Drive", duration=132)
    fake = FakeYtDlp([wrong, right])
    monkeypatch.setattr(FakeYtDlp, "_verify_duration", Downloader._verify_duration)
    lengths = iter([138.657959, 130.847347])
    monkeypatch.setattr("mixcrate.audio.probe", lambda path: SimpleNamespace(duration=next(lengths)))
    got = spotify(fake).download(want, tmp_path / "track")
    assert got.name == "track.mp3"
    assert [url for url, _ in fake.downloads] == [wrong.source_url, right.source_url]


def test_an_unverified_download_is_deleted_instead_of_saved(tmp_path, monkeypatch):
    from types import SimpleNamespace

    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=131)
    fake = FakeYtDlp([yt_intent(title="Night Drive", duration=131)])
    monkeypatch.setattr(FakeYtDlp, "_verify_duration", Downloader._verify_duration)
    monkeypatch.setattr("mixcrate.audio.probe", lambda path: SimpleNamespace(duration=138.657959))
    with pytest.raises(ProviderError, match="different recording or edit"):
        spotify(fake).download(want, tmp_path / "track")
    assert not (tmp_path / "track.mp3").exists()


class FakeYouTubeDL:
    def __init__(self, opts, sink, info=None):
        self.opts, self.sink, self.info = opts, sink, info or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        self.sink.append((url, self.opts))
        return self.info

    def download(self, urls):
        self.sink.append((urls, self.opts))
        return 0


def fake_ytdlp(info=None, sink=None):
    from types import SimpleNamespace

    sink = sink if sink is not None else []
    return SimpleNamespace(YoutubeDL=lambda opts: FakeYouTubeDL(opts, sink, info),
                           utils=SimpleNamespace(DownloadError=Exception)), sink


def test_search_stays_on_the_search_page_instead_of_opening_every_hit():
    info = {"entries": [{"id": "abc", "title": "Artist One - Night Drive", "duration": 241,
                         "uploader": "Artist One", "url": "https://www.youtube.com/watch?v=abc"},
                        {"id": None}]}
    module, sink = fake_ytdlp(info)
    d = Downloader(Download(enabled=True))
    d._module = module
    hits = d.search("Artist One Night Drive", 3)
    _, opts = sink[0]
    assert opts["extract_flat"] == "in_playlist"
    assert sink[0][0] == "ytsearch3:Artist One Night Drive"
    assert [(h.platform_id, h.duration, h.primary_artist, h.title) for h in hits] == [
        ("abc", 241, "Artist One", "Night Drive")]
    assert hits[0].source_url == "https://www.youtube.com/watch?v=abc"


def test_a_file_left_by_an_earlier_attempt_is_not_returned_as_this_one(tmp_path):
    module, _ = fake_ytdlp()
    d = Downloader(Download(enabled=True))
    d._module = module
    stale = tmp_path / "track.mp3"
    stale.write_bytes(b"ID3 from a previous run")
    with pytest.raises(ProviderError):
        d.download("https://www.youtube.com/watch?v=abc", tmp_path / "track")
    assert not stale.exists()


def test_spotify_refuses_a_match_below_the_threshold(tmp_path):
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    fake = FakeYtDlp([yt_intent(title="Unrelated Podcast Episode 400", primary_artist="Some Channel",
                                all_artists=["Some Channel"], duration=3600)])
    with pytest.raises(AcquisitionUnavailable) as e:
        spotify(fake).download(want, tmp_path / "track")
    assert "mixcrate search" in str(e.value)
    assert fake.downloads == []


def test_spotify_without_downloading_stays_metadata_only(tmp_path):
    p = spotify(None)
    want = TrackIntent(source_platform="spotify", platform_id="t1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"])
    assert not p.can_download(want)
    with pytest.raises(AcquisitionUnavailable) as e:
        p.download(want, tmp_path / "track")
    assert "download.enabled" in str(e.value)


def test_deezer_downloads_a_matching_recording_from_another_source(tmp_path):
    want = TrackIntent(source_platform="deezer", platform_id="d1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"], duration=240)
    fake = FakeYtDlp([yt_intent(title="Artist One - Night Drive", duration=241)])
    p = deezer(fake)
    assert p.can_download(want)
    assert p.download(want, tmp_path / "track").name == "track.mp3"
    assert fake.downloads == [("https://www.youtube.com/watch?v=abc", "best")]


def test_deezer_without_downloading_stays_metadata_only(tmp_path):
    p = deezer()
    want = TrackIntent(source_platform="deezer", platform_id="d1", title="Night Drive",
                       primary_artist="Artist One", all_artists=["Artist One"])
    assert not p.can_download(want)
    with pytest.raises(AcquisitionUnavailable) as e:
        p.download(want, tmp_path / "track")
    assert "download.enabled" in str(e.value)


def test_options_ask_for_mp3_and_carry_the_credentials(tmp_path):
    cfg = Download(enabled=True, cookies_file=Path("/tmp/cookies.txt"), proxy="http://proxy.test:8080",
                   mp3_bitrate="256k")
    opts = Downloader(cfg).options(tmp_path / "track")
    assert opts["format"] == "bestaudio/best"
    assert opts["cookiefile"] == "/tmp/cookies.txt"
    assert opts["proxy"] == "http://proxy.test:8080"
    assert opts["postprocessors"] == [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                       "preferredquality": "256"}]


def test_browser_cookies_are_passed_the_way_ytdlp_wants_them():
    opts = Downloader(Download(enabled=True, cookies_from_browser="firefox:work")).options()
    assert opts["cookiesfrombrowser"] == ("firefox", "work")
    assert opts["skip_download"] is True


def test_lossless_is_refused_before_reaching_ytdlp(tmp_path):
    fake = FakeYtDlp()
    with pytest.raises(AcquisitionUnavailable) as e:
        Downloader(Download(enabled=True)).download(SC_TRACK, tmp_path / "track", "lossless")
    assert "lossy" in str(e.value)
    assert fake.downloads == []


def test_a_blocked_youtube_request_tells_you_to_use_cookies(tmp_path):
    p = Downloader(Download(enabled=True))
    err = p._explain("ERROR: [youtube] abc: Sign in to confirm you're not a bot", "https://youtu.be/abc")
    assert isinstance(err, ProviderError)
    assert "cookies_from_browser" in str(err)


def test_missing_yt_dlp_is_named_as_a_missing_dependency(monkeypatch):
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    with pytest.raises(MissingDependency) as e:
        _ = Downloader(Download(enabled=True)).module
    assert "pip install yt-dlp" in str(e.value)


def test_app_wires_the_downloader_only_when_asked(cfg, web):
    from mixcrate.app import App

    off = App(cfg, transport=httpx.MockTransport(web))
    try:
        assert off.downloader is None
        assert not off.registry.for_url("https://www.youtube.com/watch?v=abc").can_download(yt_intent())
    finally:
        off.close()

    on = App(cfg, transport=httpx.MockTransport(web), download=True)
    try:
        assert isinstance(on.downloader, Downloader)
        assert set(on.downloader.native) == {"youtube", "soundcloud"}
        assert on.registry.for_url("https://www.youtube.com/watch?v=abc").can_download(yt_intent())
    finally:
        on.close()


def test_the_config_switches_the_downloader_on(cfg, web):
    from mixcrate.app import App

    cfg.download.enabled = True
    a = App(cfg, transport=httpx.MockTransport(web))
    try:
        assert a.downloader is not None
        assert a.downloader.threshold == cfg.match_threshold
    finally:
        a.close()


def test_download_credentials_are_shared_with_native_http(cfg, web, tmp_path):
    from mixcrate.app import App

    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    cfg.download.cookies_file = cookies
    cfg.download.proxy = "http://proxy.test:8080"
    a = App(cfg, transport=httpx.MockTransport(web), download=True)
    try:
        assert a.http.cfg.cookies_file == cookies
        assert a.http.cfg.proxy == "http://proxy.test:8080"
    finally:
        a.close()


def test_metadata_only_setlist_rows_can_be_downloaded(cfg, web):
    from mixcrate.app import App

    a = App(cfg, transport=httpx.MockTransport(web), download=True)
    try:
        row = TrackIntent(source_platform="setlist", title="Otherwise Unknown Recording",
                          primary_artist="Otherwise Unknown Artist", all_artists=["Otherwise Unknown Artist"])
        source = Resolved(kind="setlist", key="setlist:test", title="Test", intents=[row])
        assert a.registry.for_intent(row).can_download(row)
        assert a.pipeline.pull(source, dry_run=True).counts == {"would_download": 1}
    finally:
        a.close()


def test_browser_startup_enables_downloading(cfg, monkeypatch):
    import uvicorn
    from typer.testing import CliRunner

    from mixcrate.cli import cli

    seen = []
    monkeypatch.setattr("mixcrate.cli.load_config", lambda path: cfg)
    monkeypatch.setattr("mixcrate.cli.App", lambda config, download=None: seen.append((config, download)) or object())
    monkeypatch.setattr("mixcrate.web.create_app", lambda app, config_file: object())
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: None)
    result = CliRunner().invoke(cli, ["web"], catch_exceptions=False)
    assert result.exit_code == 0
    assert seen == [(cfg, True)]
