"""No single guild's Spotify or aiohttp request can hold its extraction
lane's worker for long.

Song loading is called directly with Spotify failures faked; the
Spotify session is driven against a local server that always answers
429 with a huge Retry-After, with urllib3's sleep recorded; and
get_session()'s timeout is read off the session it returns. HTTP_TIMEOUT
bounds one request, not a whole redirect follow or Spotify lookup: those
outlast it here and still load.
"""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp
import pytest
import requests
from bs4 import BeautifulSoup
from spotipy import Spotify
from spotipy.exceptions import SpotifyException, SpotifyOauthError

from config import config
from musicbot import linkutils, loader
from musicbot.loader import SongError
from musicbot.yt_dlp_plugins.extractor.suno import SunoAIIE
from helpers import run

TRACK = "https://open.spotify.com/track/abc123"


class _FailingApi:
    def __init__(self, exc):
        self.exc = exc

    def track(self, url):
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [
        SpotifyException(429, -1, "rate limited"),
        SpotifyOauthError("token request failed"),
        requests.exceptions.RetryError("too many 429 responses"),
        TimeoutError(),
        aiohttp.ClientConnectionError("connection dropped"),
    ],
    ids=["api", "oauth", "token-retry", "timeout", "aiohttp"],
)
def test_a_failed_spotify_lookup_is_a_could_not_load_error(
    monkeypatch, worker_loop, exc
):
    page_error = aiohttp.ClientConnectionError("page down")

    async def get_soup(url):
        raise page_error

    monkeypatch.setattr(linkutils, "spotify_api", _FailingApi(exc))
    monkeypatch.setattr(linkutils, "get_soup", get_soup)
    with pytest.raises(SongError) as info:
        loader._load_song(TRACK)
    assert str(info.value) == config.SONGINFO_ERROR
    assert info.value.__cause__ is page_error
    assert page_error.__context__ is exc


class _Always429(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        self.send_response(429)
        self.send_header("Retry-After", "3600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def rate_limiting_server():
    _Always429.hits = 0
    server = HTTPServer(("127.0.0.1", 0), _Always429)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    server.server_close()


def test_a_rate_limited_request_retries_briefly_then_gives_up(
    monkeypatch, rate_limiting_server
):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    with pytest.raises(requests.exceptions.RetryError):
        linkutils.spotify_session().get(rate_limiting_server)
    assert _Always429.hits == Spotify.max_retries + 1  # and its retries
    assert sleeps
    assert max(sleeps) <= linkutils.RETRY_AFTER_MAX


@pytest.fixture
def api():
    return linkutils.build_spotify_api("id", "secret")


def test_build_spotify_api_gives_both_clients_the_capped_session(api):
    for session in (api._session, api.auth_manager._session):
        retry = session.get_adapter("https://api.spotify.com").max_retries
        assert retry.total == Spotify.max_retries
        assert retry.status == Spotify.max_retries
        assert retry.retry_after_max == linkutils.RETRY_AFTER_MAX
        assert 429 in retry.status_forcelist


def test_build_spotify_api_bounds_the_token_request(api):
    assert api.requests_timeout == linkutils.SPOTIFY_TIMEOUT
    assert api.auth_manager.requests_timeout == linkutils.SPOTIFY_TIMEOUT


def test_our_spotify_retry_matches_spotipys_own():
    ours = vars(
        linkutils.spotify_session().get_adapter("https://x").max_retries
    )
    theirs = vars(
        Spotify(auth="x")._session.get_adapter("https://x").max_retries
    )
    # urllib3 gives its own Retry a default retry_after_max; ours is capped
    ours.pop("retry_after_max")
    theirs.pop("retry_after_max", None)
    assert ours == theirs


def test_build_spotify_api_writes_no_token_cache_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    api = linkutils.build_spotify_api("id", "secret")
    token = {"access_token": "t", "expires_at": 9999999999}
    api.auth_manager.cache_handler.save_token_to_cache(token)
    assert api.auth_manager.cache_handler.get_cached_token() == token
    assert list(tmp_path.iterdir()) == []


def test_build_spotify_api_without_credentials_is_none():
    assert linkutils.build_spotify_api(None, None) is None


def test_build_spotify_api_returns_none_when_construction_fails(
    monkeypatch,
):
    def boom(*args, **kwargs):
        raise RuntimeError("no spotify")

    monkeypatch.setattr(linkutils, "Spotify", boom)
    assert linkutils.build_spotify_api("id", "secret") is None


def test_every_http_session_has_the_total_timeout(no_sleep):
    async def scenario():
        try:
            return linkutils.get_session().timeout.total
        finally:
            await linkutils.stop()

    assert run(scenario()) == linkutils.HTTP_TIMEOUT


@pytest.fixture
def outlasting(monkeypatch, worker_loop):
    """Patches a module's coroutine function with a fake that answers
    `result` only after the (shortened) HTTP time limit has passed."""
    limit = 0.01
    monkeypatch.setattr(linkutils, "HTTP_TIMEOUT", limit)

    def patch(module, name, result):
        async def answer_late(url):
            await asyncio.sleep(limit * 5)
            return result

        monkeypatch.setattr(module, name, answer_late)

    return patch


def test_a_slow_short_link_follow_still_loads(monkeypatch, outlasting):
    resolved = "https://soundcloud.com/artist/track"
    outlasting(loader, "resolve_redirects", resolved)
    monkeypatch.setattr(loader, "extract_info", lambda url, ie: {"url": "s"})
    song = loader._load_song("https://on.soundcloud.com/AbC123").songs[0]
    assert song.webpage_url == resolved


def test_a_slow_custom_link_follow_still_loads(outlasting):
    final = "https://cdn.example/signed/abc123"
    outlasting(loader, "resolve_redirects", final)
    song = loader._load_song("https://public.example/song.mp3").songs[0]
    assert song.url == final


def test_a_slow_spotify_fetch_still_loads(outlasting):
    links = ["https://open.spotify.com/track/1"]
    outlasting(loader, "fetch_spotify", linkutils.SpotifyTracks(links, None))
    result = loader._load_song("https://open.spotify.com/playlist/p")
    assert [song.webpage_url for song in result.songs] == links


def test_a_slow_suno_page_fetch_still_loads(outlasting):
    page = BeautifulSoup(
        "<title>Tune | Suno</title>"
        '<meta property="og:audio" content="https://cdn.example/a.mp3">'
        '<meta property="og:image" content="https://cdn.example/a.png">',
        "html.parser",
    )
    outlasting(linkutils, "get_soup", page)
    info = SunoAIIE()._real_extract("https://suno.com/song/abc123")
    assert (info["url"], info["title"]) == (
        "https://cdn.example/a.mp3",
        "Tune",
    )
