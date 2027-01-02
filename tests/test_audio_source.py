"""How a song becomes an audio source (`musicbot/audio_source.py`):
the forwarding proxy, `open_source` over faked ffmpeg and yt-dlp
processes, and what the module may import."""

import json
import subprocess
import sys

import discord
import pytest

from musicbot import audio_source
from musicbot.audio_source import ForwardingSource, open_source
from musicbot.linkutils import SiteTypes
from musicbot.song import Song

from controller_helpers import _fake_ffmpeg, _recording_downloads
from helpers import imported_names, type_checking_imports

LOG_LABEL = "'a guild' (1234)"


class _PlainSource:
    """A wrapped source that is no `discord.AudioSource`, so nothing but
    the forwarding can answer for it."""

    def __init__(self):
        self.volume = 1.0
        self.cleaned = 0

    def read(self):
        return b"frame"

    def is_opus(self):
        return True

    def cleanup(self):
        self.cleaned += 1


def test_a_forwarding_source_reads_the_wrapped_source():
    assert ForwardingSource(_PlainSource()).read() == b"frame"


def test_a_forwarding_source_is_opus_when_the_wrapped_source_is():
    assert ForwardingSource(_PlainSource()).is_opus() is True


def test_a_forwarding_source_cleans_up_the_wrapped_source():
    wrapped = _PlainSource()

    source = ForwardingSource(wrapped)
    source.cleanup()

    assert wrapped.cleaned == 1


def test_an_attribute_read_reaches_the_wrapped_source():
    wrapped = _PlainSource()
    wrapped.volume = 0.4

    assert ForwardingSource(wrapped).volume == 0.4


def test_an_attribute_write_reaches_the_wrapped_source():
    wrapped = _PlainSource()

    ForwardingSource(wrapped).volume = 0.25

    assert wrapped.volume == 0.25


def test_a_subclass_s_own_attribute_stays_on_the_wrapper():
    class Labelled(ForwardingSource):
        _OWN = ("label",)

    wrapped = _PlainSource()
    source = Labelled(wrapped)

    source.label = "mine"

    assert source.label == "mine"
    assert not hasattr(wrapped, "label")


def _a_song(host, title="a song"):
    song = Song(
        host,
        "https://example.invalid/page",
        url="https://example.invalid/stream",
        title=title,
    )
    if song.piped:
        song.download_info = {"id": "x", "url": song.url}
    return song


def _open(song, volume=100):
    return open_source(song, volume, LOG_LABEL)


def test_a_custom_song_opens_only_the_http_protocol_stack(monkeypatch):
    _fake_ffmpeg(monkeypatch)

    source = _open(_a_song(SiteTypes.CUSTOM))

    assert source.original.url == "https://example.invalid/stream"
    assert source.original.kwargs == {
        "before_options": (
            "-protocol_whitelist http,https,tcp,tls,crypto "
            "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        ),
        "options": "-loglevel error",
        "stderr": sys.stderr,
    }


def test_a_piped_song_reads_ffmpeg_from_a_pipe_with_no_reconnect(monkeypatch):
    _fake_ffmpeg(monkeypatch)

    source = _open(_a_song(SiteTypes.YT_DLP))

    assert source.original.kwargs == {
        "before_options": "-protocol_whitelist pipe,fd",
        "options": "-loglevel error",
        "stderr": sys.stderr,
    }


def test_a_local_library_song_opens_only_file(monkeypatch):
    _fake_ffmpeg(monkeypatch)

    source = _open(_a_song(SiteTypes.LOCAL_LIBRARY))

    assert source.original.url == "https://example.invalid/stream"
    assert source.original.kwargs == {
        "before_options": "-protocol_whitelist file",
        "options": "-loglevel error",
        "stderr": sys.stderr,
    }


@pytest.mark.parametrize(
    "host, piped",
    [
        (SiteTypes.YT_DLP, True),
        (SiteTypes.SPOTIFY, True),
        (SiteTypes.NOT_URL, True),
        (SiteTypes.CUSTOM, False),
        (SiteTypes.LOCAL_LIBRARY, False),
    ],
)
def test_every_host_but_custom_and_local_is_piped(monkeypatch, host, piped):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)

    source = _open(_a_song(host))

    assert isinstance(source, discord.PCMVolumeTransformer)
    assert source.original.url == "https://example.invalid/stream"
    assert len(started) == (1 if piped else 0)


def test_the_volume_in_percent_becomes_the_source_s_gain(monkeypatch):
    _fake_ffmpeg(monkeypatch)

    assert _open(_a_song(SiteTypes.YT_DLP), volume=35).volume == 0.35


class _Stdin:
    def __init__(self, error):
        self.error = error
        self.written = b""
        self.closed = False

    def write(self, data):
        if self.error:
            raise self.error
        self.written += data

    def close(self):
        self.closed = True


def _spy_processes(monkeypatch, stdin_error=None):
    """Fakes `subprocess.Popen` and `discord.FFmpegPCMAudio`, which
    spawns its process as discord.py's does. Returns the downloads
    started; each write to one's stdin raises `stdin_error`, if given."""
    downloads = []

    class Process:
        def __init__(self, args, **kwargs):
            self.args, self.kwargs = args, kwargs
            self.stdin = _Stdin(stdin_error)
            self.stdout = object()
            downloads.append(self)

        def kill(self):
            pass

        def wait(self):
            pass

    class SpawningFFmpeg(discord.AudioSource):
        def __init__(self, source, **kwargs):
            self.source, self.kwargs = source, kwargs
            self._spawn_process(["ffmpeg"], stdin=subprocess.DEVNULL)

        def _spawn_process(self, args, **subprocess_kwargs):
            self.spawned_with = subprocess_kwargs

    monkeypatch.setattr(subprocess, "Popen", Process)
    monkeypatch.setattr(discord, "FFmpegPCMAudio", SpawningFFmpeg)
    return downloads


