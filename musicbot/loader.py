import sys
import atexit
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum, StrEnum
from traceback import print_exc
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context as mp_context
from typing import Dict, List, Optional, Union

from yt_dlp import YoutubeDL
from yt_dlp.extractor.generic import GenericIE
from yt_dlp.utils import DownloadError

from config import config
from musicbot import library
from musicbot.message_link import CheckedTrack, is_message_link, named_message
from musicbot.audiotags import nice_title, read_tags
from musicbot.song import LoadResult, Song
from musicbot.stdio import wrap_stdio
from musicbot.linkutils import (
    ALLOWED_EXTRACTORS,
    YT_IE,
    YT_SEARCH_IE,
    ExtractorT,
    SpotifyTrack,
    SpotifyTracks,
    fetch_spotify,
    identify_url,
    resolve_redirects,
    init as init_session,
    stop as stop_session,
)
from musicbot.urltext import SiteTypes, normalize_track

_context = mp_context("spawn")


class LoaderProcess(_context.Process):
    def run(self):
        try:
            super().run()
        # suppress noisy errors that happen on Ctrl+C
        except (KeyboardInterrupt, InterruptedError):
            pass


# The two extraction lanes: each is its own single-worker process pool.
# The preload lane serves only preload()'s extraction, so playback never
# waits behind a user-requested load; the load lane serves every other
# loader call. A fixed property of the code, not a Config setting.
class Lane(StrEnum):
    LOAD = "load"
    PRELOAD = "preload"


# Importing this module changes no process-global state: everything
# below is None, or empty, until init() (in the bot's process) or
# _init_worker() (in the spawned extraction worker) sets it up.
_pools: Dict[Lane, ProcessPoolExecutor] = {}
# the worker's own event loop and downloader - read by extraction here
# and by the Discord-attachment and Suno yt-dlp plugins
# (`from musicbot.loader import _loop`)
_loop: Optional[asyncio.AbstractEventLoop] = None
_downloader: Optional[YoutubeDL] = None
# empty at import, filled at run time: _preloading by preload() in the
# bot's process, _site_locks by extract_info() in the worker
_preloading = {}
_site_locks = {}
# the link of the one message this worker may fetch, held only for the duration
# of one _load_song; admits_link() reads it
_admitted_link: Optional[str] = None


def admits_link(url: str) -> bool:
    """The one admitted-link rule: a message link may be fetched only if
    it names the same message as the link admitted for the current load,
    whichever attachment it names and whichever Discord host it is on.
    True for anything that is not a message link. Read by the load
    body's early check and by the Discord-attachments extractor."""
    message = named_message(url)
    if message is None:
        return True
    return _admitted_link is not None and message == named_message(
        _admitted_link
    )


class _Downloader(YoutubeDL):
    """Keeps the generic extractor out of reach of every url, once
    `allowed_extractors` has left it out at the start."""

    def get_info_extractor(self, ie_key):
        """As the base method, but the generic extractor is made afresh
        and never registered: the base method would add it for the rest of
        the worker's life. yt-dlp asks for it for a playlist entry keyed
        `Generic` and to find the embeds in a page already fetched."""
        if ie_key == GenericIE.ie_key():
            return GenericIE(self)
        return super().get_info_extractor(ie_key)


def _new_downloader() -> YoutubeDL:
    return _Downloader(
        {
            "format": "bestaudio/best",
            "extract_flat": "in_playlist",
            "noplaylist": True,
            "allowed_extractors": list(ALLOWED_EXTRACTORS),
            "cookiefile": config.COOKIE_PATH,
            "quiet": True,
            "extractor_args": {
                "youtube": {"player_client": ["default", "tv"]},
                "youtubepot-bgutilhttp": {
                    "base_url": ["http://bgutil-provider:4416"]
                },
            },
            "ignoreerrors": "only_download",
            # "verbose": True
            # "remote_components": "ejs:npm"
        }
    )


def _init_worker():
    """Runs once inside the spawned worker, before any extraction."""
    global _loop, _downloader
    wrap_stdio()
    _loop = asyncio.new_event_loop()
    _loop.run_until_complete(init_session())
    _downloader = _new_downloader()
    atexit.register(_teardown_worker)


def _teardown_worker():
    _loop.run_until_complete(stop_session())


def _noop():
    pass


