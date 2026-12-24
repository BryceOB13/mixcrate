"""Deep crawl: one page URL becomes a playlist of every audio file it links to."""
from __future__ import annotations

from collections import Counter
from urllib.parse import urlsplit

import httpx
import pytest

from mixcrate.config import Crawl, Network
from mixcrate.errors import UnsupportedURL
from mixcrate.http import Http
from mixcrate.providers import DirectProvider

SEED = "https://crate.test/"
HTML = "text/html"
FEED = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel><title>Podcast</title>
    <item><title>Episode One</title><enclosure url="https://crate.test/ep1.mp3" type="audio/mpeg"/></item>
    <item><title>Episode Two</title><media:content url="https://crate.test/ep2.flac"/></item>
  </channel>
</rss>"""
ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Atomcast</title>
  <entry><title>Episode Three</title><link rel="enclosure" href="https://crate.test/ep3.mp3"/></entry>
</feed>"""


def page(body: str, title: str = "") -> tuple[str, str]:
    return HTML, f"<html><head><title>{title}</title></head><body>{body}</body></html>"


class Site:
    """A small web site keyed by path that records what was requested."""

    def __init__(self, **pages: tuple[str, str]):
        self.pages, self.calls = pages, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, str(request.url)))
        if request.url.path not in self.pages:
            return httpx.Response(404)
        ctype, body = self.pages[request.url.path]
        return httpx.Response(200, content=body, headers={"content-type": ctype})

    @property
    def fetched(self) -> list[str]:
        return [urlsplit(u).path for m, u in self.calls if m == "GET"]

    def count(self, path: str) -> int:
        """Every request for that path, so an accidental HEAD on an audio link shows up too."""
        return Counter(urlsplit(u).path for _, u in self.calls)[path]

    def contacted(self, host: str) -> bool:
        return any(urlsplit(u).hostname == host for _, u in self.calls)


def provider(site: Site, **crawl) -> DirectProvider:
    http = Http(Network(requests_per_second=1e6, retries=2), httpx.MockTransport(site), sleep=lambda s: None)
    return DirectProvider(http, Crawl(**{"depth": 2, **crawl}))


def urls(resolved) -> list[str]:
    return [i.source_url for i in resolved.intents]


def test_crawl_is_breadth_first_and_survives_cycles():
    site = Site(**{
        "/": page('<a href="/a.mp3">a</a><a href="/page2">two</a>'
                  '<a href="https://other.test/x.mp3">out</a><a href="#frag">top</a>', "Crate"),
        "/page2": page('<a href="/b.flac">b</a><a href="/">home</a>'),
    })
    r = provider(site).resolve(SEED)
    assert r.kind == "playlist" and r.key == f"direct:crawl:{SEED}" and r.url == SEED
    assert r.title == "Crate"
    # An audio file a page links to counts wherever it is kept, and is not opened to find that out.
    assert urls(r) == [f"{SEED}a.mp3", "https://other.test/x.mp3", f"{SEED}b.flac"]
    assert [i.order for i in r.intents] == [1, 2, 3]
    assert site.fetched == ["/", "/page2"] and not site.contacted("other.test")
    assert site.count("/a.mp3") == 0 and site.count("/b.flac") == 0


def test_an_audio_link_seen_twice_becomes_one_intent():
    site = Site(**{"/": page('<a href="/a.mp3">a</a><a href="/page2">two</a>'),
                   "/page2": page('<a href="/b.flac">b</a><a href="/a.mp3">same</a>')})
    r = provider(site).resolve(SEED)
    assert urls(r) == [f"{SEED}a.mp3", f"{SEED}b.flac"]
    assert [i.order for i in r.intents] == [1, 2]


def test_seed_fragment_is_not_part_of_the_collection():
    r = provider(Site(**{"/": page('<a href="/a.mp3">a</a>')})).resolve(f"{SEED}#top")
    assert r.key == f"direct:crawl:{SEED}" and r.url == SEED


def test_depth_zero_reads_only_the_seed_page():
    site = Site(**{"/": page('<a href="/a.mp3">a</a><a href="/page2">two</a>'),
                   "/page2": page('<a href="/b.flac">b</a>')})
    r = provider(site, depth=0).resolve(SEED)
    assert urls(r) == [f"{SEED}a.mp3"]
    assert site.fetched == ["/"] and site.count("/page2") == 0


