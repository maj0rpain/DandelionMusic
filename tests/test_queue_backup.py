"""QueueBackup over real files under tmp_path: what it writes, what it
reads back, and the migration of the legacy pickle.

`fixtures/legacy_queue_backup.pickle` was written once, by the classes
as they were at commit adc3c3f, before the queue backup became a JSON
record. Never regenerate it: a pickle names its classes by module path,
so its test is the one that fails when one of them is moved or renamed.
"""

import asyncio
import json
import os
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from musicbot.playlist import LoopMode, Playlist
from musicbot.playlists import PlaylistRef, SavedEntry
from musicbot.queue_backup import BackupUnreadable, QueueBackup
from musicbot.settings import SavedPlaylist
from musicbot.song import Song
from musicbot.urltext import SiteTypes
from helpers import (
    REPO_ROOT,
    assert_logged_with_traceback,
    fail_backup_writes,
    run,
)
from message_link_fakes import LINK, gated_track

PAGE = "https://example.invalid/full"
STREAM = "https://stream.invalid/full"
STAMP = datetime(2030, 1, 1, 12, 30, tzinfo=timezone(timedelta(hours=2)))
# wrapped, so that the typed track and the admitted link differ; made
# here, as the gate cannot be run while a test's own loop is running
CHECKED = gated_track(f"<{LINK}>")

FULL_RECORD = {
    "host": "YT_DLP",
    "webpage_url": PAGE,
    "url": STREAM,
    "title": "Full",
    "uploader": "Uploader",
    "thumbnail": "https://example.invalid/full.jpg",
    "duration": 213,
    "saved_entry": {"guild_id": "1234", "name": "mix", "url": "typed"},
    "extracted_at": "2030-01-01T12:30:00+02:00",
    "download_info": {"id": "full", "http_headers": {"User-Agent": "ua"}},
    "checked_track": {"track": f"<{LINK}>", "admitted_link": LINK},
}
BARE_RECORD = {
    "host": "SPOTIFY",
    "webpage_url": "https://example.invalid/bare",
    "url": None,
    "title": None,
    "uploader": None,
    "thumbnail": None,
    "duration": None,
    "saved_entry": None,
    "extracted_at": None,
    "download_info": None,
    "checked_track": None,
}
RECORD = {
    "version": 1,
    "queue": [FULL_RECORD, BARE_RECORD],
    "history": [BARE_RECORD],
    "names": ["Played", "Full"],
    "loop": "ALL",
}


@pytest.fixture
def backup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return QueueBackup(1234, "'guild' (1234)")


def _full_song():
    song = Song(
        SiteTypes.YT_DLP,
        PAGE,
        url=STREAM,
        title="Full",
        uploader="Uploader",
        duration=213.4,
        thumbnail="https://example.invalid/full.jpg",
        saved_entry=SavedEntry(PlaylistRef("1234", "mix"), "typed"),
    )
    song.extracted_at = STAMP
    song.download_info = {"id": "full", "http_headers": {"User-Agent": "ua"}}
    song.checked_track = CHECKED
    return song


def _bare_song():
    return Song(SiteTypes.SPOTIFY, "https://example.invalid/bare")


def _playlist():
    """The playlist RECORD describes."""
    playlist = Playlist()
    playlist.add(_full_song())
    playlist.add(_bare_song())
    playlist.playhistory.append(_bare_song())
    playlist.add_name("Played")
    playlist.add_name("Full")
    playlist.loop = LoopMode.ALL
    return playlist


def test_save_writes_the_versioned_record_as_plain_json(backup, tmp_path):
    backup.save(_playlist())

    path = tmp_path / "backup" / "playlist_1234.json"
    assert json.loads(path.read_text(encoding="utf-8")) == RECORD
    assert (tmp_path / backup.path) == path
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def _write(backup, content):
    """Plants `content` (bytes, or a record) as the JSON file."""
    if not isinstance(content, bytes):
        content = json.dumps(content).encode()
    backup.path.write_bytes(content)


def _fields(song):
    """Every field of a song, as the record names them."""
    return {name: getattr(song, name) for name in FULL_RECORD}


def test_load_without_a_backup_is_none(backup):
    assert backup.load() is None


