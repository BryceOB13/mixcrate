from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .errors import ConfigError
from .template import DEFAULT_FILE, DEFAULT_FOLDER, validate_template

SEARCH_PATHS = [Path("mixcrate.yaml"), Path("~/.config/mixcrate/config.yaml")]
ENV_KEYS = {
    "MIXCRATE_SPOTIFY_CLIENT_ID": ("spotify", "client_id"),
    "MIXCRATE_SPOTIFY_CLIENT_SECRET": ("spotify", "client_secret"),
    "MIXCRATE_SPOTIFY_ACCESS_TOKEN": ("spotify", "access_token"),
    "MIXCRATE_SOUNDCLOUD_CLIENT_ID": ("soundcloud", "client_id"),
    "MIXCRATE_SOUNDCLOUD_CLIENT_SECRET": ("soundcloud", "client_secret"),
    "MIXCRATE_SOUNDCLOUD_ACCESS_TOKEN": ("soundcloud", "access_token"),
    "MIXCRATE_YOUTUBE_API_KEY": ("youtube", "api_key"),
    "MIXCRATE_PLANNER_URL": ("planner", "base_url"),
    "MIXCRATE_PLANNER_MODEL": ("planner", "model"),
    "MIXCRATE_PLANNER_API_KEY": ("planner", "api_key"),
    "MIXCRATE_LIBRARY": ("library_path",),
    "MIXCRATE_LAYOUT": ("layout",),
    "MIXCRATE_PROXY": ("network", "proxy"),
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OAuthCredentials(Strict):
    client_id: str | None = Field(default=None, repr=False)
    client_secret: str | None = Field(default=None, repr=False)
    access_token: str | None = Field(default=None, repr=False)

    @property
    def configured(self) -> bool:
        return bool(self.access_token or (self.client_id and self.client_secret))


class YouTubeCredentials(Strict):
    api_key: str | None = Field(default=None, repr=False)


class Naming(Strict):
    folder: str = DEFAULT_FOLDER
    file: str = DEFAULT_FILE
    per_track_folder: bool = False
    extras: bool = True  # with your own layout: covers, lyrics, playlists and JSON files beside the music

    @field_validator("folder", "file")
    @classmethod
    def _valid(cls, v: str) -> str:
        return validate_template(v)


class Network(Strict):
    concurrency: int = Field(default=4, ge=1, le=16)
    requests_per_second: float = Field(default=4, gt=0)
    max_kbps: int | None = Field(default=None, gt=0)
    retries: int = Field(default=4, ge=0, le=10)
    timeout: float = 30
    proxy: str | None = None
    cookies_file: Path | None = None


class AnalysisOptions(Strict):
    enabled: bool = True
    backend: Literal["auto", "builtin", "librosa"] = "auto"
    min_bpm: float = 70
    max_bpm: float = 180


class Download(Strict):
    """Fetch audio natively where possible, with bundled yt-dlp as a fallback."""
    enabled: bool = False
    cookies_file: Path | None = None
    cookies_from_browser: str | None = None
    proxy: str | None = None
    mp3_bitrate: str = "320"
    search_results: int = Field(default=10, ge=1, le=25)
    timeout: float = 30
    # Tried in order, so one source going down or refusing a recording is not the end of the pull.
    sources: list[str] = Field(default_factory=lambda: ["youtube", "soundcloud"])

    @field_validator("mp3_bitrate", mode="before")
    @classmethod
    def _digits(cls, v) -> str:
        return re.sub(r"[^0-9]", "", str(v)) or "320"

    @field_validator("sources")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = [s for s in v if s not in {"youtube", "soundcloud"}]
        if unknown:
            raise ValueError(f"unknown download source(s) {', '.join(unknown)}; use youtube or soundcloud")
        return v or ["youtube", "soundcloud"]


class Planner(Strict):
    """Models that can plan a set. Ones running on this computer are found without any settings."""
    claude_model: str = "claude-opus-5-6"
    base_url: str | None = None  # any service with an OpenAI-style API, up to and including /v1
    model: str | None = None
    api_key: str | None = Field(default=None, repr=False)

    @field_validator("base_url")
    @classmethod
    def _address(cls, v: str | None) -> str | None:
        if v and not re.match(r"https?://[^/\s]+", v):
            raise ValueError("must start with http:// or https://")
        try:
            httpx.URL(v or "")
        except httpx.InvalidURL as e:
            raise ValueError(f"is not a valid address: {e}") from e
        return v and v.rstrip("/")


class Crawl(Strict):
    depth: int = Field(default=2, ge=0, le=10)
    max_pages: int = Field(default=200, ge=1, le=5000)
    same_host: bool = True
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


class Config(Strict):
    library_path: Path = Path("library")
    crate_folders: list[Path] = Field(default_factory=list)
    quality: Literal["best", "mp3-320", "lossless"] = "best"
    match_threshold: float = Field(default=80, ge=50, le=100)
    # How the library is split into folders. Left out: templates of your own under naming, else playlist.
    layout: Literal["playlist", "artist", "genre", "tempo", "key", "month", "flat", "custom"] | None = None
    naming: Naming = Field(default_factory=Naming)
    network: Network = Field(default_factory=Network)
    analysis: AnalysisOptions = Field(default_factory=AnalysisOptions)
    crawl: Crawl = Field(default_factory=Crawl)
    download: Download = Field(default_factory=Download)
    planner: Planner = Field(default_factory=Planner)
    spotify: OAuthCredentials = Field(default_factory=OAuthCredentials)
    soundcloud: OAuthCredentials = Field(default_factory=OAuthCredentials)
    youtube: YouTubeCredentials = Field(default_factory=YouTubeCredentials)

    @property
    def library(self) -> Path:
        return self.library_path.expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.library / ".mixcrate" / "index.sqlite3"


def _expand(value):
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m[1], ""), value)
        return value or None
    return value


