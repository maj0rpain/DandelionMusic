import re
import sys
import socket
import ipaddress
import asyncio
from enum import StrEnum
from functools import lru_cache
from dataclasses import dataclass
from traceback import print_exc
from urllib.parse import urlparse
from multiprocessing import current_process
from typing import (
    Awaitable,
    Callable,
    Dict,
    Optional,
    Union,
    List,
    TypeVar,
)

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from spotipy import Spotify
from bs4 import BeautifulSoup
from aiohttp import ClientSession, ClientTimeout
from yarl import URL
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyClientCredentials
from yt_dlp.extractor import gen_extractor_classes
from yt_dlp.extractor.common import InfoExtractor, SearchInfoExtractor
from yt_dlp.extractor.lazy_extractors import (
    LazyLoadExtractor,
    LazyLoadSearchExtractor,
)
from yt_dlp.utils import DownloadError

from config import config
from musicbot.library import FILE_SCHEME
from musicbot.truncation import Truncation, TruncationReason
from musicbot.urltext import (
    ALLOWED_REMOTE_SCHEMES,
    SiteTypes,
    is_single_url,
    spotify_regex,
    url_regex,
)

# Limits on the network calls the extraction workers make. A call that
# blocks holds its lane's worker (load or preload) for every guild using
# that lane, so none may block long. Deliberately not Config settings:
# nobody has a reason to tune them.
# longest wait honoured for one Spotify 429 Retry-After header (seconds)
RETRY_AFTER_MAX = 5
# total time limit of one aiohttp request, or of each Discord API request
# (a first Discord link logs in, then fetches) (seconds)
HTTP_TIMEOUT = 15
# time limit of one Spotify API or token request (seconds)
SPOTIFY_TIMEOUT = 5


def spotify_session() -> requests.Session:
    """A requests session whose retries match spotipy's own defaults,
    except that a Retry-After wait is capped at RETRY_AFTER_MAX.

    Hand-copied from spotipy 2.26.1. connect, read, allowed_methods,
    raise_on_status and backoff_factor are copied from
    Spotify._build_session; total and status are read from
    Spotify.max_retries and status_forcelist from
    Spotify.default_retry_codes. retry_after_max is our one addition.
    tests/test_worker_network_limits.py fails if spotipy drifts."""
    retry = Retry(
        total=Spotify.max_retries,
        connect=None,
        read=False,
        allowed_methods=frozenset(["GET", "POST", "PUT", "DELETE"]),
        status=Spotify.max_retries,
        # the last response is returned once retries run out, so spotipy
        # reports its real status and message
        raise_on_status=False,
        backoff_factor=0.3,
        status_forcelist=Spotify.default_retry_codes,
        retry_after_max=RETRY_AFTER_MAX,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def build_spotify_api(client_id, client_secret) -> Optional[Spotify]:
    if not (client_id or client_secret):
        return None
    try:
        session = spotify_session()
        return Spotify(
            requests_session=session,
            requests_timeout=SPOTIFY_TIMEOUT,
            auth_manager=SpotifyClientCredentials(
                client_id=client_id,
                client_secret=client_secret,
                requests_session=session,
                requests_timeout=SPOTIFY_TIMEOUT,
                cache_handler=MemoryCacheHandler(),
            ),
        )
    except Exception:
        if (
            # avoid printing this twice
            current_process().name
            == "MainProcess"
        ):
            print_exc(file=sys.stderr)
            print(
                "Failed to connect to Spotify API"
                " because of the above exception.",
                file=sys.stderr,
            )
        return None


spotify_api = build_spotify_api(config.SPOTIFY_ID, config.SPOTIFY_SECRET)

ExtractorT = Union[InfoExtractor, LazyLoadExtractor]
EXTRACTORS = gen_extractor_classes()
# how many URLs get_ie remembers the answer for, in each process
EXTRACTOR_CACHE_SIZE = 1024
# The extractors every yt-dlp instance the bot starts may use: all but the
# generic one, which fetches any url it is given. Read by the worker's
# downloader (loader.py) and the piped download process
# (audio_source.py).
ALLOWED_EXTRACTORS = ("default", "-generic")
YT_IE = next(ie for ie in EXTRACTORS if ie.IE_NAME == "youtube")
YT_SEARCH_IE = next(ie for ie in EXTRACTORS if ie.IE_NAME == "youtube:search")
headers = {}

# aiohttp binds a ClientSession to whatever loop is running when it is
# constructed and refuses to be driven from any other one, raising
# "Timeout context manager should be used inside a task". This module
# runs under three loops - the bot's own, in the bot's process, and
# the worker context's loop, which drives the Spotify page lookups in
# each extraction lane's worker - so a session must belong to the loop
# that uses it.
# Keep one session per loop instead of a single global one.
_sessions: Dict[asyncio.AbstractEventLoop, ClientSession] = {}


async def init():
    get_session()


async def stop():
    session = _sessions.pop(asyncio.get_running_loop(), None)
    if session is None:
        return
    await session.close()
    # according to aiohttp docs, we need to wait a little after closing session
    await asyncio.sleep(0.5)


def get_session() -> ClientSession:
    """The ClientSession belonging to the calling loop, opened on
    first use. Never cache what this returns across loops (and never
    `from linkutils import _sessions` at another module's top level) -
    always call it from inside the coroutine that does the request."""
    loop = asyncio.get_running_loop()
    session = _sessions.get(loop)
    if session is None:
        session = _sessions[loop] = ClientSession(
            headers=headers, timeout=ClientTimeout(total=HTTP_TIMEOUT)
        )
    return session


def _legacy_ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    """The IPv4 address a legacy spelling (`127.1`, `2130706433`,
    `0x7f000001`, `0177.0.0.1`) stands for, as getaddrinfo reads it;
    `None` for anything else. Parses the text only; no DNS lookup."""
    if ":" in host or not re.fullmatch(r"[0-9a-fx.]+", host):
        return None
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def _is_disallowed_host(host: Optional[str]) -> bool:
    """True for localhost and literal loopback, private, link-local or
    unspecified addresses. Reads the text only; no DNS lookup."""
    if not host:
        return True
    host = host.rstrip(".").lower()
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = _legacy_ipv4(host)
        if address is None:
            return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_unspecified
    )