def test_a_saved_queue_loads_with_every_field(backup):
    backup.save(_playlist())

    restored = backup.load()

    assert [_fields(song) for song in restored.queue] == [
        {
            "host": SiteTypes.YT_DLP,
            "webpage_url": PAGE,
            "url": STREAM,
            "title": "Full",
            "uploader": "Uploader",
            "thumbnail": "https://example.invalid/full.jpg",
            "duration": 213,
            "saved_entry": SavedEntry(PlaylistRef("1234", "mix"), "typed"),
            "extracted_at": STAMP,
            "download_info": {
                "id": "full",
                "http_headers": {"User-Agent": "ua"},
            },
            "checked_track": CHECKED,
        },
        BARE_RECORD | {"host": SiteTypes.SPOTIFY},
    ]
    assert [_fields(song) for song in restored.history] == [
        BARE_RECORD | {"host": SiteTypes.SPOTIFY}
    ]
    assert list(restored.names) == ["Played", "Full"]
    assert restored.loop is LoopMode.ALL


def test_unknown_extra_keys_are_ignored(backup):
    song = FULL_RECORD | {
        "extra": 1,
        "saved_entry": FULL_RECORD["saved_entry"] | {"extra": 1},
    }
    _write(backup, RECORD | {"extra": 1, "queue": [song]})

    (restored,) = backup.load().queue

    assert restored.title == "Full"


def _without(record, key):
    return {name: value for name, value in record.items() if name != key}


def test_a_record_from_before_the_checked_track_reads_as_having_none(backup):
    song = _without(FULL_RECORD, "checked_track")
    _write(backup, RECORD | {"queue": [song]})

    (restored,) = backup.load().queue

    assert restored.title == "Full"
    assert restored.checked_track is None


def _with_song(**fields):
    return RECORD | {"queue": [FULL_RECORD | fields]}


def _with_entry(entry):
    return _with_song(saved_entry=entry)


@pytest.mark.parametrize(
    "content, cause",
    [
        (b"", ValueError),
        (b"not json", ValueError),
        (b"\xff\xfe\x00", ValueError),
        (b"[" * 200_000, RecursionError),
        *(
            (record, ValueError)
            for record in [
                None,
                [],
                "text",
                RECORD | {"version": 2},
                RECORD | {"version": 0},
                RECORD | {"version": "1"},
                RECORD | {"version": True},
                *(_without(RECORD, key) for key in RECORD),
                RECORD | {"queue": None},
                RECORD | {"queue": {"host": "YT_DLP"}},
                RECORD | {"queue": ["a song"]},
                RECORD | {"history": "x"},
                RECORD | {"history": [None]},
                RECORD | {"names": "x"},
                RECORD | {"names": ["a", None]},
                RECORD | {"loop": None},
                RECORD | {"loop": "all"},
                *(
                    RECORD | {"queue": [_without(FULL_RECORD, key)]}
                    for key in FULL_RECORD
                    if key != "checked_track"
                ),
                *(
                    _with_song(**{key: 1})
                    for key in FULL_RECORD
                    if key != "duration"
                ),
                _with_song(host="NOWHERE"),
                _with_song(host=None),
                _with_song(webpage_url=None),
                _with_song(duration="213"),
                _with_song(duration=213.4),
                _with_song(duration=True),
                _with_song(extracted_at="yesterday"),
                _with_song(extracted_at="2030-01-01T12:30:00"),
                *(
                    _with_entry(_without(FULL_RECORD["saved_entry"], key))
                    for key in FULL_RECORD["saved_entry"]
                ),
                _with_entry(FULL_RECORD["saved_entry"] | {"guild_id": 1234}),
                *(
                    _with_song(
                        checked_track=FULL_RECORD["checked_track"] | {key: 1}
                    )
                    for key in FULL_RECORD["checked_track"]
                ),
                *(
                    _with_song(
                        checked_track=_without(
                            FULL_RECORD["checked_track"], key
                        )
                    )
                    for key in FULL_RECORD["checked_track"]
                ),
            ]
        ),
    ],
)
def test_an_unreadable_file_is_refused_with_its_cause(backup, content, cause):
    _write(backup, content)

    with pytest.raises(BackupUnreadable) as refused:
        backup.load()

    assert isinstance(refused.value.__cause__, cause)
    assert str(refused.value.__cause__)


def test_a_file_that_cannot_be_read_is_refused_with_its_cause(backup):
    backup.path.mkdir()

    with pytest.raises(BackupUnreadable) as refused:
        backup.load()

    assert isinstance(refused.value.__cause__, OSError)


def test_a_refused_field_is_named_by_the_cause(backup):
    _write(backup, _with_song(title=7))

    with pytest.raises(BackupUnreadable) as refused:
        backup.load()

    assert "'title'" in str(refused.value.__cause__)


