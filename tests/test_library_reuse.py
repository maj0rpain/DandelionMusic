"""A rebuild of the library index reads the tags only of new and changed
files and reuses the previous build's song for every other one."""

import os
from pathlib import Path

import pytest

from config import config
from musicbot import library
from musicbot.audiotags import AudioTags

NO_TAGS = AudioTags(*[None] * len(AudioTags._fields))
# Modification times, in nanoseconds, a whole minute apart so that no
# filesystem's timestamp granularity merges them.
OLD = 1_700_000_000_000_000_000
NEW = OLD + 60_000_000_000


class RecordingReader:
    """Stands in for read_tags: records each path it is asked for and
    titles it "<stem> <edition>", so a song made by an earlier build
    shows by the edition in its title. `tags` overrides the answer for a
    file name; `during_read`, when set, is called with each path."""

    def __init__(self):
        self.reads = []
        self.edition = "v1"
        self.tags = {}
        self.during_read = None

    def __call__(self, path):
        self.reads.append(path)
        if self.during_read is not None:
            self.during_read(path)
        titled = NO_TAGS._replace(title=f"{path.stem} {self.edition}")
        return self.tags.get(path.name, titled)

    def start_edition(self, edition):
        """Forget the reads so far and title from now on with
        `edition`."""
        self.reads = []
        self.edition = edition


@pytest.fixture
def reader(monkeypatch):
    recording = RecordingReader()
    monkeypatch.setattr(library, "read_tags", recording)
    return recording


def write_track(path, data=b"audio", mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    set_mtime(path, mtime)


def set_mtime(path, mtime):
    os.utime(path, ns=(mtime, mtime))


@pytest.fixture
def album(tmp_path, monkeypatch):
    """The folder of an album holding 01.flac, 02.flac and 03.flac, in a
    library that is configured as the music library."""
    root = tmp_path / "lib"
    folder = root / "Artist" / "Album"
    for name in ("02.flac", "03.flac", "01.flac"):
        write_track(folder / name)
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(root))
    monkeypatch.setattr(config, "LIBRARY_EXTENSIONS", (".flac",))
    yield folder
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", "")
    library.build_index()


def titles(index):
    return [song.title for song in index.songs("Artist", "Album")]


def test_an_unchanged_tree_is_rebuilt_without_reading_tags(album, reader):
    first = library.build_index()
    reader.start_edition("v2")
    second = library.build_index()
    assert reader.reads == []
    assert second.artists() == first.artists()
    assert second.albums("Artist") == first.albums("Artist")
    assert second.songs("Artist", "Album") == first.songs("Artist", "Album")
    assert titles(second) == ["01 v1", "02 v1", "03 v1"]


def test_a_file_with_a_new_modification_time_is_read_again(album, reader):
    library.build_index()
    reader.start_edition("v2")
    set_mtime(album / "02.flac", NEW)
    index = library.build_index()
    assert reader.reads == [album / "02.flac"]
    assert titles(index) == ["01 v1", "02 v2", "03 v1"]


def test_a_file_with_a_new_size_is_read_again(album, reader):
    library.build_index()
    reader.start_edition("v2")
    write_track(album / "02.flac", data=b"longer audio", mtime=OLD)
    index = library.build_index()
    assert reader.reads == [album / "02.flac"]
    assert titles(index) == ["01 v1", "02 v2", "03 v1"]


def test_a_file_whose_tag_read_yielded_nothing_is_read_again(album, reader):
    reader.tags["02.flac"] = NO_TAGS
    first = library.build_index()
    assert titles(first) == ["01 v1", "02", "03 v1"]
    reader.start_edition("v2")
    del reader.tags["02.flac"]
    second = library.build_index()
    assert reader.reads == [album / "02.flac"]
    assert titles(second) == ["01 v1", "02 v2", "03 v1"]


def test_a_file_with_some_tag_but_no_title_is_remembered(album, reader):
    reader.tags["02.flac"] = NO_TAGS._replace(duration=180)
    library.build_index()
    reader.start_edition("v2")
    index = library.build_index()
    assert reader.reads == []
    song = index.songs("Artist", "Album")[1]
    assert (song.title, song.duration) == ("02", 180)


def fail_stat_outside_is_file(patch, bad):
    """Path.stat raises for `bad`, except when Path.is_file makes the
    call, so the walk's own file check still passes."""
    original_stat = Path.stat
    original_is_file = Path.is_file
    checking = []

    def is_file(self, *args, **kwargs):
        checking.append(self)
        try:
            return original_is_file(self, *args, **kwargs)
        finally:
            checking.pop()

    def stat(self, *args, **kwargs):
        if self == bad and not checking:
            raise PermissionError(13, "Permission denied", str(self))
        return original_stat(self, *args, **kwargs)

    patch.setattr(Path, "is_file", is_file)
    patch.setattr(Path, "stat", stat)


