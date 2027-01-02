"""Which files of an album folder the index build admits as tracks."""

from pathlib import Path

import pytest

from config import config
from musicbot import library


@pytest.fixture
def add_files(tmp_path, monkeypatch):
    """add_files(artist, album, *names) fills an album folder of the
    configured library with empty files and returns the folder."""
    root = tmp_path / "lib"
    root.mkdir()

    def add(artist, album, *names):
        folder = root / artist / album
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_bytes(b"")
        return folder

    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(root))
    monkeypatch.setattr(config, "LIBRARY_EXTENSIONS", (".flac",))
    yield add
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", "")
    library.build_index()


def filenames(songs):
    return [song.filename for song in songs]


def test_sidecar_beside_its_track_is_left_out_silently(add_files, capsys):
    add_files("Artist", "Album", "01 Track.flac", "._01 Track.flac")
    index = library.build_index()
    assert filenames(index.songs("Artist", "Album")) == ["01 Track.flac"]
    assert index.sample("Artist", "Album") == (
        "Artist",
        "Album",
        "01 Track.flac",
    )
    assert "._01 Track.flac" not in capsys.readouterr().err


def test_album_of_only_sidecars_is_absent_with_its_artist(add_files):
    add_files("Mixed", "Real", "01 Track.flac")
    add_files("Mixed", "Sidecars", "._01 Track.flac", "._02 Track.flac")
    add_files("Only Sidecars", "Album", "._01 Track.flac")
    index = library.build_index()
    assert {artist: index.albums(artist) for artist in index.artists()} == {
        "Mixed": ("Real",)
    }


def test_only_entries_named_like_tracks_are_statted(add_files, monkeypatch):
    album = add_files(
        "Artist",
        "Album",
        "._01 Track.flac",
        "01 Track.flac",
        "02 Track.flac",
        "cover.jpg",
    )
    statted = []
    original = Path.is_file

    def recording_is_file(self, *a, **kw):
        statted.append(self)
        return original(self, *a, **kw)

    monkeypatch.setattr(Path, "is_file", recording_is_file)
    library.build_index()
    assert sorted(statted) == [
        album / "01 Track.flac",
        album / "02 Track.flac",
    ]


def test_dot_prefixed_track_that_is_no_sidecar_is_indexed(add_files):
    add_files("Artist", "Album", "...Intro.flac", ".Hidden.flac")
    index = library.build_index()
    assert filenames(index.songs("Artist", "Album")) == [
        "...Intro.flac",
        ".Hidden.flac",
    ]


def test_songs_come_out_in_file_name_order(add_files):
    add_files("Artist", "Album", "03 A.flac", "01 C.flac", "02 B.flac")
    index = library.build_index()
    assert filenames(index.songs("Artist", "Album")) == [
        "01 C.flac",
        "02 B.flac",
        "03 A.flac",
    ]


def test_upper_case_extension_is_indexed(add_files):
    add_files("Artist", "Album", "01 Track.FLAC")
    index = library.build_index()
    assert filenames(index.songs("Artist", "Album")) == ["01 Track.FLAC"]
