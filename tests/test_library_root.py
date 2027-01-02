"""What a build swaps in: the current index, its generation and its
root, which build_index resolves once, off the event loop."""

from pathlib import Path

import pytest

from config import config
from musicbot import library


@pytest.fixture
def root(tmp_path, monkeypatch):
    real = tmp_path / "lib"
    (real / "A" / "B").mkdir(parents=True)
    (real / "A" / "B" / "t.flac").write_bytes(b"")
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(real))
    monkeypatch.setattr(config, "LIBRARY_EXTENSIONS", (".flac",))
    yield real
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", "")
    library.build_index()


def count_resolves(monkeypatch):
    calls = []
    original = Path.resolve

    def resolve(self, *a, **kw):
        calls.append(self)
        return original(self, *a, **kw)

    monkeypatch.setattr(Path, "resolve", resolve)
    return calls


def test_a_track_path_makes_no_resolve_call_after_build(root, monkeypatch):
    index = library.build_index()
    expected = root.resolve() / "A" / "B" / "t.flac"
    calls = count_resolves(monkeypatch)
    path = index.path("A", "B", "t.flac")
    track = library.LocalTrack.of(index, "A", "B", "t.flac")
    assert calls == []
    assert path == expected
    assert (track.uri, track.name) == (expected.as_uri(), "t.flac")


@pytest.mark.parametrize("value", ["", "missing"])
def test_unset_or_not_a_directory_falls_back_to_resolving_the_config_path(
    root, monkeypatch, tmp_path, value
):
    library.build_index()
    target = str(tmp_path / value) if value else value
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", target)
    index = library.build_index()
    assert index.root is None
    assert index.path("A", "B", "t.flac") == (
        Path(target).resolve() / "A" / "B" / "t.flac"
    )


def test_resolve_oserror_during_build_falls_back_to_resolving_the_config_path(
    root, monkeypatch
):
    original = Path.resolve

    def boom(self, *a, **kw):
        raise OSError("stale mount")

    monkeypatch.setattr(Path, "resolve", boom)
    index = library.build_index()
    monkeypatch.setattr(Path, "resolve", original)
    assert index.root is None
    assert index.path("A", "B", "t.flac") == (
        root.resolve() / "A" / "B" / "t.flac"
    )


def test_an_index_with_no_root_follows_the_configured_path(
    root, monkeypatch, tmp_path
):
    library.build_index()
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(other)
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(tmp_path / "gone"))
    index = library.build_index()
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(alias))
    # resolved at the call, not when the index was built
    assert index.path("A", "B", "t.flac") == (
        other.resolve() / "A" / "B" / "t.flac"
    )


def test_an_index_keeps_its_root_after_a_build_under_another(
    root, monkeypatch, tmp_path
):
    earlier = library.build_index()
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(other))
    library.build_index()
    track = ("A", "B", "t.flac")
    assert earlier.path(*track) == root.resolve().joinpath(*track)
    assert library.current().path(*track) == other.resolve().joinpath(*track)


def test_a_build_swaps_in_the_index_it_returns(root):
    before = library.current().generation
    index = library.build_index()
    assert library.current() is index
    assert index.generation == before + 1
    assert index.root == root.resolve()
    assert index.artists() == ("A",)


def test_a_build_that_raises_leaves_the_current_index(root, monkeypatch):
    before = library.build_index()

    def boom(*a, **kw):
        raise RuntimeError("walk failed")

    monkeypatch.setattr(library, "read_tags", boom)
    with pytest.raises(RuntimeError):
        library.build_index()
    assert library.current() is before


def test_the_uri_check_keeps_the_built_root_until_the_next_build(
    root, monkeypatch, tmp_path
):
    other = tmp_path / "other"
    (other / "A" / "B").mkdir(parents=True)
    (other / "A" / "B" / "t.flac").write_bytes(b"")
    library.build_index()
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(other))
    built = root.resolve() / "A" / "B" / "t.flac"
    repointed = other.resolve() / "A" / "B" / "t.flac"
    assert library.track_path_from_uri(built.as_uri()) == built
    assert library.track_path_from_uri(repointed.as_uri()) is None


def test_the_temporary_accessors_read_the_current_index(root):
    """Temporary (#1581): goes with the accessors it covers."""
    index = library.build_index()
    track = ("A", "B", "t.flac")
    assert library.get_index() is index
    assert library.index_generation() == index.generation
    assert library.song_path(*track) == index.path(*track)
    assert library.song_uri(*track) == index.path(*track).as_uri()