def test_a_file_whose_fingerprint_stat_fails_is_indexed_and_read_again(
    album, reader, monkeypatch, capsys
):
    with monkeypatch.context() as patch:
        fail_stat_outside_is_file(patch, album / "02.flac")
        first = library.build_index()
    assert titles(first) == ["01 v1", "02 v1", "03 v1"]
    assert capsys.readouterr().err == ""
    reader.start_edition("v2")
    second = library.build_index()
    assert reader.reads == [album / "02.flac"]
    assert titles(second) == ["01 v1", "02 v2", "03 v1"]


def test_an_added_file_is_the_only_one_read(album, reader):
    library.build_index()
    reader.start_edition("v2")
    write_track(album / "04.flac")
    index = library.build_index()
    assert reader.reads == [album / "04.flac"]
    assert titles(index) == ["01 v1", "02 v1", "03 v1", "04 v2"]


def test_a_removed_file_leaves_the_index_and_is_read_when_put_back(
    album, reader
):
    library.build_index()
    (album / "02.flac").unlink()
    assert titles(library.build_index()) == ["01 v1", "03 v1"]
    reader.start_edition("v3")
    write_track(album / "02.flac")
    index = library.build_index()
    assert reader.reads == [album / "02.flac"]
    assert titles(index) == ["01 v1", "02 v3", "03 v1"]


def test_a_same_named_file_under_another_root_is_read(
    album, reader, tmp_path, monkeypatch
):
    library.build_index()
    reader.start_edition("v2")
    other = tmp_path / "other"
    write_track(other / "Artist" / "Album" / "01.flac")
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(other))
    index = library.build_index()
    assert reader.reads == [other / "Artist" / "Album" / "01.flac"]
    assert titles(index) == ["01 v2"]


@pytest.mark.parametrize(
    "old, new",
    [
        ("Artist/Album/02.flac", "Artist/Album/2.flac"),
        ("Artist/Album", "Artist/Renamed"),
        ("Artist", "Renamed"),
    ],
    ids=["file", "album", "artist"],
)
def test_renamed_files_are_read_under_their_new_name(
    album, reader, tmp_path, old, new
):
    root = tmp_path / "lib"
    library.build_index()
    before = set(root.rglob("*.flac"))
    reader.start_edition("v2")
    (root / old).rename(root / new)
    renamed = set(root.rglob("*.flac")) - before
    index = library.build_index()
    assert set(reader.reads) == renamed
    read_again = {
        root / artist / album_name / song.filename
        for artist in index.artists()
        for album_name in index.albums(artist)
        for song in index.songs(artist, album_name)
        if song.title.endswith("v2")
    }
    assert read_again == renamed


def test_a_symlinked_track_is_read_again_when_its_target_changed(
    album, reader, tmp_path
):
    target = tmp_path / "elsewhere.flac"
    write_track(target)
    (album / "04.flac").symlink_to(target)
    library.build_index()
    reader.start_edition("v2")
    set_mtime(target, NEW)
    index = library.build_index()
    assert reader.reads == [album / "04.flac"]
    assert titles(index) == ["01 v1", "02 v1", "03 v1", "04 v2"]


def test_a_file_rewritten_during_its_tag_read_is_read_again(album, reader):
    def rewrite(path):
        if path.name == "02.flac":
            write_track(path, mtime=NEW)

    reader.during_read = rewrite
    library.build_index()
    reader.during_read = None
    reader.start_edition("v2")
    index = library.build_index()
    assert reader.reads == [album / "02.flac"]
    assert titles(index) == ["01 v1", "02 v2", "03 v1"]


def test_a_build_that_raises_leaves_reuse_as_it_was(album, reader):
    library.build_index()
    set_mtime(album / "01.flac", NEW)
    set_mtime(album / "03.flac", NEW)

    def fail_on_the_last_file(path):
        if path.name == "03.flac":
            raise RuntimeError("walk failed")

    reader.during_read = fail_on_the_last_file
    with pytest.raises(RuntimeError):
        library.build_index()
    reader.during_read = None
    reader.start_edition("v3")
    index = library.build_index()
    assert reader.reads == [album / "01.flac", album / "03.flac"]
    assert titles(index) == ["01 v3", "02 v1", "03 v3"]


def test_a_build_with_no_usable_library_forgets_every_file(
    album, reader, tmp_path, monkeypatch
):
    library.build_index()
    with monkeypatch.context() as patch:
        patch.setattr(config, "MUSIC_LIBRARY_PATH", str(tmp_path / "gone"))
        assert not library.build_index()
    reader.start_edition("v3")
    index = library.build_index()
    assert titles(index) == ["01 v3", "02 v3", "03 v3"]


def test_a_build_that_reuses_every_song_raises_the_generation(album, reader):
    library.build_index()
    before = library.current().generation
    reader.start_edition("v2")
    library.build_index()
    assert reader.reads == []
    assert library.current().generation == before + 1
