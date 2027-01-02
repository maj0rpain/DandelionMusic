"""A Discord message is fetched only for the checked track's admitted
link: `_load_song` and `preload` run in process over the real
`DiscordAttachmentsIE` and a fake `HTTPClient`, so a fetch is observable."""

import asyncio
import types
from datetime import timedelta

import pytest
from yt_dlp.extractor.common import InfoExtractor

from config import config
from musicbot import loader, playlists
from musicbot.commands.music import Music
from musicbot.linkutils import RefusedRedirect
from musicbot.loader import Preload, SongError
from musicbot.song import Song
from musicbot.urltext import SiteTypes
from musicbot.yt_dlp_plugins.extractor import discord as extractor
from discord_fakes import RecordingCtx, command_of, shared_cog
from helpers import fake_redirect_follower, run
from message_link_fakes import (
    discord_attachments,
    gated_track,
    LINK,
    FakeHTTPClient,
    LinkChannel,
    LinkGuild,
    LinkMember,
    install_fake_discord_client,
)

OTHER = LINK[:-1] + "6"
HOP = "https://hop.test/x"


class _Hop(InfoExtractor):
    _VALID_URL = r"https://hop\.test/.*"
    IE_NAME = "fakehop"
    target = LINK
    kind = "url"

    def _real_extract(self, url):
        return {
            "_type": type(self).kind,
            "url": type(self).target,
            "ie_key": extractor.DiscordAttachmentsIE.ie_key(),
            "id": "h",
            "title": "hop",
        }


def _hop_downloader(hop_extractor):
    """A real downloader with `DiscordAttachmentsIE` and
    `hop_extractor`."""
    ydl = loader._new_downloader()
    ydl.add_info_extractor(extractor.DiscordAttachmentsIE())
    ydl.add_info_extractor(hop_extractor())
    return ydl


def install_hop(monkeypatch, ydl, hop_extractor, url):
    """Install `ydl` as the loader's downloader, routing `url` to
    `hop_extractor` and any other to `DiscordAttachmentsIE`."""
    monkeypatch.setattr(loader, "_downloader", ydl)
    monkeypatch.setattr(
        loader,
        "identify_url",
        lambda u: (
            hop_extractor if u == url else extractor.DiscordAttachmentsIE
        ),
    )


@pytest.fixture(scope="module")
def shared_downloader():
    return _hop_downloader(_Hop)


@pytest.fixture
def client(monkeypatch, worker_loop, shared_downloader):
    install_fake_discord_client(monkeypatch)
    install_hop(monkeypatch, shared_downloader, _Hop, HOP)
    _Hop.target = LINK
    _Hop.kind = "url"

    class Fetches:
        @property
        def made(self):
            return [f for c in FakeHTTPClient.instances for f in c.fetches]

    return Fetches()


def _code(info):
    return info.value.args[0]


def test_a_plain_message_link_is_refused_and_never_fetched(client):
    with pytest.raises(SongError) as info:
        loader._load_song(LINK)
    assert _code(info) == config.SONGINFO_UNSUPPORTED
    assert client.made == []


@pytest.mark.parametrize(
    "typed",
    [LINK, f"<{LINK}>", f"  {LINK}. ", LINK.replace("//", "//canary.")],
)
def test_a_checked_tracks_own_link_is_fetched(client, typed):
    result = loader._load_song(gated_track(typed))
    assert len(result.songs) == 2
    assert len(client.made) == 1


def test_a_message_with_one_playable_attachment_loads_as_a_single_track(
    client,
):
    FakeHTTPClient.attachments = discord_attachments("cover.png", "song.mp3")
    result = loader._load_song(gated_track(LINK))
    assert result.single
    assert [s.title for s in result.songs] == ["song.mp3"]


def test_a_message_with_no_playable_attachment_is_unsupported(client):
    FakeHTTPClient.attachments = discord_attachments("cover.png", "notes.txt")
    with pytest.raises(SongError) as info:
        loader._load_song(gated_track(LINK))
    assert _code(info) == config.SONGINFO_UNSUPPORTED
    assert len(client.made) == 1


