"""The library index object: what it answers about its artists, albums
and songs, in which order, and that no holder can change it."""

import threading

import pytest

from musicbot import library
from musicbot.library import LevelStats, SearchResult
from helpers import run
from library_fakes import library_index, library_song

# "Kid A" is given after "OK Computer", and its filename order and its
# title order disagree.
INDEX = library_index(
    {
        "The Beatles": {"Abbey Road": [library_song("Come Together")]},
        "Radiohead": {
            "OK Computer": [
                library_song("Airbag", filename="01 - Airbag.flac"),
                library_song("Karma Police", filename="02 - Karma.flac"),
            ],
            "Kid A": [
                library_song("Zoo", filename="01 - Zoo.flac"),
                library_song("Apple", filename="02 - Apple.flac"),
            ],
        },
        "aphex twin": {"Drukqs": [library_song("Avril 14th")]},
    }
)

EMPTY_ALBUM_STATS = LevelStats(None, 0, None, None, None, (), None, ())
EMPTY_ARTIST_STATS = EMPTY_ALBUM_STATS._replace(albums=0)


class TestNames:
    def test_artists_come_back_in_casefold_order(self):
        assert INDEX.artists() == ("aphex twin", "Radiohead", "The Beatles")

    def test_albums_come_back_in_casefold_order(self):
        index = library_index(
            {"X": {"b": [library_song("1")], "A": [library_song("2")]}}
        )
        assert index.albums("X") == ("A", "b")

    def test_songs_keep_the_order_given(self):
        songs = INDEX.songs("Radiohead", "Kid A")
        assert [song.title for song in songs] == ["Zoo", "Apple"]

    def test_a_missing_artist_has_no_albums_and_no_songs(self):
        assert INDEX.albums("Nobody") == ()
        assert INDEX.songs("Nobody", "Kid A") == ()

    def test_a_missing_album_has_no_songs(self):
        assert INDEX.songs("Radiohead", "Nope") == ()


class TestTruthiness:
    def test_an_index_with_no_artists_is_falsy(self):
        assert not library_index({})

    def test_an_index_with_an_artist_is_truthy(self):
        assert library_index({"A": {"B": [library_song("t")]}})


class TestImmutability:
    def test_changing_the_mapping_afterwards_changes_no_answer(self):
        songs = [library_song("one")]
        albums = {"Album": songs}
        artists = {"Artist": albums}
        index = library_index(artists)
        songs.append(library_song("two"))
        albums["Later"] = [library_song("three")]
        artists["Newcomer"] = {}
        assert index.artists() == ("Artist",)
        assert index.albums("Artist") == ("Album",)
        assert index.songs("Artist", "Album") == (library_song("one"),)
        assert index.counts() == (1, 1, 1)

    @pytest.mark.parametrize("name", ["root", "generation", "brand_new"])
    def test_assigning_an_attribute_raises(self, name):
        with pytest.raises(AttributeError):
            setattr(library_index({}), name, 1)


class TestTracks:
    def test_a_song_stands_for_itself(self):
        assert INDEX.tracks("Radiohead", "Kid A", "01 - Zoo.flac") == [
            ("Radiohead", "Kid A", "01 - Zoo.flac")
        ]

    def test_an_album_stands_for_its_own_tracks(self):
        assert INDEX.tracks("Radiohead", "Kid A") == [
            ("Radiohead", "Kid A", "01 - Zoo.flac"),
            ("Radiohead", "Kid A", "02 - Apple.flac"),
        ]

    def test_an_artist_stands_for_the_discography_in_browse_order(self):
        index = library_index(
            {
                "Radiohead": {
                    "OK Computer": [library_song("01 - c")],
                    "kid A": [library_song("01 - d")],
                    "Amnesiac": [
                        library_song("01 - a"),
                        library_song("02 - b"),
                    ],
                }
            }
        )
        assert index.tracks("Radiohead") == [
            ("Radiohead", "Amnesiac", "01 - a.flac"),
            ("Radiohead", "Amnesiac", "02 - b.flac"),
            ("Radiohead", "kid A", "01 - d.flac"),
            ("Radiohead", "OK Computer", "01 - c.flac"),
        ]

    def test_a_missing_scope_has_no_tracks(self):
        assert INDEX.tracks("Nobody") == []
        assert INDEX.tracks("Radiohead", "Nope") == []

    def test_a_song_is_returned_unvalidated(self):
        """Load-bearing: a file deleted since the last index build has
        to reach queue_songs()'s "skipped (file not found)" report,
        which names it and points at `d!lib refresh`. Dropping it here
        would give "Queued 0 song(s)." and no reason why."""
        assert INDEX.tracks("Radiohead", "OK Computer", "deleted.flac") == [
            ("Radiohead", "OK Computer", "deleted.flac")
        ]
        assert INDEX.tracks("Nobody", "Nothing", "gone.flac") == [
            ("Nobody", "Nothing", "gone.flac")
        ]

    def test_a_filename_without_an_album_is_an_error(self):
        """The triple it would build has no album component, so it
        could not name a file."""
        with pytest.raises(ValueError):
            INDEX.tracks("Radiohead", filename="01 - Zoo.flac")


