"""SQLite index: tracks, source archive, collections, artists and caches."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from .matching import norm_isrc
from .models import Analysis, LibraryTrack, Origin, TrackIntent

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
CREATE TABLE IF NOT EXISTS outcomes(
  collection TEXT NOT NULL, key TEXT NOT NULL, title TEXT, label TEXT, link TEXT, isrc TEXT,
  status TEXT NOT NULL, detail TEXT, at TEXT, PRIMARY KEY(collection, key));
CREATE TABLE IF NOT EXISTS origins(
  track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS folders(collection TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS also(
  path TEXT PRIMARY KEY, collection TEXT NOT NULL, source TEXT NOT NULL,
  track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL, key TEXT);
CREATE TABLE IF NOT EXISTS moves(old TEXT NOT NULL, new TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS about(id TEXT NOT NULL);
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
        with self.db:
            if "key" not in {r["name"] for r in self.db.execute("PRAGMA table_info(also)")}:
                self.db.execute("ALTER TABLE also ADD COLUMN key TEXT")
            self.db.execute("INSERT INTO about SELECT ? WHERE NOT EXISTS (SELECT 1 FROM about)", (uuid.uuid4().hex,))
        # Track numbers start again in a new library. This says which library a number belongs to.
        self.id: str = self.db.execute("SELECT id FROM about").fetchone()[0]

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
                            quality=row["quality"] or "", analysis=self.analysis(row["audio_hash"]),
                            origin=self.origin(row["id"]))

    def tracks(self) -> list[LibraryTrack]:
        """Every track that has a file. One whose file was deleted is left out, and is known again if it comes back."""
        return self._found("SELECT * FROM tracks ORDER BY path")

    def _found(self, sql: str, *args) -> list[LibraryTrack]:
        return [t for t in map(self._track, self._all(sql, *args)) if self._present(t)]

    def count(self) -> int:
        return sum(Path(r[0]).is_file() for r in self._all("SELECT path FROM tracks"))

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
        return self._found(sql + " ORDER BY path", *args)

    def _one(self, sql: str, *args) -> LibraryTrack | None:
        """First hit whose file still exists, so deleted files are acquired again."""
        return next((t for t in map(self._track, self._all(sql, *args)) if self._present(t)), None)

    def _present(self, t: LibraryTrack) -> bool:
        """Whether a track has a file. When its own is gone, the one in another playlist's folder takes over."""
        if Path(t.path).is_file():
            return True
        for path, _, _ in self.also(track_id=t.id):
            if path.is_file():
                self.move_track(t.id, path)
                t.path = str(path)
                return True
        return False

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
        return self._one("SELECT * FROM tracks WHERE path=?", str(path)) or self._one(
            "SELECT t.* FROM tracks t JOIN also a ON a.track_id=t.id WHERE a.path=?", str(path))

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

    def origin(self, track_id: int) -> Origin | None:
        rows = self._all("SELECT data FROM origins WHERE track_id=?", track_id)
        return Origin.model_validate_json(rows[0][0]) if rows else None

    def save_origin(self, track_id: int, origin: Origin) -> None:
        self._do("INSERT OR REPLACE INTO origins VALUES(?,?)", track_id, origin.model_dump_json())

    def lists(self) -> dict[int, list[str]]:
        """The titles of the playlists each track is in."""
        found: dict[int, list[str]] = {}
        for r in self._all("SELECT DISTINCT a.track_id, l.title FROM collection_items c JOIN archive a ON a.key=c.key "
                           "JOIN collections l ON l.key=c.collection WHERE c.removed=0 ORDER BY l.rowid"):
            found.setdefault(r["track_id"], []).append(r["title"] or "")
        return found

    def move_track(self, track_id: int, path: Path) -> None:
        """Record a track's new place. A second copy recorded there becomes the track itself.

        The move is noted until every playlist has followed it, even if MixCrate is closed before that.
        """
        with self.lock, self.db:
            self.db.execute("DELETE FROM also WHERE path=?", (str(path),))
            self.db.execute("DELETE FROM tracks WHERE path=? AND id<>?", (str(path), track_id))  # its file was deleted
            self.db.execute("INSERT INTO moves SELECT path, ? FROM tracks WHERE id=? AND path<>?",
                            (str(path), track_id, str(path)))
            self.db.execute("UPDATE tracks SET path=? WHERE id=?", (str(path), track_id))

    def moves(self) -> tuple[int, dict[Path, Path]]:
        """Moves the playlists have not followed yet, and a number to pass to `forget_moves` once they have."""
        rows = self._all("SELECT rowid, old, new FROM moves ORDER BY rowid")
        ends: dict[str, str] = {}
        for r in reversed(rows):  # a file that moved twice leads straight to where it is now
            ends[r["old"]] = ends.get(r["new"], r["new"])
        return rows[-1]["rowid"] if rows else 0, {Path(a): Path(b) for a, b in ends.items() if a != b}

    def forget_moves(self, last: int) -> None:
        self._do("DELETE FROM moves WHERE rowid<=?", last)

    # the same track in more than one playlist folder
    def add_also(self, path: Path, collection: str, source: Path, track_id: int | None, key: str | None = None) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM tracks WHERE path=? AND id IS NOT ?", (str(path), track_id))  # its file was deleted
            self.db.execute("INSERT OR REPLACE INTO also(path,collection,source,track_id,key) VALUES(?,?,?,?,?)",
                            (str(path), collection, str(source), track_id, key))

    def linked(self, collection: str) -> list[tuple[Path, Path, str | None]]:
        """Songs in a playlist's folder that were found elsewhere on this computer: (path, its source, its key)."""
        return [(Path(r["path"]), Path(r["source"]), r["key"]) for r in self._all(
            "SELECT * FROM also WHERE collection=? AND track_id IS NULL ORDER BY rowid", collection)]

    def also(self, collection: str | None = None, track_id: int | None = None) -> list[tuple[Path, Path, int | None]]:
        """Second places tracks can be found in: (path, the file it repeats, its track if that is in the library)."""
        rows = self._all("SELECT * FROM also WHERE (? IS NULL OR collection=?) AND (? IS NULL OR track_id=?) ORDER BY rowid",
                         collection, collection, track_id, track_id)
        return [(Path(r["path"]), Path(r["source"]), r["track_id"]) for r in rows]

    def drop_also(self, path: Path) -> None:
        self._do("DELETE FROM also WHERE path=?", str(path))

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
                for r in self.db.execute("SELECT key FROM outcomes WHERE collection=?", (key,)).fetchall():
                    if r["key"] not in now:
                        self.db.execute("DELETE FROM outcomes WHERE collection=? AND key=?", (key, r["key"]))
            for n, i in enumerate(now.values(), 1):
                self.db.execute("INSERT OR REPLACE INTO collection_items VALUES(?,?,?,?,0)", (key, i.key, n, i.label))
            removed = [] if partial else [r["key"] for r in self.db.execute(
                "SELECT key FROM collection_items WHERE collection=? AND removed=1", (key,))]
        return [i.label for k, i in now.items() if k not in old], removed

    def save_outcome(self, collection: str, title: str, i: TrackIntent, status: str, detail: str, at: str) -> None:
        """Remember how a song that is not in the library ended up, as soon as it is known."""
        self._do("INSERT OR REPLACE INTO outcomes VALUES(?,?,?,?,?,?,?,?,?)", collection, i.key, title, i.label,
                 i.source_url, norm_isrc(i.isrc) or None, status, detail, at)

    def clear_outcome(self, key: str) -> None:
        """A song that was saved has no reason left on any list."""
        self._do("DELETE FROM outcomes WHERE key=?", key)

    def linked_from(self, path: str) -> str:
        """The file a link in a playlist folder leads to, or `path` itself. The link goes when folders change."""
        rows = self._all("SELECT source FROM also WHERE path=? AND track_id IS NULL", path)
        return rows[0]["source"] if rows else path

    def crate_files(self) -> list[tuple[Path, dict]]:
        """Every file seen in the checked folders, with its tags as they were read then."""
        return [(Path(r["path"]), json.loads(r["tags"])) for r in self._all("SELECT path, tags FROM crate")]

    def missing(self) -> list[dict]:
        """Songs on the lists pulled so far that have no file, each once, with the last reason known.

        It is worked out from what is there now, so a song leaves by itself once it is saved, whichever link
        brought it, and comes back if its file is deleted.
        """
        with self.lock:
            spare: dict[int, list[str]] = {}
            near = set()  # songs in another folder on this computer
            for r in self.db.execute("SELECT path, track_id, key FROM also"):
                if r["track_id"] is not None:
                    spare.setdefault(r["track_id"], []).append(r["path"])
                elif Path(r["path"]).is_file():
                    near.add(r["key"])
            tracks = self.db.execute("SELECT id, path, isrc FROM tracks").fetchall()
            archive = {r["key"]: r["track_id"] for r in self.db.execute("SELECT key, track_id FROM archive")}
            rows = self.db.execute(
                "SELECT c.collection, c.key, l.title, c.label, o.link, o.isrc, o.status, o.detail, o.at "
                "FROM collection_items c JOIN collections l ON l.key=c.collection "
                "LEFT JOIN outcomes o ON o.collection=c.collection AND o.key=c.key WHERE c.removed=0 "
                "ORDER BY l.rowid, c.position").fetchall()
            # A pull that was stopped has not recorded its list yet, only how each song went.
            rows += self.db.execute(
                "SELECT * FROM outcomes o WHERE NOT EXISTS (SELECT 1 FROM collection_items c "
                "WHERE c.collection=o.collection AND c.key=o.key) ORDER BY o.rowid").fetchall()
        here = {r["id"] for r in tracks if any(Path(p).is_file() for p in (r["path"], *spare.get(r["id"], [])))}
        codes = {r["isrc"] for r in tracks if r["isrc"] and r["id"] in here}
        near |= {r["key"] for r in rows if r["status"] == "owned" and Path(r["detail"]).is_file()}
        found: dict[str, dict] = {}
        for r in rows:
            if archive.get(r["key"]) in here or r["isrc"] in codes or r["key"] in near:
                continue
            status, reason = r["status"], r["detail"] or ""
            if status not in ("missing", "failed"):
                status, reason = "gone" if status or r["key"] in archive else "unknown", ""
            song = found.setdefault(r["key"], {"key": r["key"], "label": r["label"], "lists": [], "status": status,
                                               "reason": reason, "at": r["at"], "link": r["link"]})
            song["lists"].append({"key": r["collection"], "title": r["title"] or ""})
            if (r["at"] or "") > (song["at"] or ""):
                song |= {"status": status, "reason": reason, "at": r["at"], "link": r["link"]}
        return list(found.values())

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

    def key_listed(self, collection: str, key: str) -> bool:
        """True if another live collection lists the same track under the same key."""
        return bool(self._all("SELECT 1 FROM collection_items WHERE key=? AND removed=0 AND collection!=? LIMIT 1",
                              key, collection))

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

    def collections(self) -> list[tuple[str, str]]:
        """Every list pulled so far, oldest first: (key, title)."""
        return [(r["key"], r["title"] or "") for r in self._all("SELECT key, title FROM collections ORDER BY rowid")]

    def folder(self, collection: str) -> str | None:
        rows = self._all("SELECT name FROM folders WHERE collection=?", collection)
        return rows[0][0] if rows else None

    def claim_folder(self, collection: str, name: str, spare: str, reserved: set[str]) -> str:
        """The folder a list keeps from its first pull on. `spare` is used when another list has the name."""
        with self.lock, self.db:
            if kept := self.folder(collection):
                return kept
            taken = reserved | {r["name"].casefold() for r in self.db.execute("SELECT name FROM folders")}
            name = spare if name.casefold() in taken else name
            self.db.execute("INSERT INTO folders VALUES(?,?)", (collection, name))
            return name

    def collection_tracks(self, key: str) -> list[LibraryTrack]:
        return self._found(
            "SELECT t.* FROM collection_items c JOIN archive a ON a.key=c.key JOIN tracks t ON t.id=a.track_id "
            "WHERE c.collection=? AND c.removed=0 ORDER BY c.position", key)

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