@pytest.mark.parametrize("kind", ["url", "url_transparent"])
def test_a_hop_to_a_message_link_fails_without_a_fetch(client, kind):
    _Hop.kind = kind
    with pytest.raises(SongError) as info:
        loader._load_song(HOP)
    assert _code(info) == config.SONGINFO_ERROR
    assert client.made == []


def test_a_checked_tracks_hop_to_a_different_link_fails_without_a_fetch(
    client, monkeypatch
):
    class LinkHop(_Hop):
        _VALID_URL = LINK
        IE_NAME = "fakelinkhop"
        target = OTHER

    # its own downloader: a fake extractor matching a real message link
    # must never be registered on the one the other tests share
    install_hop(monkeypatch, _hop_downloader(LinkHop), LinkHop, LINK)
    with pytest.raises(SongError) as info:
        loader._load_song(gated_track(LINK))
    assert _code(info) == config.SONGINFO_ERROR
    assert client.made == []


def test_after_a_load_that_raised_a_plain_load_is_still_refused(
    client, monkeypatch
):
    FakeHTTPClient.fetch_error = RuntimeError("boom")
    with pytest.raises(SongError):
        loader._load_song(gated_track(LINK))
    FakeHTTPClient.fetch_error = None
    fetched = len(client.made)

    with pytest.raises(SongError) as info:
        loader._load_song(LINK)
    assert _code(info) == config.SONGINFO_UNSUPPORTED
    assert len(client.made) == fetched


def test_a_load_that_raised_leaves_no_link_admitted(client):
    FakeHTTPClient.fetch_error = RuntimeError("boom")
    with pytest.raises(SongError):
        loader._load_song(gated_track(LINK))
    assert loader.admits_link(LINK) is False


def test_after_a_checked_load_the_hop_check_still_refuses(client):
    loader._load_song(gated_track(LINK))
    fetched = len(client.made)
    with pytest.raises(SongError):
        loader._load_song(HOP)
    assert len(client.made) == fetched


@pytest.fixture
def in_process(monkeypatch):
    async def load(lane, track):
        return loader._load_song(track)

    monkeypatch.setattr(loader, "_load", load)


def _song(url):
    song = Song(loader.SiteTypes.YT_DLP, webpage_url=LINK)
    song.url = url
    song.download_info = {"id": "x"}
    return song


def test_preload_of_an_expired_message_link_page_fails_without_a_fetch(
    client, in_process
):
    expired = loader._now() - timedelta(hours=1)
    url = f"https://cdn/a.mp3?expire={int(expired.timestamp())}"
    assert run(loader.preload(_song(url))) is Preload.FAILED
    assert client.made == []


@pytest.fixture
def pool_hop(monkeypatch):
    """Replaces only the hop to the worker pool, so loads and preloads
    run in this process with their results stamped."""

    async def run_sync(lane, f, *args):
        # the extractor drives the worker's own loop, which cannot run
        # inside the test's running one
        return await asyncio.to_thread(f, *args)

    monkeypatch.setattr(loader, "_run_sync", run_sync)


SIGNED = "https://cdn.discordapp.com/attachments/77/10/b.mp3"
EXPIRED_STREAM = f"{SIGNED}?ex=65000000&is=1&hm=old"
# signed until 2100
RENEWED_STREAM = f"{SIGNED}?ex=f4865700&is=2&hm=new"
STREAM = "https://cdn/final"
PAGE = f"{LINK}#attachment=10"


@pytest.fixture
def follower(monkeypatch):
    return fake_redirect_follower(monkeypatch, STREAM)


def _load(track):
    """The songs a request for `track` loads."""
    return run(loader.load_song(track)).songs


def _load_error(track):
    with pytest.raises(SongError) as info:
        _load(track)
    return _code(info)


