"""Rekordbox XML export."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET

from . import __version__
from .models import LibraryTrack

KINDS = {"mp3": "MP3 File", "flac": "FLAC File", "wav": "WAV File", "aiff": "AIFF File", "aif": "AIFF File",
         "m4a": "M4A File"}


def rekordbox_xml(tracks: list[LibraryTrack], name: str) -> bytes:
    root = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(root, "PRODUCT", Name="MixCrate", Version=__version__, Company="")
    col = ET.SubElement(root, "COLLECTION", Entries=str(len(tracks)))
    for t in tracks:
        i, a, path = t.intent, t.analysis, Path(t.path)
        attrs = {"TrackID": str(t.id), "Name": i.title, "Artist": ", ".join(i.all_artists or [i.primary_artist]),
                 "Album": i.album or "", "Genre": i.genre or "", "Kind": KINDS.get(path.suffix[1:].lower(), "Unknown"),
                 "TotalTime": str(round(i.duration or 0)), "TrackNumber": str(i.track_number or 0),
                 "DiscNumber": str(i.disc_number or 0), "Year": i.year or "",
                 "Location": "file://localhost/" + quote(path.as_posix().lstrip("/"), safe="/:")}
        if a:
            attrs |= {"AverageBpm": f"{a.bpm:.2f}", "Tonality": a.camelot}
        el = ET.SubElement(col, "TRACK", attrs)
        if not a:
            continue
        if a.downbeats:
            ET.SubElement(el, "TEMPO", Inizio=f"{a.downbeats[0]:.3f}", Bpm=f"{a.bpm:.2f}", Metro="4/4", Battito="1")
        hot = [c for c in a.cues if c.type in {"mix_in", "drop", "mix_out"}][:8]
        for n, c in enumerate(hot):
            ET.SubElement(el, "POSITION_MARK", Name=c.label, Type="0", Start=f"{c.time:.3f}", Num=str(n))
        for c in (c for c in a.cues if c.type == "phrase"):
            ET.SubElement(el, "POSITION_MARK", Name=c.label, Type="0", Start=f"{c.time:.3f}", Num="-1")
    lists = ET.SubElement(root, "PLAYLISTS")
    top = ET.SubElement(lists, "NODE", Type="0", Name="ROOT", Count="1")
    node = ET.SubElement(top, "NODE", Name=name, Type="1", KeyType="0", Entries=str(len(tracks)))
    for t in tracks:
        ET.SubElement(node, "TRACK", Key=str(t.id))
    ET.indent(root)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)
