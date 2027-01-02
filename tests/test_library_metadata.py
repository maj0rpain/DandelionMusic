"""Library enrichment, driven through a test-built `Enricher`'s
`get_enrichment` over canned responses and real tagged files.

No HTTP: Last.fm's session is a fake that answers from canned response
dicts, and the Enricher's Spotify client is a fake enrichment client,
except in the Spotify client-limit tests, which build real spotipy
`Spotify` clients (no request is sent) or read the playback client.
The library is real: MP3s written under `tmp_path` and indexed by
`library.build_index()`, except in the two art-store tests (entry cap
and byte budget), which pass a hand-built index over files written
directly. By default they are untagged, so the tag read falls back to
the folder names and there is no embedded cover. Local reads are counted
and held by wrapping the public `read_tags` and `read_artwork` names
`library_metadata` imports.
"""

import asyncio
import inspect
import threading
import time

import pytest
from mutagen.id3 import APIC, ID3, TALB, TPE1, TPE2, PictureType
from spotipy import Spotify

from config import config
from musicbot import audiotags, library, library_metadata, linkutils
from musicbot.library_metadata import ArtInfo, Enrichment, ExternalStats
from helpers import FakeClock, run
from library_fakes import library_index, library_song

PLACEHOLDER = (
    "https://lastfm.freetls.fastly.net/i/u/300x300/"
    "2a96cbd8b46e442fc41c2b86b821562f.png"
)


class FakeResponse:
    def __init__(self, data):
        self.status = 200
        self._data = data

    async def json(self, content_type=None):
        return self._data

    async def __aenter__(self):
        if isinstance(self._data, BaseException):
            raise self._data
        return self

    async def __aexit__(self, *exc):
        return False


class FakeLastfm:
    """A ClientSession stand-in answering Last.fm's API from canned
    responses keyed by method, recording each query it receives."""

    def __init__(self, responses):
        self.responses = responses
        self.queries = []

    def get(self, url, params):
        self.queries.append(params)
        return FakeResponse(self.responses[params["method"]])


class FakeSpotify:
    """A spotipy client stand-in. `album_detail` is what `album()`
    returns, or raises when it is an exception."""

    def __init__(
        self, artists=(), albums=(), album_detail=None, search_error=None
    ):
        self.search_error = search_error
        self.artists = list(artists)
        self.albums = list(albums)
        self.album_detail = album_detail or {}
        self.searches = []

    def search(self, q, type, limit):
        self.searches.append((type, q))
        if self.search_error is not None:
            raise self.search_error
        if type == "artist":
            return {"artists": {"items": self.artists}}
        return {"albums": {"items": self.albums}}

    def album(self, album_id):
        if isinstance(self.album_detail, BaseException):
            raise self.album_detail
        return self.album_detail


LAYOUT = {"Radiohead": {"OK Computer": ["01.mp3"]}}
MP3_FRAMES = (b"\xff\xfb\x90\x00" + b"\x00" * 413) * 20


