"""The ways a library can be split into folders: ready-made ones, and one of your own."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Naming
from .template import DEFAULT_FILE, DEFAULT_FOLDER, translate

LOOSE = "Singles"  # stands in for the playlist's name when a track came without one


@dataclass(frozen=True)
class Layout:
    id: str
    name: str
    about: str
    folder: str  # a template; empty or "." is the library folder itself
    file: str
    # Whether release folders also get a cover, lyrics, a playlist and JSON files. The others hold only audio.
    extras: bool = False
    per_track_folder: bool = False

    @property
    def grouped(self) -> bool:
        """Whether each playlist gets a folder, so a track in two playlists belongs in two places."""
        return "{playlist" in translate(self.folder)


SHORT = "{artist} - {title}.{ext}"
READY = {x.id: x for x in (
    Layout("playlist", "By playlist", "A folder for each playlist or album, with every track in it.", "{playlist}", SHORT),
    Layout("artist", "By artist", "Artist, then release, with covers and track numbers.",
           DEFAULT_FOLDER, DEFAULT_FILE, extras=True),
    Layout("genre", "By genre", "A folder for each genre.", "{genre}", SHORT),
    Layout("tempo", "By tempo", "Folders ten BPM wide. Names start with the BPM and key.",
           "{tempo} BPM", "<{bpm:03d} {camelot} - >" + SHORT),
    Layout("key", "By key", "A folder for each Camelot key. Names start with the BPM.",
           "{camelot}", "<{bpm:03d} - >" + SHORT),
    Layout("month", "By month added", "A new folder every month, for finding fresh tracks.", "{month}", SHORT),
    Layout("flat", "One folder", "Every track side by side.", ".", SHORT),
)}


def own(naming: Naming) -> Layout:
    """The layout written in the settings."""
    return Layout("custom", "Your own", "Folders and names put together from the pieces you choose.",
                  naming.folder, naming.file, naming.extras, naming.per_track_folder)


def chosen(name: str | None, naming: Naming) -> Layout:
    """The layout in use: the one picked, else templates written in the settings, else by playlist."""
    if name == "custom":
        return own(naming)
    if name:
        return READY[name]
    plain = (naming.folder, naming.file, naming.per_track_folder) == (DEFAULT_FOLDER, DEFAULT_FILE, False)
    return READY["playlist"] if plain else own(naming)
