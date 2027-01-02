"""The browse session's draw protocol, without Discord.

Synchronous throughout, like the cursor's tests.
"""

from musicbot import library, library_browse, library_session
from musicbot.library_metadata import ArtInfo, Enrichment
from musicbot.library_session import BrowseSession, stat_fields
from helpers import (
    imported_names,
    imported_roots,
    type_checking_imports,
    utf16_units,
)
from library_fakes import external_stats, library_index, library_song

INDEX = library_index(
    {
        "Radiohead": {
            "OK Computer": [library_song("Airbag", year=1997, genre="Rock")],
            "Kid A": [library_song("Zoo")],
        },
        "The Beatles": {"Abbey Road": [library_song("Come Together")]},
        "Aphex Twin": {"Drukqs": [library_song("Avril")]},
    }
)


def session(index=INDEX, page_size=2):
    return BrowseSession(index, page_size)


def entered_artist(page_size=2):
    """A session just moved to Radiohead, and the move that did it."""
    s = session(page_size=page_size)
    return s, s.descend("Radiohead")


def entered_album():
    """A session just moved to OK Computer, and the move that did it."""
    s, _ = entered_artist()
    return s, s.descend("OK Computer")


def at_artist():
    return entered_artist()[0]


def at_album():
    return entered_album()[0]


EMBEDDED = Enrichment(
    stats=None, art=ArtInfo(url=None, data=b"png", extension="png")
)
URL = Enrichment(
    stats=None,
    art=ArtInfo(url="http://x/y.jpg", data=None, extension=None),
)


class TestLevelChange:
    def test_descend_enters_the_level_with_a_token_it_accepts(self):
        s, move = entered_artist()
        assert move.changed_level is True
        assert move.track is None
        assert s.scope() == ("Radiohead", None)
        assert s.offer_enrichment(move.token, URL) is True
        assert s.frame().thumbnail == "http://x/y.jpg"

    def test_back_enters_the_level_above_with_a_token_it_accepts(self):
        s = at_album()
        move = s.back()
        assert move.changed_level is True
        assert move.track is None
        assert s.scope() == ("Radiohead", None)
        assert s.offer_enrichment(move.token, URL) is True

    def test_level_change_clears_the_drawn_enrichment(self):
        s, artist = entered_artist()
        s.offer_enrichment(
            artist.token,
            Enrichment(stats=external_stats(listeners=5000), art=EMBEDDED.art),
        )
        assert s.frame().attachment is not None
        s.descend("Kid A")
        f = s.frame()
        assert f.thumbnail is None and f.attachment is None
        assert "Listeners" not in dict(f.fields)

    def test_back_clears_the_drawn_enrichment(self):
        s, album = entered_album()
        s.offer_enrichment(album.token, EMBEDDED)
        s.back()
        f = s.frame()
        assert f.thumbnail is None and f.attachment is None


class TestMoveOnTheSameLevel:
    def test_back_at_the_root_changes_nothing(self):
        s = session()
        s.page_by(1)
        before = s.position(), s.frame()
        move = s.back()
        assert move.changed_level is False
        assert move.track is None
        assert move.token is None
        assert (s.position(), s.frame()) == before
        move.undo()
        assert (s.position(), s.frame()) == before

    def test_track_pick_reports_the_track_and_changes_nothing(self):
        songs = [library_song("Airbag"), library_song("Lucky")]
        index = library_index({"Radiohead": {"OK Computer": songs}})
        s = session(index, page_size=1)
        s.descend("Radiohead")
        album = s.descend("OK Computer")
        s.offer_enrichment(album.token, URL)
        s.page_by(1)
        before = s.position(), s.frame()
        move = s.descend("Lucky.flac")
        assert move.changed_level is False
        assert move.track == ("Radiohead", "OK Computer", "Lucky.flac")
        assert move.token is None
        assert (s.position(), s.frame()) == before
        move.undo()
        assert (s.position(), s.frame()) == before

    def test_page_turn_reports_no_level_change(self):
        s, artist = entered_artist(page_size=1)
        move = s.page_by(1)
        assert move.changed_level is False
        assert move.track is None
        assert move.token is None
        assert s.position().page == 1
        assert s.offer_enrichment(artist.token, URL) is True

    def test_clamped_page_turn_is_still_a_move(self):
        s, _ = entered_artist(page_size=1)
        s.page_by(1)
        move = s.page_by(5)
        assert move.changed_level is False
        assert move.track is None
        assert move.token is None
        assert s.position().page == 1
        move.undo()
        assert s.position().page == 1