def test_a_piped_ffmpeg_takes_the_download_as_its_process_stdin(monkeypatch):
    """No pipe=True writer thread: ffmpeg reads `-` straight from the
    stdin it is spawned with."""
    downloads = _spy_processes(monkeypatch)

    ffmpeg = _open(_a_song(SiteTypes.YT_DLP)).original

    assert ffmpeg.source == "-"
    assert "pipe" not in ffmpeg.kwargs
    assert ffmpeg.spawned_with == {"stdin": downloads[0].stdout}


def test_the_download_runs_yt_dlp_with_the_info_json_on_its_stdin(
    monkeypatch,
):
    downloads = _spy_processes(monkeypatch)
    song = _a_song(SiteTypes.YT_DLP)
    song.download_info = {"id": "x", "url": "https://s/x"}

    _open(song)

    (download,) = downloads
    assert download.args == [
        sys.executable,
        "-m",
        "yt_dlp",
        "--quiet",
        "--no-progress",
        "--use-extractors",
        "default,-generic",
        "--load-info-json",
        "-",
        "-o",
        "-",
    ]
    assert download.kwargs == {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
    }
    assert json.loads(download.stdin.written) == {
        "id": "x",
        "url": "https://s/x",
    }
    assert download.stdin.closed


def test_a_stdin_write_to_an_exited_yt_dlp_is_swallowed(monkeypatch):
    downloads = _spy_processes(monkeypatch, stdin_error=BrokenPipeError())

    ffmpeg = _open(_a_song(SiteTypes.YT_DLP)).original

    assert ffmpeg.spawned_with == {"stdin": downloads[0].stdout}


def test_cleaning_up_a_piped_source_kills_and_reaps_yt_dlp(monkeypatch):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)
    source = _open(_a_song(SiteTypes.YT_DLP))

    source.cleanup()

    assert (started[0].killed, started[0].waited) == (True, True)


def test_a_raising_ffmpeg_cleanup_still_kills_and_reaps_yt_dlp(monkeypatch):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)
    # raised once: the garbage collector cleans the source up again
    errors = [RuntimeError("ffmpeg would not die")]

    def cleanup(self):
        if errors:
            raise errors.pop()

    monkeypatch.setattr(discord.FFmpegPCMAudio, "cleanup", cleanup)
    source = _open(_a_song(SiteTypes.YT_DLP))

    with pytest.raises(RuntimeError, match="ffmpeg would not die"):
        source.cleanup()
    assert (started[0].killed, started[0].waited) == (True, True)


def test_a_yt_dlp_that_cannot_be_killed_is_still_waited_for(monkeypatch):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)
    source = _open(_a_song(SiteTypes.YT_DLP))

    def refuse():
        raise OSError("no such process")

    started[0].kill = refuse
    source.cleanup()

    assert started[0].waited


def test_a_failed_ffmpeg_build_kills_and_reaps_yt_dlp(monkeypatch):
    started = _recording_downloads(monkeypatch)

    class MissingFFmpeg(discord.AudioSource):
        def __init__(self, source, **kwargs):
            raise discord.ClientException("ffmpeg was not found.")

    monkeypatch.setattr(discord, "FFmpegPCMAudio", MissingFFmpeg)

    with pytest.raises(discord.ClientException):
        _open(_a_song(SiteTypes.YT_DLP))
    assert (started[0].killed, started[0].waited) == (True, True)


def _song_without_download_info():
    song = _a_song(SiteTypes.YT_DLP, title="bare")
    song.download_info = None
    return song


def test_a_song_without_download_info_starts_no_yt_dlp(monkeypatch, capsys):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)

    source = _open(_song_without_download_info())

    assert started == []
    assert source.original.url is subprocess.DEVNULL
    assert capsys.readouterr().err == (
        "'a guild' (1234): no download info for 'bare';"
        " it will play no audio\n"
    )


def test_cleaning_up_a_song_without_download_info_cleans_up_its_ffmpeg(
    monkeypatch,
):
    _fake_ffmpeg(monkeypatch)
    cleaned = []
    monkeypatch.setattr(
        discord.FFmpegPCMAudio, "cleanup", lambda self: cleaned.append("x")
    )
    source = _open(_song_without_download_info())

    source.cleanup()

    assert cleaned == ["x"]


def test_the_module_imports_no_controller_playback_bot_or_loader():
    forbidden = {
        "musicbot.audiocontroller",
        "musicbot.playback",
        "musicbot.bot",
        "musicbot.loader",
    }
    assert not forbidden & imported_names(audio_source)


def test_the_module_imports_song_for_type_checking_only():
    assert "musicbot.song" not in imported_names(
        audio_source, skip_type_checking=True
    )
    assert type_checking_imports(audio_source) == [
        "from musicbot.song import Song"
    ]


def test_the_piped_wrapper_leaves_the_forwarding_to_its_base():
    wrapper = audio_source._PipedSource

    assert issubclass(wrapper, ForwardingSource)
    assert not {"__getattr__", "__setattr__"} & vars(wrapper).keys()
