"""How a song becomes an audio source: the yt-dlp download of a piped
song, ffmpeg's options and protocol whitelist for each kind of song,
and the attribute-forwarding proxy audio sources are wrapped in.

`open_source` and `ForwardingSource` are the whole interface.
"""

import json
import subprocess
import sys
from typing import TYPE_CHECKING

import discord

from musicbot.linkutils import ALLOWED_EXTRACTORS
from musicbot.urltext import ALLOWED_REMOTE_SCHEMES, SiteTypes

if TYPE_CHECKING:
    from musicbot.song import Song


class ForwardingSource(discord.AudioSource):
    """An audio source that forwards everything to the source it wraps:
    `read()`, `is_opus()` and `cleanup()` explicitly, as
    `discord.AudioSource` defines them and `__getattr__` never fires for
    them, and every other attribute read and write (`volume`,
    `original`). A subclass names the attributes it keeps for itself in
    `_OWN` and overrides only the methods it changes."""

    _OWN = ()

    def __init__(self, wrapped):
        self._wrapped = wrapped

    def read(self):
        return self._wrapped.read()

    def is_opus(self):
        return self._wrapped.is_opus()

    def cleanup(self):
        self._wrapped.cleanup()

    def __getattr__(self, name):
        return getattr(self._wrapped, name)

    def __setattr__(self, name, value):
        if name == "_wrapped" or name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._wrapped, name, value)


def _start_download(download_info: dict):
    """Starts the yt-dlp process that downloads a song's chosen format
    to its stdout, given `download_info` as JSON on its stdin. There is
    no second extraction unless that download fails: yt-dlp then retries
    from the song's page URL, and `--use-extractors` restricts that
    fallback to `ALLOWED_EXTRACTORS`. Its stderr is the bot's, quiet but
    for warnings and errors. A write that fails because yt-dlp already
    exited is swallowed: its stdout then ends empty and the track
    produces no audio."""
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "yt_dlp",
            "--quiet",
            "--no-progress",
            "--use-extractors",
            ",".join(ALLOWED_EXTRACTORS),
            "--load-info-json",
            "-",
            "-o",
            "-",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        process.stdin.write(json.dumps(download_info).encode())
        process.stdin.close()
    except OSError:
        pass
    return process


def _piped_ffmpeg(stdin, **kwargs):
    """A `discord.FFmpegPCMAudio` (looked up now, so a test's fake is
    used) reading `-` from `stdin` - the download's stdout - as its
    process's own stdin. discord.py's pipe=True would copy it through a
    writer thread instead, which races the source's cleanup on a skip
    or stop (it writes to, then terminates, a process cleanup has
    already cleared) - so this overrides discord.py's private
    `_spawn_process` hook to hand ffmpeg the stdin directly."""

    class _ReadingStdin(discord.FFmpegPCMAudio):
        def _spawn_process(self, args, **subprocess_kwargs):
            subprocess_kwargs["stdin"] = stdin
            return super()._spawn_process(args, **subprocess_kwargs)

    return _ReadingStdin("-", **kwargs)


def _kill_download(process) -> None:
    try:
        process.kill()
    except OSError:
        pass
    process.wait()


class _PipedSource(ForwardingSource):
    """The audio source of a piped song: forwards to the ffmpeg source
    it wraps, and on `cleanup()` also kills and reaps the yt-dlp process
    feeding it (None for a song with no download info), so none outlives
    its track."""

    _OWN = ("_process",)

    def __init__(self, wrapped, process):
        super().__init__(wrapped)
        self._process = process

    def cleanup(self):
        try:
            super().cleanup()
        finally:
            if self._process is not None:
                _kill_download(self._process)


def _open_direct(song: "Song"):
    """A custom link or a local library song: ffmpeg opens the song's
    URL itself."""
    if song.host == SiteTypes.LOCAL_LIBRARY:
        before_options = "-protocol_whitelist file"
    else:
        # No ffmpeg http option caps or forbids redirects (ffmpeg 8.0),
        # so the loader resolves a custom link's redirects, checking
        # each hop, and hands ffmpeg the final URL. Accepted residual:
        # a server may still redirect ffmpeg's own later request
        # differently from the check (time-of-check/time-of-use), and
        # the host rule is text-only (no DNS lookup). Transitional
        # residual (#1406): a custom song restored from a playlist
        # backup written before this change keeps the typed URL as its
        # stream URL, and plays it unchecked only while loader.preload
        # still counts it current: its expire= is beyond
        # EXPIRY_MARGIN or, with no usable expire=, its extraction
        # stamp is younger than UNKNOWN_EXPIRY_MAX_AGE. After that,
        # preload re-loads it through the checked redirect follower.
        protocols = ",".join((*ALLOWED_REMOTE_SCHEMES, "tcp", "tls", "crypto"))
        before_options = (
            f"-protocol_whitelist {protocols} "
            "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        )
    return discord.FFmpegPCMAudio(
        song.url,
        before_options=before_options,
        options="-loglevel error",
        stderr=sys.stderr,
    )


def _open_piped(song: "Song", log_label: str):
    """A piped song: a yt-dlp process downloads the stream and
    ffmpeg reads it on stdin, as YouTube refuses ffmpeg's own
    request. yt-dlp retries itself, so no -reconnect options."""
    process = None
    if song.download_info is None:
        print(
            f"{log_label}: no download info for"
            f" {song.display_name!r}; it will play no audio",
            file=sys.stderr,
        )
        stdin = subprocess.DEVNULL
    else:
        process = _start_download(song.download_info)
        stdin = process.stdout
    try:
        ffmpeg = _piped_ffmpeg(
            stdin,
            # ffmpeg reads `-` through its fd protocol (pipe before
            # ffmpeg 8), so both are whitelisted and nothing else
            before_options="-protocol_whitelist pipe,fd",
            options="-loglevel error",
            stderr=sys.stderr,
        )
    except BaseException:
        if process is not None:
            _kill_download(process)
        raise
    return _PipedSource(ffmpeg, process)


def open_source(
    song: "Song", volume: int, log_label: str
) -> discord.AudioSource:
    """Builds the audio source that plays `song`, starting at `volume`
    (in percent). `log_label` names the guild in the log."""
    if song.piped:
        source = _open_piped(song, log_label)
    else:
        source = _open_direct(song)
    return discord.PCMVolumeTransformer(source, float(volume) / 100.0)