def _is_fetchable(scheme: str, host: Optional[str]) -> bool:
    """Whether the bot may fetch a url of this scheme and host: an
    allowed remote scheme (any case) and a host that is not disallowed."""
    return scheme.lower() in ALLOWED_REMOTE_SCHEMES and not (
        _is_disallowed_host(host)
    )


# Hosts of link shorteners; matched exactly (case-insensitive).
SHORT_LINK_HOSTS = frozenset(
    {"on.soundcloud.com", "spotify.link", "spotify.app.link"}
)


class SpotifyPlaylistTypes(StrEnum):
    PLAYLIST = "playlist"
    ALBUM = "album"


class SpotifyApiReturnedNothing(Exception):
    """The Spotify API answered a playlist or album request with nothing."""


@dataclass
class SpotifyTracks:
    """Links of a Spotify playlist or album. `truncation` is set when
    the playlist was cut short; it is `None` when every reported track
    was fetched."""

    links: List[str]
    truncation: Optional[Truncation] = None


@dataclass
class SpotifyTrack:
    """A single Spotify track, resolved to the YouTube search query that
    finds it; the loader runs the search."""

    query: str


def download_error(e: Exception) -> DownloadError:
    """A DownloadError for e, named by its type when its message is empty
    (a TimeoutError stringifies empty)."""
    return DownloadError(str(e) or type(e).__name__)


# Most redirects any followed link (short or custom link, or page fetch)
# may take (aiohttp's own default).
_MAX_REDIRECTS = 10


class RefusedRedirect(Exception):
    """A redirect (of a short or custom link, or a page fetch) was refused:
    its target is a disallowed host or not an allowed remote scheme, or
    the hop limit was hit."""


async def _follow(url: str, read):
    """Follow url's redirects hop by hop and return `await read(response,
    url)` for the final response, read while it is open: one GET per hop
    with redirects disabled, each target checked before it is requested.
    Raises RefusedRedirect on a refused hop or too many hops; a 4xx/5xx
    raises aiohttp's ClientResponseError, and network or timeout errors
    propagate as they are. A redirect status with no Location is the final
    response."""
    for _ in range(_MAX_REDIRECTS + 1):
        async with get_session().get(url, allow_redirects=False) as response:
            response.raise_for_status()
            location = response.headers.get("Location")
            if not (300 <= response.status < 400 and location):
                return await read(response, url)
            target = response.url.join(URL(location))
        if not _is_fetchable(target.scheme, target.host):
            raise RefusedRedirect(f"redirect to {target} refused")
        url = str(target)
    raise RefusedRedirect(f"more than {_MAX_REDIRECTS} redirects")