def init():
    """Sets up the loader for the bot's process:
    installs LoaderProcess and starts both extraction lanes' workers,
    warming them up concurrently. A second call does nothing. If a
    warm-up raises, init() raises it with both pools left in _pools."""
    if _pools:
        return
    _context.Process = LoaderProcess
    for lane in Lane:
        _pools[lane] = _new_pool()
    # wake both up to spawn the processes immediately, together
    futures = [_pools[lane].submit(_noop) for lane in Lane]
    for future in futures:
        future.result()


def shutdown():
    """Stops both extraction workers. Safe without init(), and twice."""
    pools = [_pools[lane] for lane in Lane if lane in _pools]
    _pools.clear()
    for pool in pools:
        pool.shutdown(wait=True, cancel_futures=True)


# How long before a stream url's expiry (see _parse_expire) preload
# re-extracts it, and how long it trusts a stream url that has no usable
# one. They reflect how hosts sign urls, so they are not Config settings.
EXPIRY_MARGIN = timedelta(minutes=10)
UNKNOWN_EXPIRY_MAX_AGE = timedelta(minutes=10)


def _now() -> datetime:
    """The loader's clock seam: tests monkeypatch it."""
    return datetime.now(timezone.utc)


class LoaderNotRunning(RuntimeError):
    """A loader call was made with no extraction worker running."""


class SongError(Exception):
    pass


class Preload(Enum):
    """What preload() did. It defines no __bool__: compare with `is`.

    FAILED: an extraction was needed and failed.
    CURRENT: nothing needed extracting - the song has no webpage_url, is a
    local-library song, has a stream url not within EXPIRY_MARGIN of its
    expiry (or, for a song not from a custom link, the link is its own
    stream), has a stream url with no usable expiry extracted less
    than UNKNOWN_EXPIRY_MAX_AGE ago - and, for a piped song, carries its
    download info - or another caller's in-flight extraction of it
    succeeded.
    EXTRACTED: this call ran an extraction and updated the song.
    """

    FAILED = "failed"
    CURRENT = "current"
    EXTRACTED = "extracted"


def extract_info(url: str, ie: ExtractorT) -> Optional[dict]:
    try:
        return _downloader.extract_info(url, False, ie.ie_key())
    except DownloadError:
        return None


async def search_youtube(title: str, count: int = 1) -> list[Song]:
    """See _search_youtube: a non-empty list of songs, or SongError."""
    return await _run_sync(Lane.LOAD, _search_songs, title, count)


def _search_songs(title: str, count: int = 1) -> list[Song]:
    songs = []
    for data in _search_youtube(title, count):
        song = Song(SiteTypes.YT_DLP, webpage_url=data["url"])
        song.update(data)
        songs.append(song)
    return songs


def _search_youtube(title: str, count: int = 1) -> list[dict]:
    """Searches youtube for the video title.
    Returns the search's entries, never empty. Raises SongError with
    SONGINFO_ERROR when extraction failed, or SEARCH_NO_RESULTS when
    nothing was found."""

    r = extract_info(f"ytsearch{count}:{title}", YT_SEARCH_IE)

    if r is None:
        raise SongError(config.SONGINFO_ERROR)
    if not r["entries"]:
        raise SongError(config.SEARCH_NO_RESULTS)

    return r["entries"]


@dataclass(frozen=True)
class _QueuedPage:
    """A queued song's page URL, loaded again under the admitted link of
    the checked track that queued it."""

    url: str
    checked: CheckedTrack


Loadable = Union[str, CheckedTrack, _QueuedPage]


async def load_song(track: Union[str, CheckedTrack]) -> LoadResult:
    """Loads a plain track or one the message-link gate checked."""
    return await _load(Lane.LOAD, track)


async def _load(lane: Lane, track: Loadable) -> LoadResult:
    """Runs _load_song in the given lane and stamps the result: each
    song with the time and, when `track` is a checked track with an
    admitted link, with that checked track."""
    result = await _run_sync(lane, _load_song, track)
    now = _now()
    queued_by = None
    if isinstance(track, CheckedTrack) and track.admitted_link is not None:
        queued_by = track
    for song in result.songs:
        song.extracted_at = now
        song.checked_track = queued_by
    return result