LEGACY_FIXTURE = REPO_ROOT / "tests/fixtures/legacy_queue_backup.pickle"


def _legacy_path(backup):
    return backup.path.with_suffix(".pickle")


def _plant_legacy(backup, saved):
    _legacy_path(backup).write_bytes(pickle.dumps(saved))


def _old_song(**fields):
    """A song as an old version pickled it: these instance fields only,
    set past the constructor and the duration rule."""
    song = Song.__new__(Song)
    vars(song).update(
        {
            "host": SiteTypes.YT_DLP,
            "webpage_url": PAGE,
            "url": STREAM,
            "title": "old track",
            "uploader": None,
            "duration": None,
            "thumbnail": None,
        }
        | fields
    )
    return song


def _load_old_song(backup, **fields):
    """`_old_song(**fields)`, pickled in a playlist and loaded."""
    playlist = Playlist()
    playlist.add(_old_song(**fields))
    _plant_legacy(backup, playlist)
    (song,) = backup.load().queue
    return song


def test_the_committed_legacy_pickle_loads(backup):
    _legacy_path(backup).write_bytes(LEGACY_FIXTURE.read_bytes())

    restored = backup.load()

    full, local, bare = restored.queue
    assert _fields(full) == {
        "host": SiteTypes.YT_DLP,
        "webpage_url": "https://example.invalid/full",
        "url": "https://stream.invalid/full?expire=4102444800",
        "title": "Full",
        "uploader": "Uploader",
        "thumbnail": "https://example.invalid/full.jpg",
        "duration": 213,
        "saved_entry": SavedEntry(
            PlaylistRef("1234", "mix"), "https://example.invalid/saved"
        ),
        "extracted_at": datetime(2026, 12, 31, 12, 30, tzinfo=timezone.utc),
        "download_info": {
            "id": "full",
            "url": "https://stream.invalid/full?expire=4102444800",
            "http_headers": {"User-Agent": "ua"},
            "epoch": 1798720200,
        },
        "checked_track": None,
    }
    assert (local.host, local.url, local.title, local.duration) == (
        SiteTypes.LOCAL_LIBRARY,
        "/music/local.flac",
        "Local",
        61,
    )
    assert _fields(bare) == BARE_RECORD | {
        "host": SiteTypes.SPOTIFY,
        "webpage_url": "https://open.spotify.com/track/bare",
    }
    (played,) = restored.history
    assert (played.host, played.title) == (SiteTypes.CUSTOM, "played.mp3")
    assert list(restored.names) == ["played.mp3", "Full"]
    assert restored.loop is LoopMode.ALL


def test_a_legacy_song_without_the_newer_fields_gets_none(backup):
    song = _load_old_song(backup)

    assert (song.title, song.url) == ("old track", STREAM)
    assert song.saved_entry is None
    assert song.extracted_at is None
    assert song.download_info is None
    assert song.checked_track is None


@pytest.mark.parametrize(
    "fields",
    [
        # the saved playlist's database row
        {
            "playlist": SavedPlaylist(
                guild_id="1234", name="mix", songs_json="[]"
            )
        },
        {"saved_playlist": PlaylistRef("1234", "mix"), "saved_url": PAGE},
    ],
    ids=["playlist row", "saved_playlist and saved_url"],
)
def test_an_older_saved_playlist_shape_loads_with_no_saved_entry(
    backup, fields
):
    song = _load_old_song(backup, **fields)

    assert song.title == "old track"
    assert song.saved_entry is None


@pytest.mark.parametrize(
    "raw, seconds",
    [(213.333, 213), (213.6, 214), (0.3, None), (0, None), (None, None)],
)
def test_a_raw_legacy_duration_loads_in_whole_seconds(backup, raw, seconds):
    song = _load_old_song(backup, duration=raw)

    assert song.duration == seconds
    assert type(song.duration) is type(seconds)


def test_a_legacy_custom_link_song_loses_its_stream_url_and_stamp(backup):
    song = _load_old_song(backup, host=SiteTypes.CUSTOM, extracted_at=STAMP)

    assert (song.webpage_url, song.title) == (PAGE, "old track")
    assert song.url is None
    assert song.extracted_at is None


def test_a_legacy_playlist_lacking_a_field_reads_it_as_empty(backup):
    saved = Playlist.__new__(Playlist)
    saved.loop = LoopMode.SINGLE
    _plant_legacy(backup, saved)

    restored = backup.load()

    assert not restored.queue
    assert not restored.history
    assert not restored.names
    assert restored.loop is LoopMode.SINGLE


