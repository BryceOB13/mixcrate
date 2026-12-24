"""Read the JSON each service already ships inside its own public pages.

Spotify, SoundCloud and YouTube all render their catalogue server-side for
logged-out visitors, which means the same metadata the Web APIs sell is
available for the price of one page fetch. Nothing here needs an account, a
token or a registered application.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from ..errors import ProviderError

NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
SC_HYDRATION = re.compile(r"window\.__sc_hydration\s*=\s*(\[.*?\]);\s*</script>", re.S)
YT_INITIAL_DATA = re.compile(r"ytInitialData\s*=\s*(\{.+?\});\s*(?:var |</script>)", re.S)
YT_PLAYER = re.compile(r"ytInitialPlayerResponse\s*=\s*(\{.+?\});\s*(?:var |</script>)", re.S)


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
    return (node.get("maxWidth") or 0) * (node.get("maxHeight") or 0)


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


def youtube_player(html: str) -> dict:
    return _blob(YT_PLAYER, html, "ytInitialPlayerResponse")


def youtube_initial_data(html: str) -> dict:
    return _blob(YT_INITIAL_DATA, html, "ytInitialData")


def youtube_entries(tree: dict) -> list[dict]:
    """Video stubs from a playlist, channel or search page, oldest markup or newest."""
    out: list[dict] = []
    for v in walk(tree, "playlistVideoRenderer"):
        out.append({"id": v.get("videoId"), "title": _text(v.get("title")),
                    "author": _text(v.get("ownerText") or v.get("shortBylineText")),
                    "duration": clock(_text(v.get("lengthText"))), "thumbnail": None})
    for v in walk(tree, "videoRenderer"):
        thumbs = [t for t in ((v.get("thumbnail") or {}).get("thumbnails") or []) if isinstance(t, dict)]
        out.append({"id": v.get("videoId"), "title": _text(v.get("title")),
                    "author": _text(v.get("ownerText") or v.get("shortBylineText")),
                    "duration": clock(_text(v.get("lengthText"))),
                    "thumbnail": max(thumbs, key=_size)["url"] if thumbs else None})
    for v in walk(tree, "lockupViewModel"):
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