async def resolve_redirects(url: str) -> str:
    """The last URL a link's redirects lead to, as requested (not
    re-parsed): one GET per hop with redirects disabled, the body never
    read. Each hop's target is checked before it is requested. Raises
    RefusedRedirect on a refused hop or too many hops; a 4xx/5xx raises
    aiohttp's ClientResponseError, and network or timeout errors propagate
    as they are."""

    async def final_url(response, url):
        return url

    return await _follow(url, final_url)


async def get_soup(url: str) -> BeautifulSoup:
    """The page url's redirects lead to, parsed from the final response
    alone. Redirects are followed as in resolve_redirects."""

    async def parse(response, url):
        return BeautifulSoup(await response.text(), "html.parser")

    return await _follow(url, parse)


T = TypeVar("T")


async def _scrape_track(url: str) -> tuple[str, str]:
    """A track's title and artist, read from its public page."""
    soup = await get_soup(url)

    title_str = soup.find("title").string
    # Match "Title - song and lyrics by Artist | Spotify"
    match = re.match(
        r"(.*) - song(?: and lyrics)? by (.*) \| Spotify", title_str
    )
    if match:
        return match.group(1), match.group(2)
    # Fallback if regex doesn't match
    return title_str, ""


def _log_api_error(kind: str, code: str) -> None:
    """Logs the exception being handled as a Spotify API error."""
    print(
        f"ERROR: Spotify API returned error for {kind} {code}:",
        file=sys.stderr,
    )
    print_exc(file=sys.stderr)


async def _api_or_public_page(
    read_api: Callable[[], T],
    read_page_without_api: Callable[[], Awaitable[T]],
    read_page_after_api_error: Callable[[], Awaitable[T]],
    kind: str,
    code: str,
) -> T:
    """Reads through the Spotify API when it is set up; when that raises,
    logs it and reads the public page instead. `read_api` is synchronous,
    the page reads are async."""
    if not spotify_api:
        return await read_page_without_api()
    try:
        return read_api()
    except Exception:
        _log_api_error(kind, code)
        # raised inside the except, so the API error is its context
        return await read_page_after_api_error()


async def fetch_spotify(
    url: str,
) -> Union[SpotifyTrack, SpotifyTracks]:
    """Resolves a Spotify track to its search query, or loads a Spotify
    playlist's links"""
    match = spotify_regex.match(url)
    # strip any extra parts
    url = match.group()
    url_type = match.group("type")
    if url_type != "track":
        return await fetch_spotify_playlist(
            url, SpotifyPlaylistTypes(url_type), match.group("code")
        )

    code = match.group("code")

    def read_api():
        track_data = spotify_api.track(code)
        return track_data["name"], track_data["artists"][0]["name"]

    title, artist = await _api_or_public_page(
        read_api,
        lambda: _scrape_track(url),
        lambda: _scrape_track(url),
        "track",
        code,
    )

    if artist:
        query = f'{title} - {artist} "Topic"'
    else:
        query = f'{title} "Topic"'

    return SpotifyTrack(query)


async def fetch_spotify_playlist(
    url: str, list_type: SpotifyPlaylistTypes, code: str
) -> SpotifyTracks:
    """Returns the playlist's or album's Spotify links, with a `Truncation`
    when it was cut short."""

    return await _api_or_public_page(
        lambda: fetch_playlist_with_api(list_type, code),
        lambda: _scrape_playlist(url, TruncationReason.NO_API),
        lambda: _scrape_playlist(url, TruncationReason.API_UNAVAILABLE),
        list_type,
        code,
    )


async def _scrape_playlist(
    url: str, reason: TruncationReason
) -> SpotifyTracks:
    """The links the playlist's public page lists, truncated with
    `reason` when it reports more tracks than it lists."""
    soup = await get_soup(url)
    results = soup.find_all(attrs={"name": "music:song", "content": True})
    count_tag = soup.find(attrs={"name": "music:song_count", "content": True})
    try:
        total = int(count_tag["content"]) if count_tag else None
    except ValueError:
        total = None

    links = [item["content"] for item in results]
    return SpotifyTracks(links, Truncation.of(total, len(links), reason))


