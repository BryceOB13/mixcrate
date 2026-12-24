"""Read the JSON each service already ships inside its own public pages.

Spotify, SoundCloud and YouTube all render their catalogue server-side for
logged-out visitors, which means the same metadata the Web APIs sell is
available for the price of one page fetch. Nothing here needs an account, a
token or a registered application.
"""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from typing import Any

from ..errors import ProviderError

NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
# open.spotify.com pages outside /embed carry their data as base64 JSON in this tag.
SP_STATE = re.compile(r'<script id="initialState" type="text/plain">(.*?)</script>', re.S)
SC_HYDRATION = re.compile(r"window\.__sc_hydration\s*=\s*(\[.*?\]);\s*</script>", re.S)
# These two only find where the object starts; _object() then reads exactly one JSON value from there.
YT_INITIAL_DATA = re.compile(r"ytInitialData\s*=\s*(?=\{)")
YT_PLAYER = re.compile(r"ytInitialPlayerResponse\s*=\s*(?=\{)")
YT_CLIENT_VERSION = re.compile(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([^"]+)"')
YT_LANGUAGE = re.compile(r'"HL"\s*:\s*"([^"]+)"')
YT_NEXT = {"continuationItemRenderer", "continuationItemViewModel"}
# What a row of a playlist, a channel grid or a list of albums is wrapped in.
YT_ROWS = {"lockupViewModel", "playlistVideoRenderer", "videoRenderer", "playlistRenderer",
           "gridPlaylistRenderer", "richItemRenderer"}
YT_ALBUM = "OLAK5uy_"  # how the id of an album playlist starts


def _blob(pattern: re.Pattern, html: str, what: str):
    m = pattern.search(html)
    if not m:
        raise ProviderError(f"That page no longer carries its {what} payload.",
                            "The site changed its markup. Retry, and report it if it keeps happening.")
    try:
        return json.loads(m[1])
    except ValueError as e:
        raise ProviderError(f"The {what} payload on that page is not valid JSON.") from e


def walk(obj: Any, key: str) -> Iterator[Any]:
    """Every value stored under `key`, wherever the page nested it."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            else:
                yield from walk(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v, key)


def clock(text: str) -> float | None:
    """'3:55' or '1:02:03' -> seconds."""
    try:
        total = 0.0
        for part in str(text).strip().split(":"):
            total = total * 60 + float(part)
        return total or None
    except ValueError:
        return None


def _text(node: Any) -> str:
    """A YouTube label is either a plain string or a run list."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if isinstance(node.get("content"), str):
            return node["content"]
        if isinstance(node.get("simpleText"), str):
            return node["simpleText"]
        runs = node.get("runs")
        if isinstance(runs, list):
            return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict))
    return ""


def _size(node: dict) -> int:
    """Pixel area of an image. Spotify names the sides maxWidth and maxHeight, YouTube width and height."""
    return ((node.get("maxWidth") or node.get("width") or 0)
            * (node.get("maxHeight") or node.get("height") or 0))


def _widest(images: list) -> str | None:
    usable = [i for i in images if isinstance(i, dict) and i.get("url")]
    return max(usable, key=_size)["url"] if usable else None


def _listed(tree: dict, key: str) -> list[dict]:
    """Flatten the lists of objects YouTube stores under a renderer key."""
    out: list[dict] = []
    for value in walk(tree, key):
        out += [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []
    return out


def _badge_text(node: dict) -> str:
    for badge in _listed(node, "badges"):
        text = ((badge.get("thumbnailBadgeViewModel") or {}).get("text"))
        if clock(text or ""):
            return text
    return ""


def _author(rows: list) -> str:
    """The channel name, which is the one metadata part that is neither a count nor an icon."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        for part in row.get("metadataParts") or []:
            text = _text((part or {}).get("text"))
            if text and "leadingIcon" not in part and "accessibilityLabel" not in part:
                return text
    return ""


def spotify_embed(html: str) -> tuple[dict, dict]:
    """(entity, session) from an open.spotify.com/embed page."""
    state = (_blob(NEXT_DATA, html, "__NEXT_DATA__").get("props", {}).get("pageProps", {}).get("state") or {})
    entity = (state.get("data") or {}).get("entity")
    if not isinstance(entity, dict):
        raise ProviderError("That Spotify embed page carried no entity.",
                            "Check the link; private items have no public embed.")
    return entity, (state.get("settings") or {}).get("session") or {}


def spotify_images(entity: dict) -> list[dict]:
    return list((entity.get("visualIdentity") or {}).get("image") or [])


def spotify_artwork(entity: dict) -> str | None:
    return _widest(spotify_images(entity))


def spotify_field(node: Any, *path: str) -> Any:
    """node[a][b]..., or None as soon as a level is missing. These page payloads change shape unannounced."""
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node


def spotify_rows(node: Any, *path: str) -> list:
    rows = spotify_field(node, *path)
    return rows if isinstance(rows, list) else []


def spotify_page(html: str, uri: str) -> dict:
    """What an open.spotify.com page says about the item it shows, or {} when it does not say."""
    m = SP_STATE.search(html)
    try:
        state = json.loads(base64.b64decode(m[1])) if m else None
    except ValueError:
        return {}
    entity = spotify_field(state, "entities", "items", uri)
    return entity if isinstance(entity, dict) else {}


def spotify_meta(html: str, name: str) -> str | None:
    """The content of one <meta name="music:..."> tag of an open.spotify.com page."""
    m = re.search(rf'<meta name="{re.escape(name)}" content="([^"]*)"', html)
    return m[1] if m else None


def spotify_date(node: Any) -> str | None:
    """{'year': 2012, 'month': 1, 'day': 30} -> '2012-01-30'. A date known only to the year stays a year."""
    parts: list[str] = []
    for key, width in (("year", 4), ("month", 2), ("day", 2)):
        value = spotify_field(node, key)
        if not isinstance(value, int) or value < 1:
            break
        parts.append(f"{value:0{width}d}")
    return "-".join(parts) or None


def spotify_album(html: str, uri: str) -> dict:
    """Release date, release type and {track uri: (disc, track)} from a public album page."""
    album = spotify_page(html, uri)
    numbers: dict[str, tuple[int, int]] = {}
    for row in spotify_rows(album, "tracksV2", "items"):
        track, number = spotify_field(row, "track", "uri"), spotify_field(row, "track", "trackNumber")
        if isinstance(track, str) and isinstance(number, int) and number > 0:
            disc = spotify_field(row, "track", "discNumber")
            numbers[track] = (disc if isinstance(disc, int) and disc > 0 else 1, number)
    date, kind = spotify_meta(html, "music:release_date") or "", album.get("type")
    if not re.fullmatch(r"\d{4}(-\d\d){0,2}", date):
        date = spotify_date(album.get("date"))
    return {"date": date, "type": kind if isinstance(kind, str) else None, "numbers": numbers}


def spotify_playlist(html: str, uri: str) -> dict:
    """A playlist's real size and {track uri: cover} for the rows its public page inlines."""
    playlist = spotify_page(html, uri)
    count = spotify_meta(html, "music:song_count") or ""
    total = int(count) if count.isdecimal() else spotify_field(playlist, "content", "totalCount")
    covers: dict[str, str] = {}
    for row in spotify_rows(playlist, "content", "items"):
        track = spotify_field(row, "itemV3", "data", "uri")
        square = spotify_field(row, "itemV3", "data", "visualIdentityTrait", "squareCoverImage")
        cover = _widest(spotify_rows(square, "image", "data", "sources"))
        if isinstance(track, str) and isinstance(cover, str):
            covers[track] = cover
    return {"total": total if isinstance(total, int) else None, "covers": covers}


def spotify_releases(html: str, uri: str) -> list[dict]:
    """An artist's own releases as the public artist page lists them: popular ones, then each kind."""
    listed = spotify_field(spotify_page(html, uri), "discography")
    rows = [*spotify_rows(listed, "popularReleasesAlbums", "items")]
    for group in ("albums", "singles", "compilations"):
        for row in spotify_rows(listed, group, "items"):
            rows += spotify_rows(row, "releases", "items")[:1]
    found: dict[str, dict] = {}
    for row in rows:
        ref, name, kind = (spotify_field(row, key) for key in ("uri", "name", "type"))
        if isinstance(ref, str) and re.fullmatch(r"spotify:album:[A-Za-z0-9]+", ref):
            found.setdefault(ref, {"id": ref.rsplit(":", 1)[-1],
                                   "name": name if isinstance(name, str) else "",
                                   "type": kind if isinstance(kind, str) else None,
                                   "date": spotify_date(spotify_field(row, "date"))})
    return list(found.values())


def soundcloud_hydration(html: str) -> dict[str, Any]:
    """hydratable -> payload, for the entries SoundCloud renders server-side."""
    out: dict[str, Any] = {}
    for entry in _blob(SC_HYDRATION, html, "__sc_hydration"):
        if isinstance(entry, dict) and entry.get("hydratable"):
            out[entry["hydratable"]] = entry.get("data")
    return out


def soundcloud_client(html: str) -> str | None:
    """The web player's own API client id, which every public page embeds."""
    client = soundcloud_hydration(html).get("apiClient")
    return (client or {}).get("id") if isinstance(client, dict) else None


def _object(pattern: re.Pattern, html: str, what: str) -> dict:
    """The JSON object that starts where `pattern` ends.

    One value is parsed and whatever follows it is ignored, so a '};' inside a title stays in the title.
    """
    m = pattern.search(html)
    if not m:
        raise ProviderError(f"That page no longer carries its {what} payload.",
                            "The site changed its markup. Retry, and report it if it keeps happening.")
    try:
        return json.JSONDecoder().raw_decode(html, m.end())[0]
    except ValueError as e:
        raise ProviderError(f"The {what} payload on that page is not valid JSON.") from e


def youtube_player(html: str) -> dict:
    return _object(YT_PLAYER, html, "ytInitialPlayerResponse")


def youtube_initial_data(html: str) -> dict:
    return _object(YT_INITIAL_DATA, html, "ytInitialData")


def youtube_entries(tree: dict) -> list[dict]:
    """Video stubs from a playlist, channel or search page, oldest markup or newest."""
    out: list[dict] = []
    for v in walk(tree, "playlistVideoRenderer"):
        out.append({"id": v.get("videoId"), "title": _text(v.get("title")),
                    "author": _text(v.get("ownerText") or v.get("shortBylineText")),
                    "duration": clock(_text(v.get("lengthText"))),
                    "thumbnail": _widest((v.get("thumbnail") or {}).get("thumbnails") or [])})
    for v in walk(tree, "videoRenderer"):
        thumbs = [t for t in ((v.get("thumbnail") or {}).get("thumbnails") or []) if isinstance(t, dict)]
        out.append({"id": v.get("videoId"), "title": _text(v.get("title")),
                    "author": _text(v.get("ownerText") or v.get("shortBylineText")),
                    "duration": clock(_text(v.get("lengthText"))),
                    "thumbnail": max(thumbs, key=_size)["url"] if thumbs else None})
    for v in walk(tree, "lockupViewModel"):
        if not _is_video(v):  # albums, playlists and podcasts come in the same wrapper
            continue
        meta = ((v.get("metadata") or {}).get("lockupMetadataViewModel") or {})
        rows = (((meta.get("metadata") or {}).get("contentMetadataViewModel") or {}).get("metadataRows") or [])
        out.append({"id": v.get("contentId"), "title": _text(meta.get("title")),
                    "author": _author(rows),
                    "duration": clock(_badge_text(v.get("contentImage") or {})),
                    "thumbnail": _widest(_listed(v.get("contentImage") or {}, "sources"))})
    seen: dict[str, dict] = {}
    for e in out:
        if e["id"] and e["title"] and e["id"] not in seen:
            seen[e["id"]] = e
    return list(seen.values())


def _is_video(lockup: dict) -> bool:
    """A lockup is a video when it says so, or when its id is as long as a video id."""
    return (lockup.get("contentType") == "LOCKUP_CONTENT_TYPE_VIDEO"
            or len(str(lockup.get("contentId") or "")) == 11)


def _nodes(tree: Any, key: str) -> Iterator[dict]:
    """walk(), for keys that hold objects. Anything else stored under the key is skipped."""
    return (v for v in walk(tree, key) if isinstance(v, dict))


def youtube_albums(tree: dict) -> list[dict]:
    """Album playlists on a channel page: its Releases grid, or the album shelf of an auto-generated
    artist channel and the full list behind that shelf. Each is {"id": playlist id, "title": album name}."""
    out = [{"id": v.get("playlistId"), "title": _text(v.get("title"))}
           for key in ("playlistRenderer", "gridPlaylistRenderer") for v in _nodes(tree, key)]
    for v in _nodes(tree, "lockupViewModel"):
        meta = ((v.get("metadata") or {}).get("lockupMetadataViewModel") or {})
        out.append({"id": v.get("contentId"), "title": _text(meta.get("title"))})
    seen: dict[str, dict] = {}
    for a in out:  # the same wrappers hold ordinary playlists too, and only the id tells them apart
        if isinstance(a["id"], str) and a["id"].startswith(YT_ALBUM) and a["id"] not in seen:
            seen[a["id"]] = a
    return list(seen.values())


def youtube_shelves(tree: dict) -> list[str]:
    """Tokens that list an album shelf in full. A shelf shows the first few albums on the page and
    keeps the whole list behind its title."""
    tokens = [_browse_token(shelf.get("endpoint")) for shelf in _nodes(tree, "shelfRenderer")
              if youtube_albums(shelf)]
    return [t for t in tokens if t]


def youtube_client(html: str) -> dict | None:
    """How the page's own script describes itself when it asks YouTube for more of a list."""
    version = YT_CLIENT_VERSION.search(html)
    if not version:
        return None
    language = YT_LANGUAGE.search(html)
    return {"clientName": "WEB", "clientVersion": version[1], "hl": language[1] if language else "en"}


def youtube_total(tree: dict) -> int | None:
    """How many videos a playlist page says the playlist holds."""
    for key in ("playlistHeaderRenderer", "playlistSidebarPrimaryInfoRenderer"):
        for node in _nodes(tree, key):
            stats = node.get("stats")
            digits = re.sub(r"\D", "", _text(stats[0])) if isinstance(stats, list) and stats else ""
            if digits:
                return int(digits)
    return None


def youtube_tab(tree: dict) -> str | None:
    """The channel tab a page is showing, named as in its own link: 'videos', 'streams', 'featured'."""
    for tab in _nodes(tree, "tabRenderer"):
        if tab.get("selected"):
            url = next((u for u in walk(tab.get("endpoint"), "url") if isinstance(u, str)), "")
            path = re.split(r"[?#]", url, maxsplit=1)[0]  # a view or a sort can follow the tab's name
            return path.rstrip("/").rsplit("/", 1)[-1] or None
    return None


def _lists(obj: Any) -> Iterator[list]:
    """Every list in the page data, outer ones first."""
    if isinstance(obj, list):
        yield obj
    for v in obj.values() if isinstance(obj, dict) else obj if isinstance(obj, list) else ():
        yield from _lists(v)


def _browse_token(node: Any) -> str | None:
    """The token inside a continuation item. Newer markup wraps the command in one more command."""
    for command in _nodes(node, "continuationCommand"):
        if isinstance(command.get("token"), str):
            return command["token"]
        if deeper := _browse_token(command):
            return deeper
    return None


def youtube_continuation(tree: Any) -> str | None:
    """The token that asks for the next page of the list the rows are in.

    A page holds other tokens too (sort chips, side panels, further sections) and each of those leads
    somewhere else, so a continuation item counts only when it sits in the same list as the rows.
    """
    for items in _lists(tree):
        nodes = [i for i in items if isinstance(i, dict)]
        if any(YT_ROWS & i.keys() for i in nodes):
            for item in nodes:
                if YT_NEXT & item.keys() and (token := _browse_token(item)):
                    return token
    return None