def _assert_streams_b_mp3(song, stream, checked):
    """`song` is the second default attachment, loaded to play."""
    assert song.host is SiteTypes.CUSTOM
    assert not song.piped
    assert song.download_info is None
    assert (song.url, song.webpage_url) == (stream, PAGE)
    assert (song.title, song.uploader) == ("b.mp3", "alice")
    assert song.checked_track == checked


def _queued():
    """The song of the second default attachment, as a message link
    queues it, and the checked track that queued it."""
    checked = gated_track(LINK)
    return _load(checked)[1], checked


def test_a_message_links_songs_are_known_by_their_attachment_links(
    client, pool_hop
):
    checked = gated_track(LINK)
    songs = _load(checked)
    assert [(s.webpage_url, s.title, s.uploader) for s in songs] == [
        (f"{LINK}#attachment=9", "a.mp3", "alice"),
        (f"{LINK}#attachment=10", "b.mp3", "alice"),
    ]
    assert [s.url for s in songs] == [None, None]
    assert [s.checked_track for s in songs] == [checked, checked]


@pytest.mark.parametrize("typed", [PAGE, PAGE.replace("//", "//canary.")])
def test_a_requested_attachment_link_loads_its_one_song(
    client, pool_hop, follower, typed
):
    checked = gated_track(typed)
    (song,) = _load(checked)
    _assert_streams_b_mp3(song, STREAM, checked)
    assert follower.calls == ["https://cdn/b.mp3"]


@pytest.mark.parametrize("extension", config.SUPPORTED_EXTENSIONS)
def test_an_attachment_link_loads_in_every_supported_format(
    client, pool_hop, follower, extension
):
    FakeHTTPClient.attachments = discord_attachments(f"a{extension}")
    (song,) = _load(gated_track(f"{LINK}#attachment=9"))
    assert (song.url, song.title) == (STREAM, f"a{extension}")


@pytest.mark.parametrize(
    "attachment_id", ["9", "11"], ids=["unplayable", "missing"]
)
def test_a_requested_attachment_that_cannot_play_is_unsupported(
    client, pool_hop, follower, attachment_id
):
    FakeHTTPClient.attachments = discord_attachments("cover.png", "b.mp3")
    track = gated_track(f"{LINK}#attachment={attachment_id}")
    assert _load_error(track) == config.SONGINFO_UNSUPPORTED
    assert len(client.made) == 1


def test_a_signed_url_the_follower_refuses_is_a_songinfo_error(
    client, pool_hop, follower
):
    follower.result = RefusedRedirect("no")
    assert _load_error(gated_track(PAGE)) == config.SONGINFO_ERROR


def test_a_requested_attachment_whose_message_cannot_be_fetched_is_an_error(
    client, pool_hop, follower
):
    FakeHTTPClient.fetch_error = RuntimeError("gone")
    assert _load_error(gated_track(PAGE)) == config.SONGINFO_ERROR


def test_a_song_loaded_with_no_admitted_link_keeps_no_checked_track(
    client, pool_hop, follower, monkeypatch
):
    monkeypatch.setattr(loader, "identify_url", lambda u: SiteTypes.CUSTOM)
    (song,) = _load(gated_track("https://public.example/a.mp3"))
    assert song.checked_track is None


def test_preload_streams_a_queued_attachment_with_one_fetch(
    client, pool_hop, follower
):
    song, checked = _queued()
    assert song.host is SiteTypes.YT_DLP
    fetched = len(client.made)
    assert run(loader.preload(song)) is Preload.EXTRACTED
    _assert_streams_b_mp3(song, STREAM, checked)
    assert len(client.made) == fetched + 1