class TestUndo:
    def test_back_undone_restores_position_and_enrichment(self):
        s, album = entered_album()
        s.offer_enrichment(album.token, URL)
        s.back().undo()
        assert s.position() == ("Radiohead", "OK Computer", 0)
        assert s.frame().thumbnail == "http://x/y.jpg"

    def test_level_change_undone_restores_position_and_enrichment(self):
        s, artist = entered_artist(page_size=1)
        assert s.offer_enrichment(artist.token, URL)
        s.page_by(1)
        move = s.descend("Kid A")
        move.undo()
        assert s.position() == ("Radiohead", None, 1)
        assert s.frame().thumbnail == "http://x/y.jpg"

    def test_page_turn_undone_keeps_the_drawn_enrichment(self):
        s, artist = entered_artist(page_size=1)
        s.offer_enrichment(artist.token, URL)
        s.page_by(1).undo()
        assert s.position() == ("Radiohead", None, 0)
        assert s.frame().thumbnail == "http://x/y.jpg"

    def test_page_turn_undone_keeps_an_enrichment_taken_after_it(self):
        s, artist = entered_artist(page_size=1)
        move = s.page_by(1)
        s.offer_enrichment(artist.token, URL)
        move.undo()
        assert s.position() == ("Radiohead", None, 0)
        assert s.frame().thumbnail == "http://x/y.jpg"


class TestStaleness:
    def test_stale_enrichment_is_dropped(self):
        s, artist = entered_artist()
        s.descend("Kid A")
        assert s.offer_enrichment(artist.token, URL) is False
        assert s.frame().thumbnail is None

    def test_undone_level_change_still_drops_earlier_token(self):
        s, artist = entered_artist()
        s.descend("Kid A").undo()
        assert s.offer_enrichment(artist.token, URL) is False
        assert s.frame().thumbnail is None


class TestAttachments:
    def test_change_until_landed_then_not(self):
        s, artist = entered_artist()
        s.offer_enrichment(artist.token, EMBEDDED)
        f = s.frame()
        assert f.attachments_change is True
        assert f.attachment.key == "Radiohead/None.png"
        assert f.thumbnail == "cover.png"
        s.landed(f)
        assert s.frame().attachments_change is False

    def test_failed_edit_leaves_the_key_unchanged(self):
        s, artist = entered_artist()
        s.offer_enrichment(artist.token, EMBEDDED)
        s.frame()  # edit failed: landed() not called
        assert s.frame().attachments_change is True

    def test_page_turn_repairs_a_failed_enrichment_edit(self):
        # page_size=1 makes Radiohead's two albums two pages
        s, artist = entered_artist(page_size=1)
        s.landed(s.frame())
        s.offer_enrichment(artist.token, EMBEDDED)
        # enrichment edit failed, then the user turns a real page
        s.page_by(1)
        assert s.position().page == 1
        f = s.frame()
        assert f.attachments_change is True
        assert f.attachment.key == "Radiohead/None.png"

    def test_leaving_an_attached_level_changes_the_attachment(self):
        s, artist = entered_artist()
        s.offer_enrichment(artist.token, EMBEDDED)
        s.landed(s.frame())
        s.back()
        f = s.frame()
        assert f.attachments_change is True and f.attachment is None
        s.landed(f)
        assert s.frame().attachments_change is False

    def test_url_art_needs_no_attachment(self):
        s, artist = entered_artist()
        s.offer_enrichment(artist.token, URL)
        f = s.frame()
        assert f.attachment is None and f.attachments_change is False


class TestFrameText:
    def test_root(self):
        f = session().frame()
        assert f.title == "\U0001f464 Artists"
        assert f.footer is None
        assert f.description is None
        assert f.fields == (
            ("Artists", "3"),
            ("Albums", "4"),
            ("Songs", "4"),
        )
        assert f.queue is None
        assert f.entries == ["Aphex Twin", "Radiohead"]
        assert f.show_next and not f.show_prev

    def test_artist(self):
        f = at_artist().frame()
        assert f.title == "\U0001f464 Radiohead"
        assert f.footer == "Artists › \U0001f464 Radiohead"
        assert f.queue == (
            "Queue this Artist",
            "browse: entire discography of Radiohead",
        )
        assert f.kind == "album"
        assert dict(f.fields)["Albums"] == "2"
        assert f.description == "*Rock*"

    def test_album(self):
        f = at_album().frame()
        assert f.title == "\U0001f4bf OK Computer"
        assert f.footer == ("\U0001f464 Radiohead › \U0001f4bf OK Computer")
        assert f.queue == (
            "Queue this Album",
            "browse: entire album Radiohead - OK Computer",
        )
        assert f.kind == "song"
        assert f.labels == ["Airbag"]
        assert dict(f.fields)["Year"] == "1997"
        assert f.description == "*Rock*"

    def test_enrichment_tags_override_genres(self):
        s, album = entered_album()
        s.offer_enrichment(
            album.token,
            Enrichment(
                stats=external_stats(
                    listeners=1500, tags=("a", "b"), popularity=80
                ),
                art=None,
            ),
        )
        f = s.frame()
        assert f.description == "*a · b*"
        assert dict(f.fields)["Listeners"] == "1.5K"
        assert dict(f.fields)["Popularity"] == "80/100"

    def test_long_names_are_trimmed(self):
        name = "x" * 300
        s = session(library_index({name: {name: [library_song("s")]}}))
        s.descend(name)
        f = s.frame()
        assert f.title == "\U0001f464 " + "x" * 252 + "…"
        s.descend(name)
        assert s.frame().title == "\U0001f4bf " + "x" * 252 + "…"

    def test_empty_level(self):
        f = session(library_index({})).frame()
        assert f.empty is True
        assert f.fields == () and f.description is None
        assert f.entries == []


