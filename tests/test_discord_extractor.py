"""The Discord attachment extractor gives up within linkutils.HTTP_TIMEOUT.

The extractor builds its own HTTPClient; a fake one stands in for it.
"""

import asyncio
import time

import pytest
from yt_dlp.utils import DownloadError

from config import config
from musicbot import linkutils, loader, worker_context
from musicbot.loader import SongError
from musicbot.yt_dlp_plugins.extractor.discord import DiscordAttachmentsIE

from message_link_fakes import (
    LinkChannel,
    LinkGuild,
    gated_track,
    install_extractor_client,
)

URL = "https://discord.com/channels/1/2/3"
LIMIT = 0.01
MAX_ELAPSED = 0.5

MESSAGE = {
    "author": {"username": "alice"},
    "attachments": [
        {
            "id": "10",
            "url": "https://cdn.example/one.mp3",
            "filename": "one.mp3",
        }
    ],
}


class _Http:
    def __init__(self, loop=None):
        self.login_stalls = False
        self.fetch_stalls = False
        self.login_exc = None

    async def close(self):
        pass

    async def static_login(self, token):
        if self.login_stalls:
            await asyncio.Event().wait()
        if self.login_exc:
            raise self.login_exc

    async def get_message(self, channel_id, message_id):
        if self.fetch_stalls:
            await asyncio.Event().wait()
        return MESSAGE


@pytest.fixture
def http(monkeypatch, worker_loop):
    http = _Http()
    install_extractor_client(monkeypatch, lambda loop: http)
    monkeypatch.setattr(linkutils, "HTTP_TIMEOUT", LIMIT)
    return http


def _extract():
    start = time.monotonic()
    try:
        with worker_context.admitting(URL):
            return DiscordAttachmentsIE()._real_extract(URL)
    finally:
        assert time.monotonic() - start < MAX_ELAPSED


def _fails(message):
    with pytest.raises(DownloadError) as info:
        _extract()
    assert info.value.msg == message


def test_a_stalled_login_is_a_download_error(http):
    http.login_stalls = True
    _fails("TimeoutError")


def test_a_stalled_fetch_is_a_download_error(http):
    http.fetch_stalls = True
    _fails("TimeoutError")


def test_a_failed_discord_link_is_a_could_not_load_error(monkeypatch, http):
    ydl = loader._new_downloader()
    # The plugin import loads a second copy of the extractor module, which
    # the fake client is not installed on.
    ydl.add_info_extractor(DiscordAttachmentsIE())
    monkeypatch.setattr(loader, "_downloader", ydl)
    http.login_exc = RuntimeError("bad token")
    with pytest.raises(SongError) as info:
        loader._load_song(
            gated_track(URL, LinkGuild([LinkChannel(2)], guild_id=1))
        )
    assert str(info.value) == config.SONGINFO_ERROR
