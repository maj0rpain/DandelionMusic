"""The worker's downloader: the options its extractors read, the generic
extractor no hop of an extraction can reach, and the extractors that still
work in it."""

import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from bs4 import BeautifulSoup
from yt_dlp.extractor.common import InfoExtractor

from musicbot import linkutils, loader, worker_context
from musicbot.yt_dlp_plugins.extractor.discord import DiscordAttachmentsIE
from musicbot.yt_dlp_plugins.extractor.suno import SunoAIIE
from message_link_fakes import (
    LINK,
    FakeHTTPClient,
    install_fake_discord_client,
)


@pytest.fixture(scope="module")
def youtube_extractor():
    return loader._new_downloader().get_info_extractor("Youtube")


def test_youtube_extractor_reads_tv_fallback_after_default_clients(
    youtube_extractor,
):
    assert youtube_extractor._configuration_arg("player_client") == [
        "default",
        "tv",
    ]


def test_bgutil_provider_reads_its_base_url(youtube_extractor):
    got = youtube_extractor._configuration_arg(
        "base_url", ie_key="youtubepot-bgutilhttp"
    )
    assert got == ["http://bgutil-provider:4416"]


class _SilentHandler(BaseHTTPRequestHandler):
    """Answers every request with an error and logs nothing."""

    def log_message(self, *args):
        pass


class _CountingServer(HTTPServer):
    connections = 0

    def get_request(self):
        self.connections += 1
        return super().get_request()


@pytest.fixture
def listener():
    """A local server counting the connections made to it."""
    server = _CountingServer(("127.0.0.1", 0), _SilentHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _assert_never_fetched(ydl, listener, url, ie_key):
    """Extracting `url` of the listener, pinned to `ie_key`, returns
    nothing and makes no connection."""
    url = url.format(port=listener.server_port)
    assert ydl.extract_info(url, False, ie_key) is None
    assert listener.connections == 0


def _list_a_generic_entry(ydl):
    listed = ydl.process_ie_result(
        {
            "_type": "playlist",
            "id": "p",
            "extractor": "fake",
            "extractor_key": "Fake",
            "webpage_url": "https://list.test/p",
            "entries": [
                {
                    "_type": "url",
                    "url": "https://list.test/a",
                    "ie_key": "Generic",
                }
            ],
        },
        download=False,
    )
    assert [e["url"] for e in listed["entries"]] == ["https://list.test/a"]


def _ask_for_the_generic_extractor(ydl):
    assert ydl.get_info_extractor("Generic").ie_key() == "Generic"


@pytest.mark.parametrize(
    "url, ie_key",
    [
        ("view-source:http://127.0.0.1:{port}/x", "ViewSource"),
        ("http://127.0.0.1:{port}/x", "Generic"),
    ],
    ids=["forwarded", "pinned"],
)
@pytest.mark.parametrize(
    "use_first",
    [
        lambda ydl: None,
        _list_a_generic_entry,
        _ask_for_the_generic_extractor,
    ],
    ids=["fresh", "after-a-generic-entry", "after-asking-for-generic"],
)
def test_a_url_only_the_generic_extractor_takes_is_never_fetched(
    listener, use_first, url, ie_key
):
    ydl = loader._new_downloader()
    use_first(ydl)
    _assert_never_fetched(ydl, listener, url, ie_key)


class _EmbeddingIE(InfoExtractor):
    """Lists the embeds of a fixed page it never fetches."""

    _VALID_URL = r"https://embeds\.test/.*"
    IE_NAME = "fakeembeds"

    def _real_extract(self, url):
        page = (
            '<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ">'
            "</iframe>"
        )
        return self.playlist_result(
            self._extract_generic_embeds(url, page), "p"
        )


def test_an_extractor_still_finds_a_fetched_pages_embeds(listener):
    ydl = loader._new_downloader()
    ydl.add_info_extractor(_EmbeddingIE())

    found = ydl.extract_info(
        "https://embeds.test/p", False, _EmbeddingIE.ie_key()
    )

    assert [(e["ie_key"], e["url"]) for e in found["entries"]] == [
        ("Youtube", "https://www.youtube.com/embed/dQw4w9WgXcQ")
    ]
    _assert_never_fetched(
        ydl, listener, "view-source:http://127.0.0.1:{port}/x", "ViewSource"
    )


def test_a_suno_link_is_extracted(monkeypatch, worker_loop):
    async def get_soup(url):
        return BeautifulSoup(
            "<title>Night Drive | Suno</title>"
            '<meta property="og:audio" content="https://cdn.test/a.mp3">'
            '<meta property="og:image" content="https://cdn.test/a.png">',
            "html.parser",
        )

    monkeypatch.setattr(linkutils, "get_soup", get_soup)
    song = loader._new_downloader().extract_info(
        "https://suno.com/song/abc123", False, SunoAIIE.ie_key()
    )
    assert song["title"] == "Night Drive"


def test_an_admitted_message_link_is_extracted(monkeypatch, worker_loop):
    install_fake_discord_client(monkeypatch)
    # yt-dlp loads the plugin as a module of its own, apart from the one
    # the fakes patch
    plugin = sys.modules["yt_dlp_plugins.extractor.discord"]
    monkeypatch.setattr(plugin, "HTTPClient", FakeHTTPClient)
    monkeypatch.setattr(plugin, "_client", None)
    with worker_context.admitting(LINK):
        found = loader._new_downloader().extract_info(
            LINK, False, DiscordAttachmentsIE.ie_key()
        )
    assert [e["title"] for e in found["entries"]] == ["a.mp3", "b.mp3"]