async def load_local_songs(tracks: List[str]) -> List[Optional[Song]]:
    """Loads a batch of local-library tracks in one executor call.
    Returns a list parallel to `tracks`, None wherever a file could not
    be loaded.

    What this saves is the round trip, not the subprocess. Every call
    into a lane's single-worker pool is an IPC round trip that queues
    behind whatever extraction is already running in that lane, so
    queueing an album used to mean a dozen of them and queueing a
    discography hundreds - one
    call covers the batch instead. It still goes through the pool,
    because a local track's work is a mutagen tag read: mostly pure
    Python, and therefore holding the GIL. On a thread it would be
    contending with the event loop and discord.py's audio-player
    thread for as long as the batch takes, which is the hazard
    _search_lock exists for in musicbot.commands.library. Measured over
    300 tracks the pool is no slower than a thread anyway (247ms
    against 254ms), so there is nothing to trade away.

    Refuses anything that is not a local-library URI. The other
    branches of _load_song can return several songs for one track
    (a playlist), which would silently break the one-entry-per-input
    contract the caller relies on to report which files it skipped.
    """
    for track in tracks:
        if identify_url(track) is not SiteTypes.LOCAL_LIBRARY:
            raise ValueError(f"not a local library track: {track!r}")
    return await _run_sync(Lane.LOAD, _load_local_songs, tracks)


def _load_local_songs(tracks: List[str]) -> List[Optional[Song]]:
    songs: List[Optional[Song]] = []
    for track in tracks:
        # One bad file must not cost the caller the rest of the batch -
        # the browser reports the missing ones by name. SongError is
        # the expected way that happens (a file the index has and the
        # disk no longer does); anything else - an unparseable URI, a
        # stale mount refusing resolve() - is unexpected but just as
        # local to the one track, and the per-track path this replaced
        # kept everything queued up to the failure rather than losing
        # the batch.
        try:
            songs.append(_load_song(track).songs[0])
        except SongError:
            songs.append(None)
        except Exception as e:
            print(f"loader: loading {track!r} failed: {e}", file=sys.stderr)
            songs.append(None)
    return songs


@contextmanager
def _songinfo_errors():
    """Any failure inside the block is a SONGINFO_ERROR."""
    try:
        yield
    except Exception as e:
        raise SongError(config.SONGINFO_ERROR) from e


def _search_track(query: str) -> dict:
    """The top YouTube hit for `query`, fully extracted: a search hit is
    flat (a watch link, no stream), so it is extracted for the song's
    stream. Raises SongError with SONGINFO_ERROR when that fails."""
    hit = _search_youtube(query)[0]
    data = extract_info(hit["url"], YT_IE)
    if data is None:
        raise SongError(config.SONGINFO_ERROR)
    return data


def _search_spotify_track(track: SpotifyTrack) -> dict:
    """The first YouTube result for a Spotify track. Any failure is a
    SONGINFO_ERROR, as a failed Spotify fetch is."""
    with _songinfo_errors():
        return _search_track(track.query)


# Every format field yt-dlp defines (`available_at`, the wait before a
# stream URL answers, among them) and the page's identity; a field yt-dlp
# adds later is kept with no change here.
_DOWNLOAD_INFO_KEYS = (
    *YoutubeDL._format_fields,
    "id",
    "extractor_key",
    "webpage_url",
    "title",
)


def _download_info(data: dict) -> dict:
    """The JSON-serializable dict `yt-dlp --load-info-json` needs to
    download the chosen format: every kept key is the extraction's own
    (its webpage_url is the extracted page, never a search's words or a
    Spotify link), and a key the extraction lacks is left out, never
    written as None. `sanitize_info` makes every value a plain JSON
    type and stamps its own `epoch`, `_type` and `_version`, as yt-dlp
    does for `--write-info-json`."""
    kept = {k: data[k] for k in _DOWNLOAD_INFO_KEYS if data.get(k) is not None}
    return YoutubeDL.sanitize_info(kept, remove_private_keys=True)


def _load_song(track: Loadable) -> LoadResult:
    """Loads `track`, the one place a checked track is unpacked. A
    message link is fetched only when the checked track's admitted link
    admits it; that link is held for this load alone, and a plain string
    holds none."""
    global _admitted_link
    if isinstance(track, CheckedTrack):
        _admitted_link = track.admitted_link
        track = track.track
    elif isinstance(track, _QueuedPage):
        _admitted_link = track.checked.admitted_link
        track = track.url
    else:
        _admitted_link = None
    try:
        return _load_song_body(track)
    finally:
        _admitted_link = None