def fetch_playlist_with_api(
    list_type: SpotifyPlaylistTypes, code: str
) -> SpotifyTracks:
    tracks = []
    truncation = None
    pages = 0
    api_failed = False
    first_total = None
    try:
        if list_type == SpotifyPlaylistTypes.ALBUM:
            results = spotify_api.album_tracks(code)
        elif list_type == SpotifyPlaylistTypes.PLAYLIST:
            results = spotify_api.playlist_items(code)

        if results:
            first_total = results.get("total")
            while results:
                tracks.extend(results["items"])
                pages += 1
                results = spotify_api.next(results)
        else:
            raise SpotifyApiReturnedNothing(
                f"Spotify API returned nothing for {list_type} {code}"
            )
    except Exception:
        if not pages:
            raise
        _log_api_error(list_type, code)
        api_failed = True

    links = []
    for item in tracks:
        track = item.get("track", item)
        if track is None:
            # Spotify sends "track": null for removed/unavailable songs
            continue
        try:
            links.append(track["external_urls"]["spotify"])
        except KeyError as e:
            print(
                f"Warning: Cannot extract URL from {item}:"
                f" field {e.args[0]!r} is missing",
                file=sys.stderr,
            )
    if api_failed:
        truncation = Truncation.of(
            first_total, len(links), TruncationReason.API_ERROR
        )
    return SpotifyTracks(links, truncation)


@lru_cache(maxsize=EXTRACTOR_CACHE_SIZE)
def get_ie(url: str) -> Optional[ExtractorT]:
    """The first non-generic extractor that claims the URL, or None.
    Both answers are remembered: EXTRACTORS never changes after import,
    and an extractor's claim is taken to depend on the URL alone."""
    for ie in EXTRACTORS:
        if ie.suitable(url) and ie.IE_NAME != "generic":
            return ie
    return None


def has_supported_extension(name: str) -> bool:
    """The one supported-extension rule: whether a file name or a URL's
    path ends in one of SUPPORTED_EXTENSIONS, in any letter case."""
    return name.lower().endswith(config.SUPPORTED_EXTENSIONS)


def _is_search_extractor(ie: Optional[ExtractorT]) -> bool:
    """Whether ie is of yt-dlp's search-extractor family. A lazy class
    does not subclass the real base class, only its lazy stand-in."""
    return ie is not None and issubclass(
        ie, (SearchInfoExtractor, LazyLoadSearchExtractor)
    )


def _is_word_colon_word(url: str) -> bool:
    """True for plain word:word text that is not a URL: it is not a single
    URL (scheme:// or a spotify: URI) and its first colon is not followed
    by "/" (file:/ and concat:/ keep their classification)."""
    return not is_single_url(url) and not url.partition(":")[2].startswith("/")


def identify_url(url: str) -> Union[SiteTypes, ExtractorT]:
    if not url_regex.fullmatch(url):
        return SiteTypes.NOT_URL

    # A search extractor may still claim word:word text (ytsearch:,
    # scsearch:), otherwise it is a search query.
    if _is_word_colon_word(url):
        ie = get_ie(url)
        return ie if _is_search_extractor(ie) else SiteTypes.NOT_URL

    if spotify_regex.match(url):
        return SiteTypes.SPOTIFY

    if url.startswith(FILE_SCHEME):
        if not config.ENABLE_LOCAL_LIBRARY:
            return SiteTypes.UNKNOWN
        return SiteTypes.LOCAL_LIBRARY

    parsed = urlparse(url)
    if (parsed.hostname or "").lower() in SHORT_LINK_HOSTS:
        return SiteTypes.SHORT_LINK

    if not _is_fetchable(parsed.scheme, parsed.hostname):
        return SiteTypes.UNKNOWN

    if ie := get_ie(url):
        return ie

    if has_supported_extension(parsed.path):
        return SiteTypes.CUSTOM

    # If no match
    return SiteTypes.UNKNOWN


def get_site_type(url: str) -> SiteTypes:
    type_ = identify_url(url)
    if not isinstance(type_, SiteTypes):
        return SiteTypes.YT_DLP
    return type_
