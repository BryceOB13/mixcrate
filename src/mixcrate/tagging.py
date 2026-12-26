"""Read and write tags for MP3, WAV, AIFF, FLAC, Ogg, Opus and MP4."""
from __future__ import annotations

import base64
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TBPM, TCON, TDRC, TIT2, TALB, TKEY, TPE1, TPE2, TPOS, TRCK, TSRC, TXXX, USLT
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from .models import Analysis, Origin, TrackIntent

_MP4 = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "albumartist": "aART", "date": "\xa9day",
        "genre": "\xa9gen", "lyrics": "\xa9lyr"}
_ID3 = {"title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2, "date": TDRC, "genre": TCON, "isrc": TSRC,
        "bpm": TBPM, "initialkey": TKEY}


def _open(path: Path):
    try:
        return mutagen.File(path)
    except Exception:  # mutagen's own errors, and the stray ones a badly damaged file brings out of it
        return None


def _num(v) -> int | None:
    head = str(v or "").split("/")[0].strip()
    return int(head) if head.isdigit() and int(head) else None


def read_tags(path: Path) -> dict:
    f = _open(path)
    out: dict = {"duration": getattr(getattr(f, "info", None), "length", None)}
    if f is None or not f.tags:
        return out
    t = f.tags
    if isinstance(f, MP4):
        for k, atom in _MP4.items():
            if t.get(atom):
                out[k] = str(t[atom][0])
        out["track"] = _num((t.get("trkn") or [(0,)])[0][0])
        out["disc"] = _num((t.get("disk") or [(0,)])[0][0])
        if isrc := t.get("----:com.apple.iTunes:ISRC"):
            out["isrc"] = bytes(isrc[0]).decode(errors="replace")
    elif isinstance(t, ID3):
        for k, frame in _ID3.items():
            if (fr := t.get(frame.__name__)) and fr.text:
                out[k] = str(fr.text[0])
        out["track"], out["disc"] = _num(t.get("TRCK")), _num(t.get("TPOS"))
        if lyr := t.getall("USLT"):
            out["lyrics"] = lyr[0].text
    else:
        for k in ("title", "artist", "album", "albumartist", "date", "genre", "isrc", "lyrics", "bpm", "initialkey"):
            if t.get(k):
                out[k] = str(t[k][0])
        out["track"] = _num((t.get("tracknumber") or [None])[0])
        out["disc"] = _num((t.get("discnumber") or [None])[0])
    return {k: v for k, v in out.items() if v not in (None, "")}


def read_art(path: Path) -> bytes | None:
    f = _open(path)
    if f is None or not f.tags:
        return None
    if isinstance(f, MP4):
        return bytes(f.tags["covr"][0]) if f.tags.get("covr") else None
    if isinstance(f.tags, ID3):
        pics = f.tags.getall("APIC")
        return pics[0].data if pics else None
    if isinstance(f, FLAC):
        return f.pictures[0].data if f.pictures else None
    if raw := f.tags.get("metadata_block_picture"):
        return Picture(base64.b64decode(raw[0])).data
    return None


def write_tags(path: Path, intent: TrackIntent, analysis: Analysis | None = None, art: bytes | None = None,
               lyrics: str | None = None, origin: Origin | None = None) -> bool:
    """Set known fields. Tags we have no value for are left as they were.

    False means the tags were not written: the file could not be opened for tagging, or it is a kind
    of file that cannot take tags. The caller still has the audio.
    """
    f = _open(path)
    if f is None:
        return False
    try:
        if f.tags is None:
            f.add_tags()
        _set(f, intent, analysis, art, lyrics)
        if origin:
            _set_origin(f, origin)
        f.save()
    except (mutagen.MutagenError, NotImplementedError):
        return False
    return True


def _set_origin(f, origin: Origin) -> None:
    """Where the track came from travels inside the file, in fields that other programs leave alone."""
    for name, value in (("SOURCE", origin.link or origin.source), ("ADDED", origin.added), ("CAME_WITH", origin.list)):
        name = f"MIXCRATE_{name}"
        if not value:
            continue
        if isinstance(f, MP4):
            f.tags[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(value.encode())]
        elif isinstance(f.tags, ID3):
            f.tags.setall(f"TXXX:{name}", [TXXX(encoding=3, desc=name, text=[value])])
        else:
            f.tags[name] = [value]


def _set(f, intent: TrackIntent, analysis: Analysis | None, art: bytes | None, lyrics: str | None) -> None:
    """Put the values into the opened file's tags. Saving is left to the caller."""
    v = {"title": intent.title, "artist": ", ".join(intent.all_artists or [intent.primary_artist]),
         "album": intent.album, "albumartist": intent.album_artist or intent.primary_artist,
         "date": intent.release_date, "genre": intent.genre, "isrc": intent.isrc, "lyrics": lyrics}
    if analysis:
        v |= {"bpm": f"{analysis.bpm:.2f}", "initialkey": analysis.camelot}
    v = {k: x for k, x in v.items() if x}
    t = f.tags
    if isinstance(f, MP4):
        for k, atom in _MP4.items():
            if k in v:
                t[atom] = [v[k]]
        if intent.track_number:
            t["trkn"] = [(intent.track_number, 0)]
        if intent.disc_number:
            t["disk"] = [(intent.disc_number, 0)]
        if "isrc" in v:
            t["----:com.apple.iTunes:ISRC"] = [MP4FreeForm(v["isrc"].encode())]
        if analysis:
            t["tmpo"] = [round(analysis.bpm)]
            t["----:com.apple.iTunes:initialkey"] = [MP4FreeForm(v["initialkey"].encode())]
        if art:
            t["covr"] = [MP4Cover(art, MP4Cover.FORMAT_JPEG)]
    elif isinstance(t, ID3):
        for k, frame in _ID3.items():
            if k in v:
                t.setall(frame.__name__, [frame(encoding=3, text=[v[k]])])
        if intent.track_number:
            t.setall("TRCK", [TRCK(encoding=3, text=[str(intent.track_number)])])
        if intent.disc_number:
            t.setall("TPOS", [TPOS(encoding=3, text=[str(intent.disc_number)])])
        if lyrics:
            t.setall("USLT", [USLT(encoding=3, lang="und", desc="", text=lyrics)])
        if art:
            t.setall("APIC", [APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=art)])
    else:
        for k, x in v.items():
            t[k] = [x]
        if intent.track_number:
            t["tracknumber"] = [str(intent.track_number)]
        if intent.disc_number:
            t["discnumber"] = [str(intent.disc_number)]
        if art:
            pic = Picture()
            pic.data, pic.type, pic.mime = art, 3, "image/jpeg"
            if isinstance(f, FLAC):
                f.clear_pictures()
                f.add_picture(pic)
            else:
                t["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