def write_mp3(path, album_artist=None, artist=None, album=None, cover=None):
    """A real MP3 at `path`, tagged with mutagen; `cover` is the bytes
    of a front-cover PNG."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP3_FRAMES)
    tags = ID3()
    for frame, value in ((TPE2, album_artist), (TPE1, artist), (TALB, album)):
        if value is not None:
            tags.add(frame(encoding=3, text=[value]))
    if cover is not None:
        tags.add(
            APIC(
                encoding=3,
                mime="image/png",
                type=PictureType.COVER_FRONT,
                desc="",
                data=cover,
            )
        )
    tags.save(path)


@pytest.fixture
def make_library(tmp_path, monkeypatch):
    """Builds a real library index under tmp_path from
    {artist: {album: [filename, ...]}}; files are untagged MP3s unless
    written over with `write_mp3` first. `folder` names the library
    root under tmp_path, which the configured path then points at."""
    monkeypatch.setattr(config, "LIBRARY_EXTENSIONS", (".mp3",))

    def build(layout, folder="library"):
        root = tmp_path / folder
        monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", str(root))
        for artist_name, albums in layout.items():
            for album_name, filenames in albums.items():
                for filename in filenames:
                    path = root / artist_name / album_name / filename
                    if not path.exists():
                        write_mp3(path)
        return library.build_index()

    yield build
    monkeypatch.setattr(config, "MUSIC_LIBRARY_PATH", "")
    library.build_index()


class Rig:
    """A test-built Enricher over a library index, built or written by
    hand, driven through get_enrichment only. The Enricher is built on
    first use, so the fixtures below can install its fakes first."""

    def __init__(self, index):
        self.index = index
        self.clock = FakeClock()
        self.spotify_client = None
        self.session = None
        self._enricher = None

    @property
    def enricher(self):
        if self._enricher is None:
            self._enricher = library_metadata.Enricher(
                self.clock, self.spotify_client, lambda: self.session
            )
        return self._enricher

    def get(self, artist_name, album_name=None):
        return run(
            self.enricher.get_enrichment(self.index, artist_name, album_name)
        )

    def artist(self, name="Radiohead"):
        return self.get(name)

    def album(self, name="Radiohead", title="OK Computer"):
        return self.get(name, title)


@pytest.fixture
def rig(make_library):
    return Rig(make_library(LAYOUT))


@pytest.fixture
def tagged_rig(make_library):
    """Builds a Rig over real tagged MP3s. `tags` maps (artist, album,
    filename) to `write_mp3`'s keyword arguments; `spotify` is the fake
    installed, a fresh `FakeSpotify` when None."""

    def build(tags, layout=LAYOUT, spotify=None):
        index = make_library(layout)
        for track, kwargs in tags.items():
            write_mp3(index.path(*track), **kwargs)
        rig = Rig(library.build_index())
        rig.spotify_client = spotify or FakeSpotify()
        return rig

    return build


def install_lastfm(monkeypatch, rig, responses):
    """Installs a fake Last.fm session, answering with the canned
    responses by method, on the rig; returns it."""
    monkeypatch.setattr(config, "LASTFM_API_KEY", "test-key")
    rig.session = FakeLastfm(responses)
    return rig.session


@pytest.fixture
def lastfm(rig, monkeypatch):
    """Installs a fake Last.fm session on the default rig; call it
    with the canned responses by method."""

    def install(responses):
        return install_lastfm(monkeypatch, rig, responses)

    return install


@pytest.fixture
def clock(rig):
    """The controllable clock of the Enricher's six lookups."""
    return rig.clock


@pytest.fixture
def spotify(rig):
    def install(client):
        rig.spotify_client = client
        return client

    return install


@pytest.fixture
def no_spotify(rig):
    rig.spotify_client = None


@pytest.fixture
def no_lastfm(monkeypatch):
    monkeypatch.setattr(config, "LASTFM_API_KEY", "")


def test_lastfm_artist_reads_its_counters_under_stats(rig, lastfm, no_spotify):
    lastfm(
        {
            "artist.getInfo": {
                "artist": {
                    "image": [
                        {"#text": "https://img/small.png"},
                        {"#text": "https://img/large.png"},
                    ],
                    "stats": {"listeners": "1200"},
                    "tags": {"tag": [{"name": "rock"}, {"name": "alt"}]},
                }
            }
        }
    )

    result = rig.artist()

    assert result.stats == ExternalStats(
        listeners=1200,
        tags=("rock", "alt"),
        popularity=None,
        release_date=None,
    )
    assert result.art == ArtInfo(
        url="https://img/large.png", data=None, extension=None
    )


def test_lastfm_album_reads_its_counters_at_the_top_level(
    rig, lastfm, no_spotify
):
    session = lastfm(
        {
            "album.getInfo": {
                "album": {
                    "listeners": "500",
                    "image": [{"#text": "https://img/cover.png"}],
                    "tags": {"tag": [{"name": "art rock"}]},
                }
            }
        }
    )

    result = rig.album()

    assert result.stats == ExternalStats(
        listeners=500,
        tags=("art rock",),
        popularity=None,
        release_date=None,
    )
    assert result.art == ArtInfo(
        url="https://img/cover.png", data=None, extension=None
    )
    assert session.queries[0]["artist"] == "Radiohead"
    assert session.queries[0]["album"] == "OK Computer"


def test_lastfm_placeholder_image_is_rejected(rig, lastfm, no_spotify):
    lastfm(
        {
            "artist.getInfo": {
                "artist": {
                    "image": [{"#text": PLACEHOLDER}],
                    "stats": {"listeners": "10"},
                }
            }
        }
    )

    result = rig.artist()

    assert result.art is None
    assert result.stats.listeners == 10