class TestStatFieldBuilder:
    def _screen(self, **kw):
        base = dict(
            entries=["e"],
            labels=["e"],
            kind="artist",
            scope=(None, None),
            counts=None,
            stats=None,
        )
        base.update(kw)
        return library_browse.Screen(**base)

    def test_root_kind_selects_the_counts_fields(self):
        screen = self._screen(counts=(1, 2, 3))
        assert stat_fields(screen, None) == [
            ("Artists", "1"),
            ("Albums", "2"),
            ("Songs", "3"),
        ]

    def test_album_kind_selects_the_artist_level_fields(self):
        stats = library.LevelStats(2, 5, None, None, None, (), None, ())
        screen = self._screen(kind="album", scope=("A", None), stats=stats)
        assert stat_fields(screen, None) == [
            ("Albums", "2"),
            ("Tracks", "5"),
        ]

    def test_song_kind_selects_the_album_level_fields(self):
        stats = library.LevelStats(1, 5, None, None, None, (), None, ())
        screen = self._screen(kind="song", scope=("A", "B"), stats=stats)
        assert stat_fields(screen, None) == [("Tracks", "5")]


class TestTheSeam:
    def test_public_methods_are_pinned(self):
        public = {n for n in vars(BrowseSession) if not n.startswith("_")}
        assert public == {
            "descend",
            "back",
            "page_by",
            "offer_enrichment",
            "position",
            "scope",
            "tracks",
            "frame",
            "landed",
        }

    def test_imports_are_pinned(self):
        names = imported_names(library_session, skip_type_checking=True)
        assert {n for n in names if n.startswith("musicbot")} == {
            "musicbot",
            "musicbot.library",
            "musicbot.library_browse",
            "musicbot.library_display",
        }
        assert imported_roots(library_session, skip_type_checking=True) == {
            "typing",
            "musicbot",
        }
        # and the one allowed exception really is TYPE_CHECKING-only,
        # and is all that block holds
        assert type_checking_imports(library_session) == [
            "from musicbot import library_metadata"
        ]


class TestTrimAndFormat:
    def test_non_bmp_title_fits_the_embed_title_limit(self):
        name = "x" + "\U0001f600" * 255
        s = session(library_index({name: {"Album": [library_song("S")]}}))
        s.descend(name)
        title = s.frame().title
        assert utf16_units(title) <= 256
        assert title.endswith("…")

    def test_footer_breadcrumb_is_not_trimmed(self):
        name = "x" * 255
        s = session(library_index({name: {"Album": [library_song("S")]}}))
        s.descend(name)
        assert name in s.frame().footer

    def test_count_rounds_before_choosing_unit(self):
        def listeners(value):
            s, album = entered_album()
            s.offer_enrichment(
                album.token,
                Enrichment(
                    stats=external_stats(listeners=value),
                    art=None,
                ),
            )
            return dict(s.frame().fields)["Listeners"]

        assert [
            listeners(v)
            for v in (999, 1_500, 999_949, 999_950, 1_204_338_291, 999_999_999)
        ] == ["999", "1.5K", "999.9K", "1M", "1.2B", "1B"]


class TestNarrowReads:
    def test_scope_at_each_level(self):
        assert session().scope() == (None, None)
        assert at_artist().scope() == ("Radiohead", None)
        assert at_album().scope() == ("Radiohead", "OK Computer")

    def test_tracks_delegates_to_the_cursor(self):
        files = [f for _, _, f in at_album().tracks()]

        assert files == ["Airbag.flac"]
