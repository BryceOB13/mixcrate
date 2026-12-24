"""Output templates and cross-platform filename sanitizing."""
from __future__ import annotations

import re
import string
import unicodedata

from .errors import ConfigError

DEFAULT_FOLDER = "{primary_artist}/{release_type}/<{year} - >{album}"
DEFAULT_FILE = "<{disc:02d}-{track:02d} - >{artist} - {title}< [{quality}]>.{ext}"
FIELDS = {
    "primary_artist", "album_artist", "artist", "title", "album", "release_type", "year", "release_date",
    "disc", "track", "disc_number", "track_number", "quality", "ext", "isrc", "genre", "source", "id", "order",
}
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_BYTES = 120


def _translate(template: str) -> str:
    """Accept yt-dlp style %(name)s / %(name)02d fields."""
    return re.sub(r"%\((\w+)\)(0?\d*)([sd])",
                  lambda m: "{" + m[1] + (f":{m[2]}d" if m[3] == "d" else "") + "}", template)


def validate_template(template: str) -> str:
    t = _translate(template)
    try:
        names = {n for _, n, _, _ in string.Formatter().parse(t.replace("<", "").replace(">", "")) if n}
    except ValueError as e:
        raise ValueError(f"bad template: {e}") from e
    if unknown := names - FIELDS:
        raise ValueError(f"unknown template fields {sorted(unknown)}; available: {sorted(FIELDS)}")
    if t.startswith("/") or ".." in t.split("/"):
        raise ValueError("template must stay inside the library")
    return template


def sanitize(name: str, max_bytes: int = MAX_BYTES) -> str:
    name = unicodedata.normalize("NFC", str(name))
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r"[/\\|]", "-", name)
    name = re.sub(r'[<>:"?*]', "", name)
    name = re.sub(r"\s+", " ", name).strip()
    while len(name.encode()) > max_bytes:
        name = name[:-1]
    name = name.strip(" .")
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    return name or "_"


def render(template: str, values: dict) -> str:
    """Render to a relative path. <...> sections vanish if any field inside is empty."""
    template = _translate(template)
    clean = {k: sanitize(v) if isinstance(v, str) and v else v for k, v in values.items()}

    def section(m: re.Match) -> str:
        names = [n for _, n, _, _ in string.Formatter().parse(m[1]) if n]
        return m[1] if all(clean.get(n) not in (None, "") for n in names) else ""

    template = re.sub(r"<([^<>]*)>", section, template)
    out = []
    for text, name, spec, _ in string.Formatter().parse(template):
        out.append(text)
        if name:
            v = clean.get(name)
            if v in (None, ""):
                v, spec = ("00", "") if spec and spec.endswith("d") else ("Unknown", "")
            try:
                out.append(format(v, spec or ""))
            except (ValueError, TypeError) as e:
                raise ConfigError(f"Template field {{{name}:{spec}}} cannot format {v!r}") from e
    return "".join(out)