@pytest.mark.parametrize("listeners", ["0", "lots"])
def test_lastfm_zero_and_unparseable_counters_are_absent(
    rig, lastfm, no_spotify, listeners
):
    lastfm(
        {
            "artist.getInfo": {
                "artist": {
                    "stats": {"listeners": listeners},
                    "tags": {"tag": [{"name": "jazz"}]},
                }
            }
        }
    )

    stats = rig.artist().stats

    assert (stats.listeners, stats.tags) == (None, ("jazz",))


def test_lastfm_empty_string_tag_container_means_no_tags(
    rig, lastfm, no_spotify
):
    lastfm(
        {
            "artist.getInfo": {
                "artist": {"stats": {"listeners": "7"}, "tags": ""}
            }
        }
    )

    assert rig.artist().stats.tags == ()


def test_lastfm_lone_tag_dict_is_one_tag(rig, lastfm, no_spotify):
    lastfm(
        {
            "album.getInfo": {
                "album": {"toptags": {"tag": {"name": "shoegaze"}}}
            }
        }
    )

    assert rig.album().stats.tags == ("shoegaze",)


@pytest.mark.parametrize("playcount", ["0", "5000"])
def test_lastfm_node_with_no_listeners_tags_or_image_is_no_match(
    rig, lastfm, no_spotify, playcount
):
    # whatever its playcount
    lastfm(
        {
            "artist.getInfo": {
                "artist": {
                    "image": [{"#text": ""}],
                    "stats": {"listeners": "0", "playcount": playcount},
                    "tags": "",
                }
            }
        }
    )

    result = rig.artist()

    assert (result.stats, result.art) == (None, None)


def test_a_lastfm_parse_error_loses_only_lastfm(rig, lastfm, spotify):
    # #16's deliberate behaviour change: a malformed Last.fm response
    # is a transient Last.fm failure, not the whole enrichment's
    lastfm({"artist.getInfo": {"artist": {"image": "not-a-list"}}})
    spotify(FakeSpotify(artists=[{"images": []}]))

    stats = rig.artist().stats

    assert stats.popularity is None
    assert stats.listeners is None


def test_spotify_artist(rig, spotify, no_lastfm):
    spotify(
        FakeSpotify(
            artists=[
                {
                    "images": [{"url": "https://sp/artist.jpg"}],
                }
            ]
        )
    )

    result = rig.artist()

    assert result.stats == ExternalStats(
        listeners=None,
        tags=(),
        popularity=None,
        release_date=None,
    )
    assert result.art == ArtInfo(
        url="https://sp/artist.jpg", data=None, extension=None
    )


def test_spotify_album(rig, spotify, no_lastfm):
    client = spotify(
        FakeSpotify(
            albums=[
                {
                    "id": "abc",
                    "images": [{"url": "https://sp/album.jpg"}],
                    "release_date": "1997-05-21",
                }
            ],
            album_detail={"popularity": 77},
        )
    )

    result = rig.album()

    assert result.stats == ExternalStats(
        listeners=None,
        tags=(),
        popularity=77,
        release_date="1997-05-21",
    )
    assert result.art == ArtInfo(
        url="https://sp/album.jpg", data=None, extension=None
    )
    assert client.searches == [("album", "artist:Radiohead album:OK Computer")]


def test_spotify_album_detail_failure_is_retried_in_full(
    rig, spotify, no_lastfm, clock
):
    client = spotify(
        FakeSpotify(
            albums=[{"id": "abc", "images": [], "release_date": "2000"}],
            album_detail=RuntimeError("rate limited"),
        )
    )

    assert rig.album().stats is None
    rig.album()
    assert len(client.searches) == 1  # in cooldown, nothing cached

    clock.now += 61
    client.album_detail = {"popularity": 77}
    stats = rig.album().stats

    assert len(client.searches) == 2
    assert (stats.popularity, stats.release_date) == (77, "2000")


LASTFM_CALLS = {
    "artist": lambda rig: rig.artist(),
    "album": lambda rig: rig.album(),
}


@pytest.mark.parametrize("kind", ["artist", "album"])
def test_lastfm_error_6_is_cached_as_no_match(
    rig, lastfm, no_spotify, clock, kind
):
    session = lastfm(
        {
            "artist.getInfo": {"error": 6, "message": "not found"},
            "album.getInfo": {"error": 6, "message": "not found"},
        }
    )

    first = LASTFM_CALLS[kind](rig)
    clock.now += 61  # past any failure cooldown: only a cache answers
    LASTFM_CALLS[kind](rig)

    assert (first.stats, first.art) == (None, None)
    assert len(session.queries) == 1