def test_a_legacy_playlist_lacking_a_loop_mode_reads_as_off(backup):
    saved = _playlist()
    del saved.loop
    _plant_legacy(backup, saved)

    restored = backup.load()

    assert [song.title for song in restored.queue] == ["Full", None]
    assert restored.loop is LoopMode.OFF


def test_a_title_less_legacy_track_name_is_dropped(backup):
    """Old versions recorded a title-less song's name as None, which the
    record cannot hold."""
    saved = Playlist()
    saved.add_name("first")
    saved.add_name(None)
    _plant_legacy(backup, saved)

    assert list(backup.load().names) == ["first"]


def _playlist_with(**fields):
    saved = Playlist()
    vars(saved).update(fields)
    return pickle.dumps(saved)


@pytest.mark.parametrize(
    "content, cause",
    [
        (b"", EOFError),
        (b"\x80\x04garbage", Exception),
        (pickle.dumps(["no playlist"]), ValueError),
        (_playlist_with(playque=["no song"]), ValueError),
        (_playlist_with(playhistory=[None]), ValueError),
        (_playlist_with(loop="sideways"), ValueError),
    ],
)
def test_an_unreadable_legacy_file_is_refused_with_its_cause(
    backup, content, cause
):
    _legacy_path(backup).write_bytes(content)

    with pytest.raises(BackupUnreadable) as refused:
        backup.load()

    assert isinstance(refused.value.__cause__, cause)


@pytest.mark.parametrize("content", [RECORD, b"garbage"])
def test_the_json_file_wins_over_a_pickle_beside_it(backup, content):
    _plant_legacy(backup, Playlist())
    _write(backup, content)

    if content is RECORD:
        assert list(backup.load().names) == ["Played", "Full"]
    else:
        with pytest.raises(BackupUnreadable):
            backup.load()


async def _save_and_flush(backup, playlist):
    backup.save(playlist)
    await backup.flush()


@pytest.fixture(params=["a loop running", "no loop"])
def save(request):
    """Saves a playlist and has it written, with an event loop running
    and with none: `save(backup, playlist)`."""
    if request.param == "no loop":
        return QueueBackup.save
    return lambda backup, playlist: run(_save_and_flush(backup, playlist))


def _tmp_path(backup):
    return backup.path.with_name(backup.path.name + ".tmp")


def test_a_successful_write_removes_the_legacy_pickle(backup):
    _plant_legacy(backup, Playlist())

    backup.save(_playlist())

    assert not _legacy_path(backup).exists()
    assert list(backup.load().names) == ["Played", "Full"]


def test_a_legacy_pickle_that_cannot_be_removed_is_ignored(backup, capsys):
    _legacy_path(backup).mkdir()

    backup.save(_playlist())

    assert list(backup.load().names) == ["Played", "Full"]
    assert capsys.readouterr().err == ""


def test_a_failed_write_leaves_the_legacy_pickle_loadable(
    backup, monkeypatch, save
):
    _plant_legacy(backup, _playlist())
    fail_backup_writes(monkeypatch, OSError("disk full"))

    save(backup, Playlist())

    assert list(backup.load().names) == ["Played", "Full"]


@pytest.mark.parametrize(
    "error", [OSError("disk full"), RuntimeError("a bug")]
)
def test_a_failed_write_keeps_the_previous_file_and_no_temp_file(
    backup, monkeypatch, save, error
):
    save(backup, _playlist())
    fail_backup_writes(monkeypatch, error)

    save(backup, Playlist())

    assert json.loads(backup.path.read_text(encoding="utf-8")) == RECORD
    assert list(backup.load().names) == ["Played", "Full"]
    assert not _tmp_path(backup).exists()


def test_an_os_error_write_failure_logs_one_line(
    backup, monkeypatch, capsys, save
):
    fail_backup_writes(monkeypatch, OSError("disk full"))

    save(backup, _playlist())

    (line,) = capsys.readouterr().err.strip().splitlines()
    assert line == (
        "Queue backup write failed in guild 'guild' (1234): "
        "OSError('disk full')"
    )


def test_a_temp_file_that_cannot_be_opened_is_a_failed_write(
    backup, capsys, save
):
    _tmp_path(backup).mkdir()

    save(backup, _playlist())

    assert len(capsys.readouterr().err.strip().splitlines()) == 1
    assert backup.load() is None


