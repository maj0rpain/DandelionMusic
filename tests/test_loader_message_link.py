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
from musicbot.loader import Preload, SongError
from musicbot.song import Song
from musicbot.yt_dlp_plugins.extractor import discord as extractor
from discord_fakes import RecordingCtx, command_of, shared_cog
from helpers import run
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


def test_playlist_add_song_saves_nothing_for_a_message_with_nothing_playable(
    client, monkeypatch
):
    async def run_sync(lane, f, *args):
        # the extractor drives the worker's own loop, which cannot run
        # inside the test's running one
        return await asyncio.to_thread(f, *args)

    saves = []

    async def add_songs(*args):
        saves.append(args)

    monkeypatch.setattr(loader, "_run_sync", run_sync)
    monkeypatch.setattr(playlists, "add_songs", add_songs)
    FakeHTTPClient.attachments = discord_attachments("cover.png")
    ctx = RecordingCtx(types.SimpleNamespace(DbSession=object()))
    ctx.guild = LinkGuild([LinkChannel()])
    ctx.author = LinkMember()
    command = command_of(Music, "playlist add_song")
    run(command.callback(shared_cog(Music), ctx, "mine", LINK))
    assert [str(m) for m in ctx.sent] == [config.SONGINFO_UNSUPPORTED]
    assert saves == []