def _load_song_body(track: str) -> LoadResult:
    """The load body, run while `_load_song` holds the admitted link."""
    track = normalize_track(track)
    truncation = None
    host = identify_url(track)

    # Only here for the friendlier SONGINFO_UNSUPPORTED reply; the
    # extractor's check is the one that covers hops and re-extraction.
    if not admits_link(track):
        raise SongError(config.SONGINFO_UNSUPPORTED)

    followed = None
    if host == SiteTypes.SHORT_LINK:
        # the short link is followed here once; its result is followed
        # again in the custom-link branch only when normalizing changed it
        with _songinfo_errors():
            followed = _loop.run_until_complete(resolve_redirects(track))
        track = normalize_track(followed)
        host = identify_url(track)
        # the message-link gate ran on the short link as typed; a
        # resolved Discord message link would skip it
        if host == SiteTypes.NOT_URL or is_message_link(track):
            raise SongError(config.SONGINFO_UNSUPPORTED)

    if host == SiteTypes.NOT_URL:
        data = _search_track(track)
        host = SiteTypes.YT_DLP

    elif host in (SiteTypes.UNKNOWN, SiteTypes.SHORT_LINK):
        raise SongError(config.SONGINFO_UNSUPPORTED)

    elif host == SiteTypes.SPOTIFY:
        with _songinfo_errors():
            data = _loop.run_until_complete(fetch_spotify(track))
        if isinstance(data, SpotifyTrack):
            data = _search_spotify_track(data)
        elif isinstance(data, SpotifyTracks):
            truncation = data.truncation
            data = [{"url": url} for url in data.links]

    elif host == SiteTypes.CUSTOM:
        # ffmpeg is handed the final URL, whose redirects were checked
        stream = track
        # a short link's follow vetted `followed`, so it is skipped only
        # when normalizing changed nothing
        if track != followed:
            with _songinfo_errors():
                stream = _loop.run_until_complete(resolve_redirects(track))
        data = {
            "url": stream,
            "webpage_url": track,
            "title": urlparse(track).path.rpartition("/")[2],
        }

    elif host == SiteTypes.LOCAL_LIBRARY:
        path = (
            library.track_path_from_uri(track)
            if config.MUSIC_LIBRARY_PATH
            else None
        )
        if path is None:
            raise SongError(config.LIBRARY_FILE_MISSING)
        tags = read_tags(path)
        data = {
            "url": str(path),
            "webpage_url": track,
            "title": nice_title(tags, fallback=path.stem),
            "uploader": tags.artist,
            "duration": tags.duration,
        }

    else:  # host is info extractor
        data = extract_info(track, host)
        host = SiteTypes.YT_DLP
        if data and is_message_link(track):
            if data.get("entries") == []:
                # the message was fetched, but has no playable
                # attachment, or not the one the link names
                raise SongError(config.SONGINFO_UNSUPPORTED)
            if "entries" not in data:
                # an attachment link's one track: ffmpeg fetches the
                # signed URL itself, as it does a custom link's
                host = SiteTypes.CUSTOM
                with _songinfo_errors():
                    data["url"] = _loop.run_until_complete(
                        resolve_redirects(data["url"])
                    )

    if not data:
        raise SongError(config.SONGINFO_ERROR)

    if isinstance(data, dict):
        if "entries" in data:
            # assuming a playlist
            data = data["entries"]

    if isinstance(data, list):
        if not data:
            raise SongError(config.SONGINFO_ERROR)
        results = []
        for entry in data:
            entry.pop("webpage_url", None)
            song = Song(
                host,
                webpage_url=entry.pop("url"),
            )
            song.update(entry)
            results.append(song)
        single = truncation is None and len(results) == 1
        return LoadResult(results, single, truncation)

    song = Song(host, webpage_url=track)
    song.update(data)
    if song.piped:
        song.download_info = _download_info(data)

    return LoadResult.of_song(song)


# The hosts Discord serves attachments from: a URL signed there carries
# its expiry as `ex=`, in hexadecimal Unix seconds.
_DISCORD_CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})


def _parse_expire(url: str) -> Optional[int]:
    """When a stream URL expires, in Unix seconds: its `ex=` on Discord's
    CDN hosts, its `expire=` on any other. None when it has no readable
    one."""
    parsed = urlparse(url)
    name, base = "expire", 10
    if parsed.hostname in _DISCORD_CDN_HOSTS:
        name, base = "ex", 16
    query = "&" + parsed.query
    expire = query.partition(f"&{name}=")[2].partition("&")[0]
    try:
        return int(expire, base)
    except ValueError:
        return None