@pytest.mark.parametrize("kind", ["artist", "album"])
def test_other_lastfm_error_codes_are_retried_after_cooldown(
    rig, lastfm, no_spotify, clock, kind
):
    session = lastfm(
        {
            "artist.getInfo": {"error": 10, "message": "bad key"},
            "album.getInfo": {"error": 10, "message": "bad key"},
        }
    )

    LASTFM_CALLS[kind](rig)
    LASTFM_CALLS[kind](rig)
    assert len(session.queries) == 1
    clock.now += 61
    LASTFM_CALLS[kind](rig)

    assert len(session.queries) == 2


@pytest.mark.parametrize("kind", ["artist", "album"])
def test_lastfm_non_200_status_is_retried_after_cooldown(
    rig, lastfm, no_spotify, clock, kind
):
    session = lastfm({"artist.getInfo": {}, "album.getInfo": {}})
    real_get = session.get

    def get(url, params):
        response = real_get(url, params)
        response.status = 503
        return response

    session.get = get

    LASTFM_CALLS[kind](rig)
    clock.now += 61
    LASTFM_CALLS[kind](rig)

    assert len(session.queries) == 2


def test_a_timeout_is_logged_with_label_and_key(
    rig, lastfm, no_spotify, capsys
):
    # aiohttp reports a read timeout as an asyncio.TimeoutError
    lastfm({"artist.getInfo": asyncio.TimeoutError()})

    rig.artist()

    assert (
        "library_metadata: Last.fm artist.getInfo timed out for Radiohead"
        in capsys.readouterr().err
    )


def test_an_album_timeout_is_logged_with_label_and_key(
    rig, lastfm, no_spotify, capsys
):
    lastfm({"album.getInfo": asyncio.TimeoutError()})

    rig.album()

    assert (
        "library_metadata: Last.fm album.getInfo timed out for "
        "('Radiohead', 'OK Computer')" in capsys.readouterr().err
    )


class CountingReads:
    """Wrappers around the real `read_tags` and `read_artwork` that
    `library_metadata` imports, counting reads per path; installed on
    the module. They forward `strict` and inject no failures: a failing
    read is made with a real file."""

    def __init__(self, monkeypatch, artwork=None):
        self.tag_reads = []
        self.artwork_reads = []
        self._artwork = artwork or audiotags.read_artwork
        monkeypatch.setattr(library_metadata, "read_tags", self.read_tags)
        monkeypatch.setattr(
            library_metadata, "read_artwork", self.read_artwork
        )

    def read_tags(self, path, *, strict=False):
        self.tag_reads.append(path)
        return audiotags.read_tags(path, strict=strict)

    def read_artwork(self, path, *, strict=False):
        self.artwork_reads.append(path)
        return self._artwork(path, strict=strict)


@pytest.fixture
def reads(monkeypatch):
    return CountingReads(monkeypatch)


def test_stalled_spotify_does_not_starve_file_reads(
    make_library, spotify, no_lastfm, monkeypatch
):
    release = threading.Event()
    entered = threading.Semaphore(0)

    class BlockingSpotify(FakeSpotify):
        def search(self, q, type, limit):
            entered.release()
            release.wait(30)
            return super().search(q, type, limit)

    layout = {f"Stalled {i}": {"A": ["01.mp3"]} for i in range(4)}
    layout["Folder Artist"] = {"Folder Album": ["01.mp3"]}
    rig = Rig(make_library(layout))
    spotify_client = BlockingSpotify()
    rig.spotify_client = spotify_client
    finished = {}
    wrapped = CountingReads(monkeypatch)

    async def scenario():
        loop = asyncio.get_running_loop()
        both = asyncio.Event()

        def stamp(name, real):
            def read(path, *, strict=False):
                result = real(path, strict=strict)
                finished[name] = time.monotonic()
                if len(finished) == 2:
                    loop.call_soon_threadsafe(both.set)
                return result

            return read

        monkeypatch.setattr(
            library_metadata, "read_tags", stamp("tags", wrapped.read_tags)
        )
        monkeypatch.setattr(
            library_metadata,
            "read_artwork",
            stamp("artwork", wrapped.read_artwork),
        )
        stalled = [
            asyncio.ensure_future(
                rig.enricher.get_enrichment(rig.index, f"Stalled {i}", None)
            )
            for i in range(4)
        ]
        # these four tag reads run on the file pool; the Spotify
        # searches then fill the network pool
        for _ in range(4):
            assert await loop.run_in_executor(None, entered.acquire, True, 5)
        started = time.monotonic()
        album_level = asyncio.ensure_future(
            rig.enricher.get_enrichment(
                rig.index, "Folder Artist", "Folder Album"
            )
        )
        await asyncio.wait_for(both.wait(), timeout=2)
        release.set()
        await asyncio.gather(*stalled, album_level, return_exceptions=True)
        return started

    try:
        started = run(scenario())
    finally:
        release.set()

    assert max(finished.values()) - started < 1
    assert set(finished) == {"tags", "artwork"}