def _drop_none(d: dict) -> dict:
    return {k: _drop_none(v) if isinstance(v, dict) else v for k, v in d.items() if v is not None}


def find_config(path: Path | None = None) -> Path | None:
    if path:
        if not path.expanduser().is_file():
            raise ConfigError(f"Config file not found: {path}", "Copy examples/config.yaml to start one.")
        return path.expanduser()
    return next((p.expanduser() for p in SEARCH_PATHS if p.expanduser().is_file()), None)


def _end(node: yaml.Node) -> int:
    """Where a value really ends; a block list's own mark runs on to the next key."""
    last = node.value[-1] if isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value else None
    if last is None:
        return node.end_mark.index
    return _end(last[1] if isinstance(last, tuple) else last)


def save_setting(path: Path, key: str, value: str | list[str] | dict) -> None:
    """Change one top-level setting in the config file, keeping the rest of it and its comments."""
    text = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    new = f"{key}: {json.dumps(value, ensure_ascii=False)}"  # JSON is valid YAML
    try:
        root = yaml.compose(text)
        pairs = root.value if isinstance(root, yaml.MappingNode) else []
        if found := next(((k, v) for k, v in pairs if k.value == key), None):
            start = found[0].start_mark.index
            end = start + len(text[start:_end(found[1])].rstrip())
            text = text[:start] + new + text[end:]
        else:
            text = text + ("\n" if text and not text.endswith("\n") else "") + new + "\n"
        saved = _expand(yaml.safe_load(text)).get(key) == value
    except (yaml.YAMLError, AttributeError):
        saved = False
    if not saved:
        raise ConfigError(f"{path} could not be updated.", f"Add this line to it yourself: {new}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)
    tmp.replace(path)


def load_config(path: Path | None = None) -> Config:
    found = find_config(path)
    data: dict = {}
    if found:
        try:
            data = yaml.safe_load(found.read_text()) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"{found} is not valid YAML: {e}") from e
        if not isinstance(data, dict):
            raise ConfigError(f"{found} must contain a mapping of settings.")
        data = _drop_none(_expand(data))
    for env, keys in ENV_KEYS.items():
        if value := os.environ.get(env):
            node = data
            for k in keys[:-1]:
                node = node.setdefault(k, {})
            node[keys[-1]] = value
    try:
        return Config.model_validate(data)
    except ValidationError as e:
        # Do not echo input values: they may be credentials.
        lines = [f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()]
        raise ConfigError("Invalid configuration:\n  " + "\n  ".join(lines),
                          f"Fix {found or 'the MIXCRATE_* environment variables'}.") from None