class TestSample:
    def test_the_artist_level_samples_the_first_album_in_browse_order(self):
        assert INDEX.sample("Radiohead", None) == (
            "Radiohead",
            "Kid A",
            "01 - Zoo.flac",
        )

    def test_the_first_album_is_found_case_insensitively(self):
        index = library_index(
            {"X": {"b": [library_song("b1")], "A": [library_song("a1")]}}
        )
        assert index.sample("X", None) == ("X", "A", "a1.flac")

    def test_the_album_level_samples_its_first_track(self):
        assert INDEX.sample("Radiohead", "OK Computer") == (
            "Radiohead",
            "OK Computer",
            "01 - Airbag.flac",
        )

    def test_a_missing_artist_or_album_has_no_sample(self):
        assert INDEX.sample("Nobody", None) is None
        assert INDEX.sample("Nobody", "Kid A") is None
        assert INDEX.sample("Radiohead", "Nope") is None

    def test_an_empty_scope_has_no_sample(self):
        assert library_index({"Empty": {}}).sample("Empty", None) is None
        index = library_index({"E": {"A": []}})
        assert index.sample("E", "A") is None
        assert index.sample("E", None) is None


class TestPath:
    def test_a_track_is_under_the_indexes_own_root(self, tmp_path):
        index = library_index({}, root=tmp_path)
        assert index.root == tmp_path
        assert index.path("A", "B", "t.flac") == (
            tmp_path / "A" / "B" / "t.flac"
        )


class TestStats:
    def test_counts(self):
        assert INDEX.counts() == (3, 4, 6)

    def test_artist_stats_aggregates_albums(self):
        stats = INDEX.stats("Radiohead")
        assert stats.albums == 2
        assert stats.tracks == 4

    def test_album_stats(self):
        assert INDEX.stats("Radiohead", "Kid A").tracks == 2

    def test_a_missing_name_gives_empty_statistics(self):
        assert INDEX.stats("Nobody") == EMPTY_ARTIST_STATS
        assert INDEX.stats("Nobody", "Kid A") == EMPTY_ALBUM_STATS
        assert INDEX.stats("Radiohead", "Nope") == EMPTY_ALBUM_STATS

    def test_every_field_at_both_levels(self):
        def flac(title, **fields):
            return library_song(
                title, bit_depth=16, sample_rate=44100, **fields
            )

        index = library_index(
            {
                "Artist": {
                    "Late": [
                        library_song("a", fmt="MP3", duration=10, year=2001),
                        flac("b", duration=20, year=1999, genre="Pop"),
                        flac("c", duration=30, genre=" Rock "),
                        flac("d", genre="Rock"),
                    ],
                    "Early": [
                        flac("e", duration=5, year=1990, genre="Jazz"),
                        flac("f", genre="Jazz"),
                        flac("g", genre="Jazz"),
                        flac("h", genre="Folk"),
                    ],
                }
            }
        )
        assert index.stats("Artist", "Late") == LevelStats(
            albums=None,
            tracks=4,
            runtime=60,
            year_min=1999,
            year_max=2001,
            formats=("FLAC", "MP3"),
            quality="16-bit / 44.1 kHz",
            genres=("Rock", "Pop"),
        )
        assert index.stats("Artist") == LevelStats(
            albums=2,
            tracks=8,
            runtime=65,
            year_min=1990,
            year_max=2001,
            formats=("FLAC", "MP3"),
            quality="16-bit / 44.1 kHz",
            genres=("Jazz", "Rock", "Pop"),
        )

    def test_equal_counts_keep_the_album_order_given(self):
        index = library_index(
            {
                "Artist": {
                    "Zoo": [
                        library_song("a", fmt="MP3", genre="Rock"),
                        library_song("b", fmt="MP3", genre="Pop"),
                    ],
                    "abc": [
                        library_song("c", fmt="FLAC", genre="Jazz"),
                        library_song("d", fmt="FLAC", genre="Blues"),
                    ],
                }
            }
        )
        stats = index.stats("Artist")
        assert stats.formats == ("MP3", "FLAC")
        assert stats.genres == ("Rock", "Pop", "Jazz")

    def test_quality_prefers_the_common_value(self):
        """A single oddly-encoded bonus track must not decide the
        label."""
        songs = [
            library_song("a", bit_depth=16, sample_rate=44100),
            library_song("b", bit_depth=16, sample_rate=44100),
            library_song("c", bit_depth=24, sample_rate=96000),
        ]
        index = library_index({"A": {"B": songs}})
        assert index.stats("A", "B").quality == "16-bit / 44.1 kHz"

    def test_quality_falls_back_to_bitrate(self):
        songs = [library_song("a", bitrate=320000, fmt="MP3")]
        index = library_index({"A": {"B": songs}})
        assert index.stats("A", "B").quality == "320 kbps"

    def test_quality_is_none_without_stream_info(self):
        assert INDEX.stats("Radiohead", "Kid A").quality is None

    @pytest.mark.parametrize(
        "ask",
        [
            lambda index: index.artists(),
            lambda index: index.albums("Radiohead"),
            lambda index: index.counts(),
            lambda index: index.stats("Radiohead"),
            lambda index: index.stats("Radiohead", "Kid A"),
        ],
        ids=["artists", "albums", "counts", "artist stats", "album stats"],
    )
    def test_asking_twice_hands_back_the_same_object(self, ask):
        assert ask(INDEX) is ask(INDEX)