def test_a_queue_that_cannot_be_serialised_logs_a_traceback(
    backup, capsys, save
):
    save(backup, _playlist())
    playlist = Playlist()
    song = _full_song()
    song.download_info = {"id": object()}
    playlist.add(song)

    save(backup, playlist)

    assert_logged_with_traceback(
        capsys.readouterr().err,
        "Queue backup write failed in guild 'guild' (1234): TypeError",
    )
    assert list(backup.load().names) == ["Played", "Full"]
    assert not _tmp_path(backup).exists()


def test_a_song_that_is_no_song_logs_a_traceback(backup, capsys, save):
    playlist = Playlist()
    playlist.add(None)

    save(backup, playlist)

    assert_logged_with_traceback(
        capsys.readouterr().err, "Queue backup write failed in guild"
    )
    assert backup.load() is None


class _WatchedInfo(dict):
    """Download info recording the thread that serialises it."""

    def __init__(self, threads):
        super().__init__(id="watched")
        self._threads = threads

    def items(self):
        self._threads.append(threading.get_ident())
        return super().items()


@pytest.fixture
def write_threads(monkeypatch):
    """(a playlist to save, the threads that serialised it, the threads
    that put a file in place)."""
    serialised, replaced = [], []
    replace = os.replace

    def recording(*args):
        replaced.append(threading.get_ident())
        replace(*args)

    monkeypatch.setattr(os, "replace", recording)
    song = _bare_song()
    song.download_info = _WatchedInfo(serialised)
    playlist = Playlist()
    playlist.add(song)
    return playlist, serialised, replaced


def test_with_a_loop_running_a_save_serialises_and_writes_off_its_thread(
    backup, write_threads
):
    playlist, serialised, replaced = write_threads

    run(_save_and_flush(backup, playlist))

    # run() runs the loop in this thread
    assert len(replaced) == 1
    assert threading.get_ident() not in serialised + replaced
    assert set(serialised) == set(replaced)


def test_with_no_loop_running_a_save_writes_in_the_calling_thread(
    backup, write_threads
):
    playlist, serialised, replaced = write_threads

    backup.save(playlist)

    assert set(serialised) == set(replaced) == {threading.get_ident()}


def _names(*names):
    """A playlist told apart by its track names."""
    playlist = Playlist()
    for name in names:
        playlist.add_name(name)
    return playlist


def _written_names(backup):
    """The track names in the file itself, whatever load() answers."""
    return json.loads(backup.path.read_text(encoding="utf-8"))["names"]


def test_a_save_is_the_state_at_the_call(backup, held_write):
    playlist = _playlist()

    async def scenario():
        backup.save(playlist)
        song = playlist.playque[0]
        song.title = "changed"
        song.saved_entry = None
        song.download_info = None
        playlist.playque.clear()
        playlist.add_name("later")
        playlist.loop = LoopMode.OFF
        held_write.release()
        await backup.flush()

    run(scenario())

    assert json.loads(backup.path.read_text(encoding="utf-8")) == RECORD


def test_only_the_latest_save_during_a_held_write_is_written_next(
    backup, held_write
):
    backup.path.write_text(json.dumps(RECORD), encoding="utf-8")

    async def scenario():
        backup.save(_names("first"))
        await held_write.reached()
        backup.save(_names("second"))
        backup.save(_names("third"))
        during = _written_names(backup)
        held_write.release()
        await backup.flush()
        return during

    assert run(scenario()) == ["Played", "Full"]
    written = [json.loads(content)["names"] for content in held_write.written]
    assert written == [["first"], ["third"]]
    assert _written_names(backup) == ["third"]


def test_load_answers_from_the_newest_unfinished_save(backup, held_write):
    playlist = _playlist()

    async def scenario():
        backup.save(playlist)
        await held_write.reached()
        writing = backup.load()
        backup.save(_names("waiting"))
        waiting = backup.load()
        held_write.release()
        return writing, waiting

    writing, waiting = run(scenario())

    full, _ = writing.queue
    assert _fields(full) == _fields(_full_song())
    assert full.download_info is not playlist.playque[0].download_info
    assert writing.loop is LoopMode.ALL
    assert list(waiting.names) == ["waiting"]


@pytest.mark.parametrize(
    "error", [OSError("disk full"), RuntimeError("a bug")]
)
def test_a_save_waiting_behind_a_failed_write_still_reaches_the_disk(
    backup, held_write, error
):
    async def scenario():
        held_write.error = error
        backup.save(_names("failed"))
        await held_write.reached()
        backup.save(_names("waiting"))
        held_write.release()
        await backup.flush()

    run(scenario())

    assert _written_names(backup) == ["waiting"]