def assert_default_limits(client):
    params = inspect.signature(Spotify.__init__).parameters
    for name in ("requests_timeout", "retries", "status_retries"):
        assert getattr(client, name) == params[name].default, name


def test_low_limit_client_shares_the_auth_manager_with_low_limits():
    auth = object()
    source = Spotify(auth_manager=auth)

    client = library_metadata._low_limit_client(source)

    assert client is not source
    assert client.auth_manager is auth
    assert client.requests_timeout == 3
    assert client.retries == 0
    assert client.status_retries == 0
    assert_default_limits(source)


def test_low_limit_client_of_none_is_none():
    assert library_metadata._low_limit_client(None) is None


def test_spotify_enrichment_is_disabled_without_a_client(
    rig, no_spotify, no_lastfm
):
    result = rig.artist()

    assert result == Enrichment(stats=None, art=None)


def test_the_default_enricher_adds_no_spotify_enrichment_without_spotify_api(
    make_library, no_lastfm
):
    if library_metadata.spotify_api is not None:
        pytest.skip("Spotify credentials configured")
    index = make_library(LAYOUT)

    result = run(library_metadata.get_enrichment(index, "Radiohead", None))

    assert result == Enrichment(stats=None, art=None)


def test_a_failed_spotify_artist_search_is_logged(
    rig, spotify, no_lastfm, capsys
):
    spotify(FakeSpotify(search_error=RuntimeError("boom")))

    rig.artist()

    assert (
        "library_metadata: Spotify artist failed for Radiohead: boom"
        in capsys.readouterr().err.splitlines()
    )


def test_a_failed_spotify_album_detail_is_logged(
    rig, spotify, no_lastfm, capsys
):
    spotify(
        FakeSpotify(
            albums=[{"id": "abc", "images": []}],
            album_detail=RuntimeError("rate limited"),
        )
    )

    rig.album()

    assert (
        "library_metadata: Spotify album failed for "
        "('Radiohead', 'OK Computer'): rate limited"
        in capsys.readouterr().err.splitlines()
    )


def test_playback_spotify_client_keeps_default_limits():
    api = linkutils.spotify_api
    if api is None:
        pytest.skip("no Spotify credentials configured")
    assert_default_limits(api)


# --- scopes, names and art, through get_enrichment on real files -------


def test_the_root_has_no_enrichment(rig, lastfm):
    session = lastfm({})

    assert rig.get(None) is None
    assert session.queries == []


def test_a_missing_or_empty_scope_has_no_enrichment(rig):
    assert rig.get("Nobody") is None
    assert rig.get("Radiohead", "Nothing") is None
    assert rig.get("Nobody", "OK Computer") is None


def test_artist_and_album_scopes_ask_their_own_spotify_search(
    rig, spotify, no_lastfm
):
    client = spotify(FakeSpotify())

    rig.artist()
    rig.album()

    assert client.searches == [
        ("artist", "Radiohead"),
        ("album", "artist:Radiohead album:OK Computer"),
    ]


def test_the_artist_level_samples_the_first_album_in_casefold_order(
    tagged_rig, no_lastfm
):
    rig = tagged_rig(
        {
            ("Band", "Zeta", "01.mp3"): {"album_artist": "Tagged Zeta"},
            ("Band", "alpha", "01.mp3"): {"album_artist": "Tagged alpha"},
        },
        layout={"Band": {"Zeta": ["01.mp3"], "alpha": ["01.mp3"]}},
    )

    rig.artist("Band")

    assert rig.spotify_client.searches == [("artist", "Tagged alpha")]