class TestSearch:
    """The ranking rules themselves are in test_library_search.py."""

    def test_full_ties_keep_the_album_order_given(self):
        index = library_index(
            {
                "Q": {
                    "Zoo": [library_song("Same Title")],
                    "abc": [library_song("Same Title")],
                }
            }
        )
        hits = index.search("same title")
        assert [hit.album for hit in hits] == ["Zoo", "abc"]
        assert [hit.album for hit in index.search("same title", 1)] == ["Zoo"]

    def test_the_coroutine_gives_what_the_method_gives(self):
        hits = run(INDEX.search_async("radiohead", limit=2))
        assert hits == INDEX.search("radiohead", limit=2)
        assert hits[0] == SearchResult(
            "artist", "Radiohead", None, None, "Radiohead", 1.0
        )

    def test_the_coroutine_searches_off_the_event_loop_thread(
        self, monkeypatch
    ):
        threads = []
        search = library.LibraryIndex.search

        def recording_search(self, *args, **kwargs):
            threads.append(threading.get_ident())
            return search(self, *args, **kwargs)

        monkeypatch.setattr(library.LibraryIndex, "search", recording_search)

        async def search_and_name_the_loop_thread():
            await INDEX.search_async("radiohead")
            return threading.get_ident()

        loop_thread = run(search_and_name_the_loop_thread())
        assert len(threads) == 1
        assert threads[0] != loop_thread


def test_the_temporary_functions_answer_as_the_index_does():
    """Temporary (#1581): goes with the free functions and the mapping
    access it covers."""
    scope = ("Radiohead", "Kid A")
    assert library.albums_of(INDEX, "Radiohead") == ["Kid A", "OK Computer"]
    assert library.sample_track(INDEX, *scope) == INDEX.sample(*scope)
    assert library.tracks_for(INDEX, *scope) == INDEX.tracks(*scope)
    assert library.counts(INDEX) == INDEX.counts()
    assert library.artist_stats(INDEX, "Radiohead") == INDEX.stats("Radiohead")
    assert library.album_stats(INDEX, *scope) == INDEX.stats(*scope)
    assert library.search(INDEX, "zoo") == INDEX.search("zoo")
    assert run(library.search_async(INDEX, "zoo")) == INDEX.search("zoo")
    assert list(INDEX) == list(INDEX.keys())
    assert dict(INDEX.items()) == {name: INDEX[name] for name in INDEX}
    assert list(INDEX["Radiohead"]["Kid A"]) == list(INDEX.songs(*scope))
    assert INDEX.get("Nobody", {}) == {}