def _expiry_date(expire: int) -> Optional[datetime]:
    """The date of a _parse_expire() number, or None when it is unusable:
    an integer that cannot be represented as a date."""
    try:
        return datetime.fromtimestamp(expire, timezone.utc)
    except (ValueError, OverflowError, OSError):
        # which one is raised depends on the number and the platform
        return None


def _stream_url_is_current(song: Song) -> bool:
    expire = _parse_expire(song.url)
    if (
        expire is not None
        and song.host is not SiteTypes.CUSTOM
        and expire == _parse_expire(song.webpage_url)
    ):
        # the link is its own stream: re-extracting cannot refresh it
        return True
    expires_at = None if expire is None else _expiry_date(expire)
    if expires_at is None:
        return (
            song.extracted_at is not None
            and _now() - song.extracted_at < UNKNOWN_EXPIRY_MAX_AGE
        )
    # the margin goes on the clock: subtracting it from a date near the
    # lowest representable one would overflow
    return _now() + EXPIRY_MARGIN < expires_at


async def preload(song: Song) -> Preload:
    """Makes `song` ready to play, extracting its page URL again when
    its stream url is missing or about to expire - a message link only
    under the checked track that queued the song, so a song with none is
    never fetched."""
    if song.webpage_url is None:
        return Preload.CURRENT

    if song.host is SiteTypes.LOCAL_LIBRARY:
        return Preload.CURRENT

    if (
        song.url is not None
        and (not song.piped or song.download_info is not None)
        and _stream_url_is_current(song)
    ):
        return Preload.CURRENT

    future = _preloading.get(song)
    if future:
        # only the caller that ran the extraction reports EXTRACTED,
        # so one extraction is acted on at most once
        if await asyncio.shield(future):
            return Preload.CURRENT
        return Preload.FAILED
    _preloading[song] = asyncio.Future()

    # any exception here (not just SongError) must still resolve the
    # future below, or a future preload() call on the same song hangs
    # forever awaiting it
    success = False
    page = song.webpage_url
    if song.checked_track is not None:
        page = _QueuedPage(page, song.checked_track)
    try:
        try:
            preloaded = await _load(Lane.PRELOAD, page)
        except SongError:
            pass
        except Exception:
            print_exc(file=sys.stderr)
        else:
            success = preloaded.single

        if success:
            song.update(preloaded.songs[0])
    finally:
        _preloading.pop(song).set_result(success)

    return Preload.EXTRACTED if success else Preload.FAILED


def _new_pool() -> ProcessPoolExecutor:
    return ProcessPoolExecutor(1, _context, initializer=_init_worker)


def _replace_broken(lane: Lane, broken: ProcessPoolExecutor) -> None:
    """Swaps in a fresh pool for `broken` in `lane`, unless another call
    already did (one crash fails every call queued in the lane's
    single-worker pool, and they all share one rebuild) or shutdown()
    ran. Only that lane's pool is touched. Loop-only, which is what
    makes the identity check race-free. The new pool starts lazily:
    warming it up here would block the event loop on a spawn."""
    if _pools.get(lane) is not broken:
        return
    print(
        f"loader: the {lane} lane's extraction worker died,"
        " starting a new one",
        file=sys.stderr,
    )
    _pools[lane] = _new_pool()
    broken.shutdown(wait=False)


def _require_running(lane: Lane) -> ProcessPoolExecutor:
    pool = _pools.get(lane)
    if pool is None:
        raise LoaderNotRunning(
            "the loader is not running: loader.init() has not been called"
            " or loader.shutdown() already ran"
        )
    return pool


async def _run_sync(lane: Lane, f, *args):
    # run_in_executor(None, ...) would pick asyncio's default thread pool
    # and run extraction in this process, with no worker state set up
    loop = asyncio.get_running_loop()
    for _ in (1, 2):
        executor = _require_running(lane)
        try:
            return await loop.run_in_executor(executor, f, *args)
        except BrokenProcessPool:
            _replace_broken(lane, executor)
    # the retry broke too; if shutdown() ran meanwhile, this raises
    # LoaderNotRunning instead
    _require_running(lane)
    raise SongError(config.LOADER_CRASHED) from None
