"""QueueBackup over real files under tmp_path: what it writes, what it
reads back, and the migration of the legacy pickle.

`fixtures/legacy_queue_backup.pickle` was written once, by the classes
as they were at commit adc3c3f, before the queue backup became a JSON
record. Never regenerate it: a pickle names its classes by module path,
so its test is the one that fails when one of them is moved or renamed.
"""

import json
import os
import pickle
from datetime import datetime, timedelta, timezone

import pytest

from musicbot.linkutils import SiteTypes
from musicbot.playlist import LoopMode, Playlist
from musicbot.playlists import PlaylistRef, SavedEntry
from musicbot.queue_backup import BackupUnreadable, QueueBackup
from musicbot.settings import SavedPlaylist
from musicbot.song import Song
from helpers import REPO_ROOT, assert_logged_with_traceback

PAGE = "https://example.invalid/full"
STREAM = "https://stream.invalid/full"
STAMP = datetime(2030, 1, 1, 12, 30, tzinfo=timezone(timedelta(hours=2)))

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


def _tmp_path(backup):
    return backup.path.with_name(backup.path.name + ".tmp")


def _fail_replace(monkeypatch, error):
    def failing(*args):
        raise error

    monkeypatch.setattr(os, "replace", failing)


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


def test_a_failed_write_leaves_the_legacy_pickle_loadable(backup, monkeypatch):
    _plant_legacy(backup, _playlist())
    _fail_replace(monkeypatch, OSError("disk full"))

    backup.save(Playlist())

    assert list(backup.load().names) == ["Played", "Full"]


@pytest.mark.parametrize(
    "error", [OSError("disk full"), RuntimeError("a bug")]
)
def test_a_failed_write_keeps_the_previous_file_and_no_temp_file(
    backup, monkeypatch, error
):
    backup.save(_playlist())
    _fail_replace(monkeypatch, error)

    backup.save(Playlist())

    assert json.loads(backup.path.read_text(encoding="utf-8")) == RECORD
    assert not _tmp_path(backup).exists()


def test_an_os_error_write_failure_logs_one_line(backup, monkeypatch, capsys):
    _fail_replace(monkeypatch, OSError("disk full"))

    backup.save(_playlist())

    (line,) = capsys.readouterr().err.strip().splitlines()
    assert line == (
        "Queue backup write failed in guild 'guild' (1234): "
        "OSError('disk full')"
    )


def test_a_temp_file_that_cannot_be_opened_is_a_failed_write(backup, capsys):
    _tmp_path(backup).mkdir()

    backup.save(_playlist())

    assert len(capsys.readouterr().err.strip().splitlines()) == 1
    assert backup.load() is None


def test_a_queue_that_cannot_be_serialised_logs_a_traceback(backup, capsys):
    backup.save(_playlist())
    playlist = Playlist()
    song = _full_song()
    song.download_info = {"id": object()}
    playlist.add(song)

    backup.save(playlist)

    assert_logged_with_traceback(
        capsys.readouterr().err,
        "Queue backup write failed in guild 'guild' (1234): TypeError",
    )
    assert list(backup.load().names) == ["Played", "Full"]
    assert not _tmp_path(backup).exists()


def test_a_song_that_is_no_song_logs_a_traceback(backup, capsys):
    playlist = Playlist()
    playlist.add(None)

    backup.save(playlist)

    assert_logged_with_traceback(
        capsys.readouterr().err, "Queue backup write failed in guild"
    )
    assert backup.load() is None