def test_tags_name_the_album_and_beat_the_folder_names(tagged_rig, no_lastfm):
    rig = tagged_rig(
        {
            ("Radiohead", "OK Computer", "01.mp3"): {
                "album_artist": "Radiohead (tagged)",
                "artist": "Thom",
                "album": "OK Computer (tagged)",
            }
        }
    )

    rig.album()

    assert rig.spotify_client.searches == [
        (
            "album",
            "artist:Radiohead (tagged) album:OK Computer (tagged)",
        )
    ]


def test_the_artist_tag_stands_in_for_a_missing_album_artist(
    tagged_rig, no_lastfm
):
    rig = tagged_rig(
        {("Radiohead", "OK Computer", "01.mp3"): {"artist": "Thom"}}
    )

    rig.album()

    assert rig.spotify_client.searches == [
        ("album", "artist:Thom album:OK Computer")
    ]


def test_embedded_art_beats_remote_art(tagged_rig, no_lastfm):
    rig = tagged_rig(
        {("Radiohead", "OK Computer", "01.mp3"): {"cover": b"png-bytes"}},
        spotify=FakeSpotify(
            albums=[{"images": [{"url": "https://sp/a.jpg"}], "id": None}]
        ),
    )

    result = rig.album()

    assert result.art.data == b"png-bytes"
    assert result.art.url is None


def test_a_file_without_a_cover_is_read_once_across_two_calls(
    rig, reads, no_lastfm
):
    rig.album()
    rig.album()

    assert len(reads.artwork_reads) == 1
    assert len(reads.tag_reads) == 1


TAGGED = dict(album_artist="Tag Artist", album="Tag Album", cover=b"png-bytes")


def queried_albums(session):
    return [(q["artist"], q["album"]) for q in session.queries]


def hide(path):
    """Moves the file aside, so reading it is a real
    FileNotFoundError (wrapped by mutagen); returns the way back."""
    aside = path.with_name(path.name + ".aside")
    path.rename(aside)
    return lambda: aside.rename(path)


def test_a_failed_local_read_is_refused_until_the_cooldown_passes(
    tagged_rig, monkeypatch, reads
):
    rig = tagged_rig(
        {("Radiohead", "OK Computer", "01.mp3"): TAGGED},
    )
    session = install_lastfm(
        monkeypatch, rig, {"album.getInfo": {"album": {}}}
    )
    restore = hide(rig.index.path("Radiohead", "OK Computer", "01.mp3"))

    first = rig.album()
    rig.album()

    assert first.art is None
    assert len(reads.tag_reads) == 1  # refused, not retried
    assert len(reads.artwork_reads) == 1
    assert queried_albums(session) == [("Radiohead", "OK Computer")]

    restore()
    rig.clock.now += 61
    again = rig.album()

    assert len(reads.tag_reads) == 2
    assert len(reads.artwork_reads) == 2
    assert again.art.data == b"png-bytes"
    assert queried_albums(session)[-1] == ("Tag Artist", "Tag Album")


def test_a_failed_local_read_is_logged_once_with_its_label(
    tagged_rig, no_lastfm, capsys
):
    rig = tagged_rig({("Radiohead", "OK Computer", "01.mp3"): TAGGED})
    hide(rig.index.path("Radiohead", "OK Computer", "01.mp3"))

    rig.album()

    err = capsys.readouterr().err
    assert "library_metadata: reading artwork failed for " in err
    assert "audiotags:" not in err


def test_a_file_without_a_cover_is_not_retried_after_the_cooldown(
    rig, reads, no_lastfm
):
    rig.album()
    rig.clock.now += 61
    rig.album()

    assert len(reads.artwork_reads) == 1
    assert len(reads.tag_reads) == 1


def build_many_albums(root, count):
    """A hand-built index of `count` one-song albums by "Artist", over
    files of bare MP3 frames under `root`."""
    albums = {}
    for i in range(count):
        album_name = f"Album {i:03}"
        path = root / "Artist" / album_name / "01.mp3"
        path.parent.mkdir(parents=True)
        path.write_bytes(MP3_FRAMES)
        albums[album_name] = [library_song("01", filename="01.mp3", fmt="MP3")]
    return library_index({"Artist": albums}, root=root)


async def visit_all(rig, count):
    for i in range(count):
        await rig.enricher.get_enrichment(rig.index, "Artist", f"Album {i:03}")


