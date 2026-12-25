from __future__ import annotations

from pydantic import BaseModel, Field


class TrackIntent(BaseModel):
    """What we want, independent of whether we have audio for it."""

    source_platform: str
    source_url: str = ""
    platform_id: str = ""
    title: str
    primary_artist: str
    all_artists: list[str] = Field(default_factory=list)
    album: str | None = None
    album_artist: str | None = None
    release_type: str = "single"  # album | ep | single | compilation
    release_date: str | None = None
    disc_number: int | None = None
    track_number: int | None = None
    duration: float | None = None  # seconds
    isrc: str | None = None
    artwork_url: str | None = None
    explicit: bool | None = None
    order: int | None = None
    genre: str | None = None
    download_url: str | None = None
    purchase_url: str | None = None
    preview_only: bool = False
    tags: list[str] = Field(default_factory=list)
    # Fields filled in from a file name or a link rather than read from the source.
    # The file's own tags replace them once it is downloaded. Left out of anything saved.
    guessed: list[str] = Field(default_factory=list, exclude=True)

    @property
    def key(self) -> str:
        return f"{self.source_platform}:{self.platform_id or self.source_url or self.label.lower()}"

    @property
    def label(self) -> str:
        return f"{self.primary_artist} - {self.title}"

    @property
    def year(self) -> str | None:
        return self.release_date[:4] if self.release_date else None


class Resolved(BaseModel):
    kind: str  # track | album | playlist | artist | user | search | setlist
    key: str
    title: str
    url: str = ""
    intents: list[TrackIntent] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # The source could only be read in part, so a track missing from `intents` may still be in it.
    partial: bool = False


class Format(BaseModel):
    url: str
    ext: str
    codec: str = ""
    bitrate: int | None = None  # kbps
    size: int | None = None
    lossless: bool = False


class Segment(BaseModel):
    start: float
    end: float
    label: str
    energy: float


class CuePoint(BaseModel):
    time: float
    type: str  # first_beat | first_downbeat | phrase | drop | mix_in | mix_out
    label: str


class Analysis(BaseModel):
    version: int = 1
    content_hash: str = ""
    backend: str = "builtin"
    duration: float
    bpm: float
    bpm_confidence: float
    beats: list[float]
    downbeats: list[float]
    key: str
    camelot: str
    open_key: str
    key_confidence: float
    energy: float  # 0-1
    danceability: float
    valence: float
    vocal_presence: float
    lufs: float | None = None
    loudness_range: float | None = None
    true_peak: float | None = None
    dynamic_range: float  # crest factor, dB
    intro_end: float
    outro_start: float
    segments: list[Segment]
    cues: list[CuePoint]
    genre_tags: list[str] = Field(default_factory=list)
    heuristic_fields: list[str] = Field(
        default_factory=lambda: ["energy", "danceability", "valence", "vocal_presence"]
    )


class Origin(BaseModel):
    """How, when and where a track arrived."""
    added: str = ""  # UTC, ISO 8601
    how: str = ""  # downloaded | imported | indexed
    source: str = ""  # the provider that named the track
    link: str = ""
    list: str = ""  # the playlist or album it first came with
    list_link: str = ""
    original: str = ""  # the file it was copied from
    wanted: float | None = None  # the length the source gave, in seconds, to hold against the file


class LibraryTrack(BaseModel):
    id: int
    path: str
    intent: TrackIntent
    analysis: Analysis | None = None
    origin: Origin | None = None
    quality: str = ""


class Event(BaseModel):
    """Progress event emitted by the pipeline."""

    kind: str  # start | progress | done
    key: str
    label: str
    status: str = ""
    detail: str = ""
    done: int = 0
    total: int | None = None
