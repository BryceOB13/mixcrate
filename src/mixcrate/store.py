"""SQLite index: tracks, source archive, collections, artists and caches."""
from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

from .matching import norm_isrc
from .models import Analysis, LibraryTrack, TrackIntent

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, source_hash TEXT, audio_hash TEXT, isrc TEXT, quality TEXT,
  intent TEXT NOT NULL, bpm REAL, camelot TEXT, energy REAL);
CREATE INDEX IF NOT EXISTS tracks_isrc ON tracks(isrc);
CREATE INDEX IF NOT EXISTS tracks_hash ON tracks(source_hash);
CREATE TABLE IF NOT EXISTS archive(
  key TEXT PRIMARY KEY, track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS collections(key TEXT PRIMARY KEY, title TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS collection_items(
  collection TEXT NOT NULL, key TEXT NOT NULL, position INTEGER, label TEXT, removed INTEGER DEFAULT 0,
  PRIMARY KEY(collection, key));
CREATE TABLE IF NOT EXISTS artists(name TEXT PRIMARY KEY COLLATE NOCASE, profile TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS analysis(hash TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS crate(path TEXT PRIMARY KEY, stamp TEXT NOT NULL, tags TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path | str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def _do(self, sql: str, *args) -> None:
        with self.lock, self.db:
            self.db.execute(sql, args)

    # tracks
    def _track(self, row) -> LibraryTrack:
        return LibraryTrack(id=row["id"], path=row["path"], intent=TrackIntent.model_validate_json(row["intent"]),
                            quality=row["quality"] or "", analysis=self.analysis(row["audio_hash"]))

    def tracks(self) -> list[LibraryTrack]:
        return [self._track(r) for r in self._all("SELECT * FROM tracks ORDER BY path")]

    def search(self, text="", bpm_min=None, bpm_max=None, key=None, energy_min=None, energy_max=None):
        sql, args = "SELECT * FROM tracks WHERE 1=1", []
        for word in text.split():
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += r" AND intent LIKE ? ESCAPE '\'"
            args.append(f"%{escaped}%")
        for cond, v in (("bpm>=?", bpm_min), ("bpm<=?", bpm_max), ("camelot=?", key.upper() if key else None),
                        ("energy>=?", energy_min), ("energy<=?", energy_max)):
            if v is not None:
                sql += f" AND {cond}"
                args.append(v)
        return [self._track(r) for r in self._all(sql + " ORDER BY path", *args)]

    def _one(self, sql: str, *args) -> LibraryTrack | None:
        """First hit whose file still exists, so deleted files are acquired again."""
        return next((t for t in map(self._track, self._all(sql, *args)) if Path(t.path).is_file()), None)

    def by_id(self, track_id: int):
        return self._one("SELECT * FROM tracks WHERE id=?", track_id)

    def by_key(self, key: str):
        return self._one("SELECT t.* FROM tracks t JOIN archive a ON a.track_id=t.id WHERE a.key=?", key)

    def by_isrc(self, isrc: str | None):
        code = norm_isrc(isrc)
        return self._one("SELECT * FROM tracks WHERE isrc=?", code) if code else None

    def by_hash(self, digest: str):
        return self._one("SELECT * FROM tracks WHERE source_hash=? OR audio_hash=?", digest, digest)

    def by_path(self, path: Path):
        return self._one("SELECT * FROM tracks WHERE path=?", str(path))

    def add_track(self, path: Path, intent: TrackIntent, source_hash: str, audio_hash: str, quality: str) -> int:
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO tracks(path,source_hash,audio_hash,isrc,quality,intent) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET source_hash=excluded.source_hash, audio_hash=excluded.audio_hash, "
                "isrc=excluded.isrc, quality=excluded.quality, intent=excluded.intent",
                (str(path), source_hash, audio_hash, norm_isrc(intent.isrc) or None, quality, intent.model_dump_json()))
            return self.db.execute("SELECT id FROM tracks WHERE path=?", (str(path),)).fetchone()[0]

    def archive(self, key: str, track_id: int) -> None:
        self._do("INSERT OR REPLACE INTO archive VALUES(?,?)", key, track_id)

    def delete_track(self, track_id: int) -> None:
        self._do("DELETE FROM tracks WHERE id=?", track_id)

    # analysis
    def analysis(self, digest: str | None) -> Analysis | None:
        rows = self._all("SELECT data FROM analysis WHERE hash=?", digest)
        return Analysis.model_validate_json(rows[0][0]) if rows else None

    def save_analysis(self, a: Analysis) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO analysis VALUES(?,?)", (a.content_hash, a.model_dump_json()))
            self.db.execute("UPDATE tracks SET bpm=?,camelot=?,energy=? WHERE audio_hash=?",
                            (a.bpm, a.camelot, a.energy, a.content_hash))

    # collections
    def update_collection(self, key: str, title: str, url: str, intents: list[TrackIntent],
                          partial: bool = False) -> tuple[list[str], list[str]]:
        """Record current members. Returns (labels added, keys newly or still removed).

        A listing read in part only adds: entries it does not name stay as they were, and none is removed.
        """
        with self.lock, self.db:
            old = {r["key"] for r in self.db.execute(
                "SELECT key FROM collection_items WHERE collection=? AND removed=0", (key,))}
            now = {i.key: i for i in intents}
            self.db.execute("INSERT INTO collections VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                            "title=excluded.title, url=excluded.url", (key, title, url))
            if not partial:
                self.db.execute("UPDATE collection_items SET removed=1 WHERE collection=?", (key,))
            for n, i in enumerate(now.values(), 1):
                self.db.execute("INSERT OR REPLACE INTO collection_items VALUES(?,?,?,?,0)", (key, i.key, n, i.label))
            removed = [] if partial else [r["key"] for r in self.db.execute(
                "SELECT key FROM collection_items WHERE collection=? AND removed=1", (key,))]
        return [i.label for k, i in now.items() if k not in old], removed

    def item_label(self, collection: str, key: str) -> str:
        rows = self._all("SELECT label FROM collection_items WHERE collection=? AND key=?", collection, key)
        return rows[0][0] if rows else key

    def forget_item(self, collection: str, key: str) -> None:
        self._do("DELETE FROM collection_items WHERE collection=? AND key=?", collection, key)

    def used_elsewhere(self, track_id: int, collection: str, key: str) -> bool:
        """True if any live collection entry, other than this one, points at the track."""
        return bool(self._all(
            "SELECT 1 FROM collection_items c JOIN archive a ON a.key=c.key WHERE a.track_id=? AND c.removed=0 "
            "AND NOT (c.collection=? AND c.key=?) LIMIT 1", track_id, collection, key))

    def held_alone(self, track_id: int) -> bool:
        """True if the track was also added by something that keeps no list, such as an upload or a search."""
        return bool(self._all("SELECT 1 FROM archive a WHERE a.track_id=? AND NOT EXISTS "
                              "(SELECT 1 FROM collection_items c WHERE c.key=a.key) LIMIT 1", track_id))

    def unarchive(self, key: str) -> None:
        self._do("DELETE FROM archive WHERE key=?", key)

    def title_shared(self, collection: str, same: Callable[[str], bool]) -> bool:
        """True if another collection, recorded before this one, has a title that `same` accepts."""
        rows = self._all("SELECT key, title FROM collections ORDER BY rowid")
        earlier = rows[:next((n for n, r in enumerate(rows) if r["key"] == collection), len(rows))]
        return any(same(r["title"] or "") for r in earlier)

    def collection_tracks(self, key: str) -> list[LibraryTrack]:
        return [self._track(r) for r in self._all(
            "SELECT t.* FROM collection_items c JOIN archive a ON a.key=c.key JOIN tracks t ON t.id=a.track_id "
            "WHERE c.collection=? AND c.removed=0 ORDER BY c.position", key)]

    # artists
    def save_artist(self, name: str, profile_json: str) -> None:
        self._do("INSERT OR REPLACE INTO artists VALUES(?,?)", name, profile_json)

    def artists(self) -> list[dict]:
        rows = [json.loads(r["profile"]) for r in self._all("SELECT profile FROM artists ORDER BY name")]
        return sorted(rows, key=lambda p: -p["priority"])

    # crate cache
    def crate_get(self, path: str, stamp: str) -> dict | None:
        rows = self._all("SELECT tags FROM crate WHERE path=? AND stamp=?", path, stamp)
        return json.loads(rows[0][0]) if rows else None

    def crate_put(self, path: str, stamp: str, tags: dict) -> None:
        self._do("INSERT OR REPLACE INTO crate VALUES(?,?,?)", path, stamp, json.dumps(tags))