def test_no_cover_albums_are_remembered_up_to_512_and_the_513th_evicts(
    tmp_path, monkeypatch, no_lastfm
):
    rig = Rig(build_many_albums(tmp_path / "library", 513))
    reads = CountingReads(monkeypatch)
    first = rig.index.path("Artist", "Album 000", "01.mp3")

    async def scenario():
        await visit_all(rig, 512)
        await visit_all(rig, 512)
        assert len(reads.artwork_reads) == 512  # all remembered

        await rig.enricher.get_enrichment(rig.index, "Artist", "Album 512")
        await rig.enricher.get_enrichment(rig.index, "Artist", "Album 000")

    run(scenario())

    assert reads.artwork_reads.count(first) == 2  # the 513th evicted it


@pytest.mark.parametrize(
    "cover_size, reread", [(7 * 1024 * 1024, True), (1024, False)]
)
def test_covers_are_held_within_32_mb(
    tmp_path, monkeypatch, no_lastfm, cover_size, reread
):
    rig = Rig(build_many_albums(tmp_path / "library", 5))
    reads = CountingReads(
        monkeypatch,
        artwork=lambda path, strict=False: (b"x" * cover_size, "png"),
    )
    first = rig.index.path("Artist", "Album 000", "01.mp3")

    async def scenario():
        await visit_all(rig, 5)
        await rig.enricher.get_enrichment(rig.index, "Artist", "Album 000")

    run(scenario())

    assert (reads.artwork_reads.count(first) == 2) is reread


class SixLookups:
    """Visits an artist and an album scope, which between them use all
    six lookups, and counts what reached each backend."""

    def __init__(self, rig, reads, session, client):
        self._rig = rig
        self._reads = reads
        self._session = session
        self._client = client

    def visit(self, index):
        self._rig.index = index
        self._rig.artist()
        self._rig.album()

    def hits(self):
        return {
            "Last.fm": len(self._session.queries),
            "Spotify": len(self._client.searches),
            "tags": len(self._reads.tag_reads),
            "artwork": len(self._reads.artwork_reads),
        }


# one visit: an artist and an album query per backend, and one read of
# the sample file the two scopes share
ONE_VISIT = {"Last.fm": 2, "Spotify": 2, "tags": 1, "artwork": 1}
TWO_VISITS = {name: 2 * count for name, count in ONE_VISIT.items()}


@pytest.fixture
def lookups(rig, reads, lastfm, spotify):
    session = lastfm(
        {
            "artist.getInfo": {"artist": {"stats": {"listeners": "1"}}},
            "album.getInfo": {"album": {"listeners": "1"}},
        }
    )
    client = spotify(
        FakeSpotify(
            artists=[{"images": []}],
            albums=[{"images": [], "release_date": "2000"}],
        )
    )
    return SixLookups(rig, reads, session, client)


def test_a_newer_index_clears_all_six_lookups(rig, lookups):
    older = rig.index
    lookups.visit(older)
    lookups.visit(older)
    assert lookups.hits() == ONE_VISIT  # same generation: nothing cleared

    lookups.visit(library.build_index())

    assert lookups.hits() == TWO_VISITS


def test_a_held_index_reads_its_sample_under_its_own_root(
    make_library, no_lastfm
):
    held = make_library(LAYOUT)
    write_mp3(held.path("Radiohead", "OK Computer", "01.mp3"), **TAGGED)
    make_library(LAYOUT, folder="moved")
    rig = Rig(held)
    rig.spotify_client = FakeSpotify()

    result = rig.album()

    assert result.art is not None and result.art.data == b"png-bytes"
    assert rig.spotify_client.searches == [
        ("album", "artist:Tag Artist album:Tag Album")
    ]


def test_an_older_index_asked_after_a_rebuild_clears_nothing(rig, lookups):
    older = rig.index
    lookups.visit(older)
    library.build_index()

    lookups.visit(older)

    assert lookups.hits() == ONE_VISIT


def test_indexes_either_side_of_a_refresh_do_not_clear_each_other(
    rig, lookups
):
    older, newer = rig.index, library.build_index()
    lookups.visit(newer)

    lookups.visit(older)
    lookups.visit(newer)

    assert lookups.hits() == ONE_VISIT


def test_a_new_enricher_starts_from_the_current_index(rig, lookups):
    older, current = library.build_index(), library.build_index()

    # the rig makes its Enricher here, after both builds
    lookups.visit(older)
    lookups.visit(current)

    assert lookups.hits() == ONE_VISIT