def test_preload_renews_a_stream_whose_signature_expired(
    client, pool_hop, follower
):
    follower.result = {
        EXPIRED_STREAM: EXPIRED_STREAM,
        RENEWED_STREAM: RENEWED_STREAM,
    }
    checked = gated_track(PAGE)
    attachment = {"id": "10", "filename": "b.mp3"}
    FakeHTTPClient.attachments = [{**attachment, "url": EXPIRED_STREAM}]
    (song,) = _load(checked)
    assert song.url == EXPIRED_STREAM

    FakeHTTPClient.attachments = [{**attachment, "url": RENEWED_STREAM}]
    assert run(loader.preload(song)) is Preload.EXTRACTED
    _assert_streams_b_mp3(song, RENEWED_STREAM, checked)
    fetched = len(client.made)
    assert run(loader.preload(song)) is Preload.CURRENT
    assert len(client.made) == fetched


@pytest.mark.parametrize(
    "fault", ["missing", "unplayable", "unfetchable", "refused-stream"]
)
def test_preload_fails_for_an_attachment_that_can_no_longer_play(
    client, pool_hop, follower, fault
):
    song, _ = _queued()
    if fault == "missing":
        FakeHTTPClient.attachments = discord_attachments("a.mp3")
    elif fault == "unplayable":
        FakeHTTPClient.attachments = discord_attachments("a.mp3", "b.png")
    elif fault == "unfetchable":
        FakeHTTPClient.fetch_error = RuntimeError("gone")
    else:
        follower.result = RefusedRedirect("no")
    fetched = len(client.made)
    assert run(loader.preload(song)) is Preload.FAILED
    assert len(client.made) == fetched + 1


def test_preload_of_an_attachment_with_no_checked_track_never_fetches(
    client, pool_hop, follower
):
    song = Song(SiteTypes.YT_DLP, PAGE)
    assert run(loader.preload(song)) is Preload.FAILED
    assert client.made == []


def _playlist_command(monkeypatch, name, operation, *args, queued=()):
    """Runs the `d!playlist` command `name` for a member who can read
    the message, with `queued` in the queue and the `playlists` function
    `operation` faked. Returns its replies and the (url, title) of each
    entry it stored."""
    stored = []

    async def store(_factory, _ref, entries):
        stored.extend((e.url, e.title) for e in entries)

    monkeypatch.setattr(playlists, operation, store)
    ctx = RecordingCtx(types.SimpleNamespace(DbSession=object()))
    ctx.guild = LinkGuild([LinkChannel()])
    ctx.author = LinkMember()
    ctx.audiocontroller = types.SimpleNamespace(queued_songs=lambda: queued)
    command = command_of(Music, f"playlist {name}")
    run(command.callback(shared_cog(Music), ctx, "mine", *args))
    return [str(m) for m in ctx.sent], stored


def test_playlist_add_song_saves_nothing_for_a_message_with_nothing_playable(
    client, pool_hop, monkeypatch
):
    FakeHTTPClient.attachments = discord_attachments("cover.png")
    sent, stored = _playlist_command(
        monkeypatch, "add_song", "add_songs", LINK
    )
    assert sent == [config.SONGINFO_UNSUPPORTED]
    assert stored == []


def test_playlist_add_song_stores_each_playable_attachments_link(
    client, pool_hop, monkeypatch
):
    FakeHTTPClient.attachments = discord_attachments(
        "a.mp3", "cover.png", "c.flac"
    )
    sent, stored = _playlist_command(
        monkeypatch, "add_song", "add_songs", LINK
    )
    assert stored == [
        (f"{LINK}#attachment=9", "a.mp3"),
        (f"{LINK}#attachment=11", "c.flac"),
    ]
    assert sent == [config.PLAYLIST_UPDATED]


def test_playlist_save_stores_a_queued_attachment_songs_link(
    client, pool_hop, follower, monkeypatch
):
    song, _ = _queued()
    assert run(loader.preload(song)) is Preload.EXTRACTED
    sent, stored = _playlist_command(
        monkeypatch, "save", "save", queued=(song,)
    )
    assert stored == [(PAGE, "b.mp3")]
    assert sent == [config.PLAYLIST_SAVED_MESSAGE]
