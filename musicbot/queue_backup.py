"""The queue backup: a guild's queue as last saved to disk, which
`d!restore` brings back. This module owns its path, its format, its
writing and reading, and the migration of its legacy format.

The file is a versioned JSON record. `host` and `loop` are stored by
enum member name, as the loop mode's values come from the language
file. Every key is always written, so a null is an ordinary value. Only
a song's `checked_track` may be absent, in a file written before songs
kept one: it then reads as none.

The legacy format is the pickled `Playlist` itself. It is read only
while a guild has no JSON file, and removed once that is written."""

import asyncio
import json
import os
import pickle
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from traceback import print_exception
from types import NoneType
from typing import Optional, Sequence
from weakref import WeakValueDictionary

from musicbot.message_link import CheckedTrack, restored_track
from musicbot.playlist import LoopMode, Playlist
from musicbot.playlists import PlaylistRef, SavedEntry
from musicbot.song import Song
from musicbot.urltext import SiteTypes

_VERSION = 1

# One lock per file, shared by every QueueBackup of it: a guild can have
# two for a while, as d!reset replaces its controller. An entry goes
# once no QueueBackup holds its lock.
_file_locks: "WeakValueDictionary[Path, threading.Lock]"
_file_locks = WeakValueDictionary()


class BackupUnreadable(Exception):
    """A queue backup exists but cannot be restored; `__cause__` is
    always the underlying error."""


@dataclass(frozen=True)
class RestoredQueue:
    """What a queue backup holds: the queued songs, the play-history
    songs, the names of the tracks played and the loop mode."""

    queue: Sequence[Song]
    history: Sequence[Song]
    names: Sequence[str]
    loop: LoopMode


class QueueBackup:
    """One guild's queue backup, in the `backup` directory.

    `save()` only takes a snapshot; with an event loop running, one
    writer task writes the newest snapshot in a thread, again until
    there is none left."""

    def __init__(self, guild_id: int, log_label: str):
        self.path = Path("backup") / f"playlist_{guild_id}.json"
        self._legacy_path = self.path.with_suffix(".pickle")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._log_label = log_label
        self._file_lock = _file_locks.setdefault(self.path, threading.Lock())
        # the last snapshot saved, and the last one whose write has
        # finished, failed or not. Each is assigned by one side only,
        # save() and the writing, so they need no lock between them
        self._newest: Optional[dict] = None
        self._finished: Optional[dict] = None
        self._writer: Optional[asyncio.Task] = None

    def save(self, playlist: Playlist) -> None:
        """Takes the playlist as it is now and has it written: in a
        thread, or at once when no event loop is running. Never raises:
        a failed write is logged and keeps the previous backup."""
        try:
            self._newest = _record(playlist)
        except Exception as e:
            self._log_failure(e)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._write_newest()
        else:
            self._ensure_writer(loop)

    async def flush(self) -> None:
        """Returns once no snapshot is being written or waiting. Never
        raises; cancelling it ends only this wait, not the writing."""
        loop = asyncio.get_running_loop()
        while self._unfinished() is not None:
            # wait() neither cancels the writer nor raises its errors
            await asyncio.wait([self._ensure_writer(loop)])

    def _unfinished(self) -> Optional[dict]:
        """The newest snapshot, unless its write has finished."""
        newest = self._newest
        return None if newest is self._finished else newest

    def _ensure_writer(self, loop: asyncio.AbstractEventLoop) -> asyncio.Task:
        """The writer task, started if there is none on this loop: one
        whose loop has ended may never be done."""
        writer = self._writer
        if writer is None or writer.done() or writer.get_loop() is not loop:
            writer = self._writer = loop.create_task(self._write_all())
        return writer

    async def _write_all(self) -> None:
        while (record := self._unfinished()) is not None:
            try:
                await asyncio.to_thread(self._write_newest)
            except Exception as e:
                # no thread could be started: a failed write too
                self._log_failure(e)
                self._finished = record

    def _write_newest(self) -> None:
        """Writes the newest snapshot, unless that is done already. It
        picks the snapshot under the file's lock, so a write that had to
        wait never puts an older one back."""
        with self._file_lock:
            record = self._unfinished()
            if record is None:
                return
            try:
                self._write(record)
            except Exception as e:
                self._log_failure(e)
            finally:
                self._finished = record

    def _log_failure(self, error: Exception) -> None:
        """Logs a failed write, with the traceback unless `error` is an
        `OSError`."""
        print(
            f"Queue backup write failed in guild {self._log_label}: {error!r}",
            file=sys.stderr,
        )
        if not isinstance(error, OSError):
            print_exception(error, file=sys.stderr)

    def _write(self, record: dict) -> None:
        """Replaces the file whole, then drops the legacy pickle it
        supersedes. A failure leaves both files as they were and no
        temp file."""
        content = json.dumps(record)
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except Exception:
            _remove(tmp)
            raise
        _remove(self._legacy_path)

    def load(self) -> Optional[RestoredQueue]:
        """The saved queue, or `None` when there is no backup: from the
        newest snapshot while its write has not finished, else from the
        file. Raises only `BackupUnreadable`."""
        try:
            return self._read()
        # everything: a damaged pickle can raise any error
        except Exception as e:
            raise BackupUnreadable(str(self.path)) from e

    def _read(self) -> Optional[RestoredQueue]:
        unfinished = self._unfinished()
        if unfinished is not None:
            # through JSON, so the answer is the one its file will give
            return _restored(json.loads(json.dumps(unfinished)))
        try:
            content = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return self._read_legacy()
        return _restored(json.loads(content))

    def _read_legacy(self) -> Optional[RestoredQueue]:
        try:
            content = self._legacy_path.read_bytes()
        except FileNotFoundError:
            return None
        return _migrated(pickle.loads(content))