def test_a_cancelled_flush_ends_only_its_own_wait(backup, held_write):
    async def scenario():
        backup.save(_names("held"))
        await held_write.reached()
        backup.save(_names("waiting"))
        flush = asyncio.ensure_future(backup.flush())
        await asyncio.sleep(0)
        flush.cancel()
        with pytest.raises(asyncio.CancelledError):
            await flush
        held_write.release()
        await backup.flush()

    run(scenario())

    written = [json.loads(content)["names"] for content in held_write.written]
    assert written == [["held"], ["waiting"]]
    assert _written_names(backup) == ["waiting"]


def test_two_backups_of_one_guild_never_overlap_their_writes(
    backup, monkeypatch, capsys
):
    other = QueueBackup(1234, "'guild' (1234)")
    events = []
    replace = os.replace

    def synced(_fd):
        events.append(threading.get_ident())
        # lets the other writer run between this one's open and replace
        os.sched_yield()

    def replaced(*args):
        events.append(threading.get_ident())
        replace(*args)

    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(os, "replace", replaced)

    async def scenario():
        for _ in range(20):
            backup.save(_playlist())
            other.save(_playlist())
            await asyncio.gather(backup.flush(), other.flush())

    run(scenario())

    # each write's sync is followed by its own replace
    assert len(events) == 2 * 2 * 20
    assert events[::2] == events[1::2]
    assert capsys.readouterr().err == ""
    assert json.loads(backup.path.read_text(encoding="utf-8")) == RECORD


def test_a_write_held_by_another_backup_does_not_block_the_loop(
    backup, held_write
):
    other = QueueBackup(1234, "'guild' (1234)")

    async def scenario():
        backup.save(_names("first"))
        await held_write.reached()
        # only this loop releases the held write, so a save or load
        # that waited for it here would fail it
        other.save(_names("second"))
        answer = other.load()
        held_write.release()
        await backup.flush()
        await other.flush()
        return answer

    assert list(run(scenario()).names) == ["second"]
    assert _written_names(backup) == ["second"]


def _end_a_loop_with_a_snapshot_waiting(backup, held_write):
    """Ends an event loop while "written" is being written and
    "waiting" waits behind it."""

    async def release_as_the_loop_ends():
        try:
            await asyncio.Event().wait()
        finally:
            # every task of the loop, the writer too, is cancelled by now
            held_write.release()

    async def scenario():
        backup.save(_names("written"))
        await held_write.reached()
        backup.save(_names("waiting"))
        ending = asyncio.ensure_future(release_as_the_loop_ends())
        await asyncio.sleep(0)
        return ending

    run(scenario())


def test_a_snapshot_waiting_as_its_loop_ends_is_what_load_answers(
    backup, held_write
):
    _end_a_loop_with_a_snapshot_waiting(backup, held_write)

    assert _written_names(backup) == ["written"]
    assert list(backup.load().names) == ["waiting"]


def test_a_flush_on_a_new_loop_writes_the_snapshot_left_waiting(
    backup, held_write
):
    _end_a_loop_with_a_snapshot_waiting(backup, held_write)

    run(backup.flush())

    assert _written_names(backup) == ["waiting"]


def test_a_save_after_the_loop_ended_writes_its_newer_snapshot(
    backup, held_write, save
):
    _end_a_loop_with_a_snapshot_waiting(backup, held_write)

    save(backup, _names("newer"))

    assert _written_names(backup) == ["newer"]
    assert list(backup.load().names) == ["newer"]


def test_a_loop_closed_under_the_writer_leaves_its_snapshot_waiting(
    backup, held_write
):
    async def scenario():
        backup.save(_names("written"))
        await held_write.reached()
        backup.save(_names("waiting"))

    loop = asyncio.new_event_loop()
    # unlike run(), this cancels nothing: the writer task never ends
    loop.run_until_complete(scenario())  # unbounded: bounded by reached()
    loop.close()
    held_write.release()

    run(backup.flush())

    assert _written_names(backup) == ["waiting"]


def test_a_write_whose_thread_cannot_start_is_a_failed_write(backup, capsys):
    backup.save(_names("previous"))

    async def scenario():
        executor = ThreadPoolExecutor()
        executor.shutdown()
        asyncio.get_running_loop().set_default_executor(executor)
        await _save_and_flush(backup, _names("lost"))

    run(scenario())

    assert_logged_with_traceback(
        capsys.readouterr().err, "Queue backup write failed in guild"
    )
    assert list(backup.load().names) == ["previous"]