def test_max_pages_stops_the_crawl():
    site = Site(**{"/": page('<a href="/a.mp3">a</a><a href="/page2">two</a>'),
                   "/page2": page('<a href="/b.flac">b</a>')})
    r = provider(site, max_pages=1).resolve(SEED)
    assert urls(r) == [f"{SEED}a.mp3"]
    assert site.fetched == ["/"]


def test_other_hosts_are_only_followed_with_any_host():
    site = Site(**{"/": page('<a href="/a.mp3">a</a><a href="https://other.test/lib">out</a>'),
                   "/lib": page('<a href="/x.mp3">x</a>')})
    assert urls(provider(site).resolve(SEED)) == [f"{SEED}a.mp3"]
    assert site.count("/lib") == 0
    assert urls(provider(site, same_host=False).resolve(SEED)) == [f"{SEED}a.mp3", "https://other.test/x.mp3"]
    assert site.count("/lib") == 1


def test_include_and_exclude_filter_every_link():
    site = Site(**{"/": page('<a href="/a.mp3">a</a><a href="/b.flac">b</a><a href="/page2">two</a>'),
                   "/page2": page('<a href="/c.mp3">c</a>')})
    assert urls(provider(site, exclude=[r"\.flac$"]).resolve(SEED)) == [f"{SEED}a.mp3", f"{SEED}c.mp3"]
    site = Site(**{"/": page('<a href="/a.mp3">a</a><a href="/b.flac">b</a><a href="/page2">two</a>'),
                   "/page2": page('<a href="/c.mp3">c</a>')})
    assert urls(provider(site, include=[r"\.mp3$"]).resolve(SEED)) == [f"{SEED}a.mp3"]
    assert site.count("/page2") == 0


def test_page_without_audio_is_unsupported():
    site = Site(**{"/": page('<a href="/page2">two</a>'), "/page2": page("<p>no audio here</p>")})
    with pytest.raises(UnsupportedURL, match="No downloadable audio files found at"):
        provider(site).resolve(SEED)


def test_feeds_reached_by_the_crawl_contribute_enclosures():
    site = Site(**{"/": page('<a href="/feed.xml">rss</a><a href="/atom.xml">atom</a><a href="/a.mp3">a</a>'),
                   "/feed.xml": ("application/rss+xml", FEED),
                   "/atom.xml": ("application/atom+xml", ATOM)})
    r = provider(site, depth=2).resolve(SEED)
    assert urls(r) == [f"{SEED}a.mp3", f"{SEED}ep1.mp3", f"{SEED}ep2.flac", f"{SEED}ep3.mp3"]
    assert [i.order for i in r.intents] == [1, 2, 3, 4]


def test_feed_autodiscovery_and_next_links_are_followed():
    head = ('<html><head><title>First</title><link rel="alternate" type="application/rss+xml" href="/feed.xml">'
            '<link rel="next" href="/page2"></head><body><a href="/a.mp3">a</a></body></html>')
    site = Site(**{"/": (HTML, head), "/feed.xml": ("application/rss+xml", FEED),
                   "/page2": page('<a href="/b.flac">b</a>')})
    assert urls(provider(site, depth=2).resolve(SEED)) == [f"{SEED}a.mp3", f"{SEED}ep1.mp3", f"{SEED}ep2.flac",
                                                           f"{SEED}b.flac"]


def test_blocked_hosts_are_never_fetched():
    site = Site(**{"/": page('<a href="https://www.youtube.com/watch?v=x">yt</a>'
                             '<a href="https://open.spotify.com/track/abc">sp</a><a href="/a.mp3">a</a>')})
    r = provider(site, same_host=False).resolve(SEED)
    assert urls(r) == [f"{SEED}a.mp3"]
    assert not site.contacted("www.youtube.com") and not site.contacted("open.spotify.com")


def test_direct_links_and_seed_feeds_still_resolve_as_before():
    site = Site(**{"/song.mp3": ("audio/mpeg", b"\xff\xfb\x00"), "/feed.xml": ("application/rss+xml", FEED)})
    single = provider(site).resolve(f"{SEED}song.mp3")
    assert single.kind == "track" and single.intents[0].order == 1 and site.calls == []
    feed = provider(site).resolve(f"{SEED}feed.xml")
    assert (feed.kind, feed.title) == ("playlist", "Podcast")
    assert urls(feed) == [f"{SEED}ep1.mp3", f"{SEED}ep2.flac"]