def _remove(path: Path) -> None:
    """Best-effort: a leftover temp file is overwritten by the next
    write, and a leftover legacy pickle is never read beside the JSON
    file, so a failure to remove either is ignored."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _record(playlist: Playlist) -> dict:
    """A snapshot of the playlist's field values: nothing that later
    happens to it or its songs reaches the record."""
    return {
        "version": _VERSION,
        "queue": [_song_record(song) for song in playlist.playque],
        "history": [_song_record(song) for song in playlist.playhistory],
        "names": list(playlist.trackname_history),
        "loop": playlist.loop.name,
    }


def _song_record(song: Song) -> dict:
    stamp = song.extracted_at
    return {
        "host": song.host.name,
        "webpage_url": song.webpage_url,
        "url": song.url,
        "title": song.title,
        "uploader": song.uploader,
        "thumbnail": song.thumbnail,
        "duration": song.duration,
        "saved_entry": _entry_record(song.saved_entry),
        "extracted_at": None if stamp is None else stamp.isoformat(),
        # by reference: it is assigned whole, never changed in place
        "download_info": song.download_info,
        "checked_track": _checked_record(song.checked_track),
    }


def _entry_record(entry: Optional[SavedEntry]) -> Optional[dict]:
    if entry is None:
        return None
    return {
        "guild_id": entry.ref.guild_id,
        "name": entry.ref.name,
        "url": entry.url,
    }


def _checked_record(checked: Optional[CheckedTrack]) -> Optional[dict]:
    if checked is None:
        return None
    return {"track": checked.track, "admitted_link": checked.admitted_link}


def _restored(record) -> RestoredQueue:
    """The queue a parsed record holds. Raises `ValueError` for content
    this code does not know; unknown extra keys are ignored."""
    version = _field(record, "version", int)
    if version != _VERSION:
        raise ValueError(f"unknown version {version}")
    return RestoredQueue(
        queue=_restored_songs(_field(record, "queue", list)),
        history=_restored_songs(_field(record, "history", list)),
        names=_restored_names(_field(record, "names", list)),
        loop=_member(LoopMode, _field(record, "loop", str)),
    )


def _restored_songs(records: list) -> tuple[Song, ...]:
    return tuple(_restored_song(record) for record in records)


def _restored_names(names: list) -> tuple[str, ...]:
    for name in names:
        if type(name) is not str:
            raise ValueError(f"track name {name!r} is not a string")
    return tuple(names)


def _restored_song(record) -> Song:
    song = Song(
        _member(SiteTypes, _field(record, "host", str)),
        _field(record, "webpage_url", str),
        url=_field(record, "url", str, NoneType),
        title=_field(record, "title", str, NoneType),
        uploader=_field(record, "uploader", str, NoneType),
        duration=_field(record, "duration", int, NoneType),
        thumbnail=_field(record, "thumbnail", str, NoneType),
        saved_entry=_restored_entry(
            _field(record, "saved_entry", dict, NoneType)
        ),
    )
    song.extracted_at = _restored_stamp(
        _field(record, "extracted_at", str, NoneType)
    )
    song.download_info = _field(record, "download_info", dict, NoneType)
    if "checked_track" in record:
        song.checked_track = _restored_checked(
            _field(record, "checked_track", dict, NoneType)
        )
    return song


def _restored_entry(record: Optional[dict]) -> Optional[SavedEntry]:
    if record is None:
        return None
    ref = PlaylistRef(
        _field(record, "guild_id", str), _field(record, "name", str)
    )
    return SavedEntry(ref, _field(record, "url", str))


def _restored_checked(record: Optional[dict]) -> Optional[CheckedTrack]:
    if record is None:
        return None
    return restored_track(
        _field(record, "track", str), _field(record, "admitted_link", str)
    )


def _restored_stamp(text: Optional[str]) -> Optional[datetime]:
    if text is None:
        return None
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None:
        raise ValueError(f"extraction time {text!r} has no offset")
    return stamp


def _field(record, name: str, *types: type):
    """`record[name]`, whose type must be exactly one of `types`: an
    `isinstance` check would take a bool for a number."""
    if type(record) is not dict:
        raise ValueError(f"expected an object with {name!r}, got {record!r}")
    if name not in record:
        raise ValueError(f"field {name!r} is missing")
    value = record[name]
    if type(value) not in types:
        raise ValueError(
            f"field {name!r} has the wrong type {type(value).__name__}"
        )
    return value


def _member(enum: type[Enum], name: str) -> Enum:
    if name not in enum.__members__:
        raise ValueError(f"unknown {enum.__name__} {name!r}")
    return enum[name]


def _migrated(saved) -> RestoredQueue:
    """The queue an unpickled legacy file holds. Only instance fields
    are read, as an old version may have written fewer of them."""
    if not isinstance(saved, Playlist):
        raise ValueError(f"not a playlist but a {type(saved).__name__}")
    fields = vars(saved)
    loop = fields.get("loop", LoopMode.OFF)
    if not isinstance(loop, LoopMode):
        raise ValueError(f"unknown loop mode {loop!r}")
    # old versions named a title-less song None, which is no name
    names = (n for n in fields.get("trackname_history", ()) if n is not None)
    return RestoredQueue(
        queue=_migrated_songs(fields.get("playque", ())),
        history=_migrated_songs(fields.get("playhistory", ())),
        names=tuple(names),
        loop=loop,
    )


def _migrated_songs(songs) -> tuple[Song, ...]:
    return tuple(_migrated_song(song) for song in songs)


def _migrated_song(old) -> Song:
    """A legacy song rebuilt through the constructor. An older shape of
    the saved entry reads as none. A custom link's stream URL may date
    from before its redirects were checked, so it goes, with its stamp:
    preload then re-loads the song through the checked follower."""
    if not isinstance(old, Song):
        raise ValueError(f"not a song but a {type(old).__name__}")
    fields = vars(old)
    song = Song(
        fields["host"],
        fields["webpage_url"],
        url=fields.get("url"),
        title=fields.get("title"),
        uploader=fields.get("uploader"),
        duration=fields.get("duration"),
        thumbnail=fields.get("thumbnail"),
        saved_entry=fields.get("saved_entry"),
    )
    song.extracted_at = fields.get("extracted_at")
    song.download_info = fields.get("download_info")
    if song.host is SiteTypes.CUSTOM:
        song.url = None
        song.extracted_at = None
    return song
