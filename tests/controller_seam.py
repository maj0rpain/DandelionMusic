"""Builds a real AudioController with no Discord connection.

Importing musicbot.loader is inert, but calling it is not: its
preload and load_* functions run extraction in a spawned worker that
only loader.init() starts, and reach the network from there. The seam
puts a StubLoader in sys.modules first and imports
musicbot.audiocontroller fresh against it, which keeps the tests
offline and records what the controller asks the loader for.

Everything is put back on the way out: every musicbot module imported
under the stub is dropped from sys.modules (each one could have bound
the stub), the ones that existed before are restored, and so are the
package's attributes - otherwise a later test module's
`from musicbot import loader` would get the stub.
"""

import asyncio
import contextlib
import enum
import importlib
import os
import sys
import types
from pathlib import Path
from typing import Iterator, Tuple


class StubLoader(types.ModuleType):
    """Stands in for musicbot.loader and records what it is asked.

    Every call lands in `calls` as (name, args). `preload` reports a
    fresh extraction (`Preload.EXTRACTED`) by default, at once, unless
    hold() holds a song's preload; the load_*
    functions return what `results` holds for their name, an empty
    value otherwise.
    """

    class SongError(Exception):
        pass

    class Preload(enum.Enum):
        FAILED = "failed"
        CURRENT = "current"
        EXTRACTED = "extracted"

    def __init__(self):
        super().__init__("musicbot.loader")
        self.calls = []
        self.results = {"preload": self.Preload.EXTRACTED}
        self._holds = {}
        self._song_results = {}

    def _record(self, name, *args, default=None):
        self.calls.append((name, args))
        return self.results.get(name, default)

    def hold(self, song, result=None):
        """Makes `song`'s preload wait until the returned event is
        set, and report `result` (the default result when None). Only
        that song is held: every other preload returns at once."""
        self._holds[song] = asyncio.Event()
        if result is not None:
            self._song_results[song] = result
        return self._holds[song]

    async def preload(self, song):
        result = self._record("preload", song)
        hold = self._holds.get(song)
        if hold is not None:
            await hold.wait()
        return self._song_results.get(song, result)

    async def load_song(self, track):
        return self._record("load_song", track)

    async def load_local_songs(self, tracks):
        return self._record("load_local_songs", tracks, default=[])


class RecordingPanel:
    """The controller's panel port, recording its calls: `ended` counts
    playback_ended() calls, `announced` and `skipped` list the songs
    passed to announce() and report_skipped(). No `discord.ui` is needed."""

    def __init__(self):
        self.ended = 0
        self.announced = []
        self.skipped = []

    async def announce(self, song):
        self.announced.append(song)

    async def report_skipped(self, song):
        self.skipped.append(song)

    async def playback_ended(self):
        self.ended += 1


class ControllerSettings:
    def __init__(self, default_volume=70):
        self.default_volume = default_volume
        self.announce_songs = False


class FakeSessions:
    """The registry's settings half: what AudioController reads."""

    def __init__(self):
        self._settings = {}

    def settings(self, guild):
        return self._settings.get(guild)

    def add_settings(self, guild, settings):
        self._settings[guild] = settings


class ControllerBot:
    """`sessions.settings(guild)` and `loop`: what AudioController
    reads."""

    def __init__(self, loop=None):
        self.sessions = FakeSessions()
        self.loop = loop


class FakeSource:
    def __init__(self):
        self.volume = 1.0


class ControllerChannel:
    def __init__(self):
        self.members = []


class PlaybackVoiceClient:
    """Behaves like discord.py's VoiceClient where the controller can
    tell: play() refuses while `connected` is off, then while something
    is playing, and stop() ends the track and runs the `after` callback
    play() was given."""

    def __init__(self):
        self.playing = False
        self.paused = False
        self.stopped = 0
        self.source = FakeSource()
        self.played = []
        self.channel = ControllerChannel()
        self.disconnected = False
        self.connected = True
        self._after = None
        # set before play(): the next track produces no audio
        self.produces_nothing = False

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def pause(self):
        if self.playing:
            self.playing = False
            self.paused = True

    def resume(self):
        if self.paused:
            self.paused = False
            self.playing = True

    def play(self, source, *, after=None):
        import discord

        if not self.connected:
            raise discord.ClientException("Not connected to voice.")
        if self.playing:
            raise discord.ClientException("Already playing audio.")
        self.played.append(source)
        self.source = source
        self.playing = True
        self._after = after
        silent, self.produces_nothing = self.produces_nothing, False
        if not silent:
            source.read()

    def detach_after(self):
        """Takes the playing track's `after` callback without running
        it, so a test can fire it late - as discord.py's audio thread
        may, after the next track has already started."""
        after, self._after = self._after, None
        return after

    def stop(self):
        self.stopped += 1
        self.playing = False
        after, self._after = self._after, None
        if after is not None:
            after(None)

    async def disconnect(self, *, force=False):
        self.disconnected = True


class ControllerGuild:
    def __init__(self, guild_id=1234, voice_client=None):
        self.id = guild_id
        self.name = f"guild {guild_id}"
        self.voice_client = voice_client


def _musicbot_modules():
    return {
        name: module
        for name, module in sys.modules.items()
        if name == "musicbot" or name.startswith("musicbot.")
    }


@contextlib.contextmanager
def controller_seam(
    workdir: Path, make_panel=None
) -> Iterator[Tuple[object, StubLoader]]:
    """Yields (controller, stub loader), run from `workdir`, with
    config.ANNOUNCE_DISCONNECT off while the seam is open. The
    controller's panel is a `RecordingPanel`, or, given,
    `make_panel(guild, get_controller)`."""
    stub = StubLoader()
    saved_modules = _musicbot_modules()
    package = saved_modules.get("musicbot")
    saved_attrs = dict(vars(package)) if package is not None else None
    old_cwd = os.getcwd()
    from config import config

    old_announce = config.ANNOUNCE_DISCONNECT

    workdir.mkdir(parents=True, exist_ok=True)
    try:
        sys.modules.pop("musicbot.audiocontroller", None)
        sys.modules["musicbot.loader"] = stub
        if package is not None:
            package.loader = stub
        os.chdir(workdir)
        config.ANNOUNCE_DISCONNECT = False
        audiocontroller = importlib.import_module("musicbot.audiocontroller")

        voice_client = PlaybackVoiceClient()
        guild = ControllerGuild(voice_client=voice_client)
        bot = ControllerBot()
        bot.sessions.add_settings(guild, ControllerSettings())
        holder = []
        panel = (
            RecordingPanel()
            if make_panel is None
            else make_panel(guild, lambda: holder[0])
        )
        built = audiocontroller.AudioController(bot, guild, panel)
        holder.append(built)
        yield built, stub
    finally:
        config.ANNOUNCE_DISCONNECT = old_announce
        os.chdir(old_cwd)
        for name in _musicbot_modules():
            del sys.modules[name]
        sys.modules.update(saved_modules)
        if package is not None:
            for name in set(vars(package)) - set(saved_attrs):
                delattr(package, name)
            for name, value in saved_attrs.items():
                setattr(package, name, value)
