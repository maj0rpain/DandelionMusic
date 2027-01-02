"""on_voice_state_update on a real MusicBot: a move while playing
resumes the voice client it read, and only while it is still the
guild's; after the reconnect wait, only the guild's current controller
is acted on, and nothing is done when there is none."""

import types

import pytest

from musicbot.bot import MusicBot
from discord_fakes import VoiceGuild, real_music_bot
from helpers import run


class ResumingClient:
    def __init__(self, playing=True):
        self.playing = playing
        self.resumed = 0
        self.touched = 0

    def is_playing(self):
        self.touched += 1
        return self.playing

    def resume(self):
        self.touched += 1
        self.resumed += 1


class IdleTimerController:
    def __init__(self, on_timer=None):
        self.timers = []
        self.disconnects = []
        self.on_timer = on_timer

    async def start_idle_timer(self, playing):
        self.timers.append(playing)
        if self.on_timer:
            self.on_timer()

    async def udisconnect(self, reason):
        self.disconnects.append(reason)


def drive(monkeypatch, guild, current_controller):
    """Run the handler on the bot's own voice-state event;
    `current_controller()` answers each session registry lookup."""
    bot = real_music_bot()
    me = types.SimpleNamespace(guild=guild)
    monkeypatch.setattr(MusicBot, "user", property(lambda self: me))
    monkeypatch.setattr(
        bot.sessions, "controller", lambda g: current_controller()
    )
    run(bot.on_voice_state_update(me, None, None))


def move(monkeypatch, no_sleep, client, on_wait=None, on_timer=None):
    """Drive a move of the bot; `on_wait` runs during the one-second
    wait, fired through `no_sleep`'s hook. Asserts the sleep count: one
    when the client plays, zero when it does not (a move waits only
    when playing), so an added sleep fails the test. Returns
    (guild, controller)."""
    guild = VoiceGuild()
    guild.voice_client = client
    controller = IdleTimerController(
        (lambda: on_timer(guild)) if on_timer else None
    )
    if on_wait:
        no_sleep.hook = lambda: on_wait(guild)
    drive(monkeypatch, guild, lambda: controller)
    assert no_sleep.count == (1 if client.playing else 0)
    return guild, controller


def wait_for_reconnect(monkeypatch, no_sleep, before, after, client):
    """Drive the bot's removal from voice, so the handler takes the
    reconnect wait. During the wait the guild's controller changes from
    `before` to `after` and its voice connection becomes `client` (None:
    still out of voice). Asserts that only that wait slept: no case here
    passes a playing client, which would add a move's wait."""
    guild = VoiceGuild()
    guild.voice_client = None
    controller = before

    def end_wait():
        nonlocal controller
        controller = after
        guild.voice_client = client

    no_sleep.hook = end_wait
    drive(monkeypatch, guild, lambda: controller)
    assert no_sleep.count == 1


def clear(guild):
    guild.voice_client = None


def test_move_while_playing_resumes_the_same_client(monkeypatch, no_sleep):
    client = ResumingClient(playing=True)
    guild, controller = move(monkeypatch, no_sleep, client)
    assert controller.timers == [True]
    assert client.resumed == 1
    assert guild.voice_client is client


def test_move_while_not_playing_resumes_nothing(monkeypatch, no_sleep):
    client = ResumingClient(playing=False)
    _, controller = move(monkeypatch, no_sleep, client)
    assert controller.timers == [False]
    assert client.resumed == 0


def test_cleared_during_the_wait_resumes_nothing(monkeypatch, no_sleep):
    client = ResumingClient()
    _, controller = move(monkeypatch, no_sleep, client, on_wait=clear)
    assert client.resumed == 0
    assert controller.disconnects == []


def test_cleared_while_the_idle_timer_runs_resumes_nothing(
    monkeypatch, no_sleep
):
    client = ResumingClient()
    _, controller = move(monkeypatch, no_sleep, client, on_timer=clear)
    assert client.resumed == 0
    assert controller.disconnects == []


def test_replaced_during_the_wait_leaves_both_clients_alone(
    monkeypatch, no_sleep
):
    old, new = ResumingClient(), ResumingClient()

    def replace(guild):
        guild.voice_client = new

    _, controller = move(monkeypatch, no_sleep, old, on_wait=replace)
    assert old.resumed == 0
    assert new.touched == 0
    assert controller.disconnects == []


def test_controller_replaced_before_a_reconnect_starts_only_the_new_timer(
    monkeypatch, no_sleep
):
    old, new = IdleTimerController(), IdleTimerController()
    client = ResumingClient(playing=False)
    wait_for_reconnect(monkeypatch, no_sleep, old, new, client)
    assert new.timers == [False]
    assert new.disconnects == []
    assert old.timers == []
    assert old.disconnects == []
    assert client.resumed == 0


def test_controller_replaced_without_a_reconnect_disconnects_only_the_new(
    monkeypatch, no_sleep
):
    old, new = IdleTimerController(), IdleTimerController()
    wait_for_reconnect(monkeypatch, no_sleep, old, new, None)
    assert new.disconnects == ["removed from voice channel"]
    assert new.timers == []
    assert old.disconnects == []
    assert old.timers == []


@pytest.mark.parametrize(
    "client",
    [ResumingClient(playing=False), None],
    ids=["back in voice", "still out of voice"],
)
def test_no_controller_after_the_reconnect_wait_does_nothing(
    monkeypatch, no_sleep, client
):
    dropped = IdleTimerController()
    wait_for_reconnect(monkeypatch, no_sleep, dropped, None, client)
    assert dropped.timers == []
    assert dropped.disconnects == []


def test_no_reconnect_disconnects_the_unchanged_controller(
    monkeypatch, no_sleep
):
    controller = IdleTimerController()
    wait_for_reconnect(monkeypatch, no_sleep, controller, controller, None)
    assert controller.disconnects == ["removed from voice channel"]
    assert controller.timers == []
