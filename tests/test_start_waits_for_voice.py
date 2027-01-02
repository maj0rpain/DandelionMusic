"""A start that lands while the voice client is registered but not
connected (a reconnect, a move, a join still in flight) waits for the
connection, for at most the voice connect timeout, and then plays."""

import asyncio
import sys
import types

import pytest

from musicbot.admission import VC_CONNECT_TIMEOUT
from musicbot.outcome import OutcomeKind
from controller_helpers import (
    _backup,
    _fake_ffmpeg,
    _played,
    _queue,
    _recording_downloads,
    _run,
    _save_backup,
    _settle,
    _song,
    _songs,
    _start_playing,
    _titles,
)


@pytest.fixture(autouse=True)
def _no_ffmpeg_and_no_idle_timer(controller, monkeypatch):
    """The timer object itself is stubbed: Playback starts it directly,
    and under `instant_sleep` it would fire at once."""

    async def start(restart=False):
        pass

    _fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(controller.timer, "start", start)


def _reconnecting(controller):
    controller.guild.voice_client.connected = False


def _reconnected(controller):
    controller.guild.voice_client.connected = True


def _human_in_the_channel(controller):
    controller.guild.voice_client.channel.members = [
        types.SimpleNamespace(bot=False)
    ]


def _assert_session_kept(controller):
    assert controller.guild.voice_client.disconnected is False
    assert controller.panel.ended == 0


def test_a_start_while_not_connected_plays_once_the_client_connects(
    controller, instant_sleep
):
    _reconnecting(controller)

    async def scenario():
        request = asyncio.ensure_future(
            controller.enqueue(_songs(controller, "a"))
        )
        await _settle()
        assert _played(controller) == []
        _reconnected(controller)
        return await request

    outcome = _run(controller, scenario)

    assert outcome.kind is OutcomeKind.STARTED
    assert _played(controller) == ["a"]
    assert _titles(controller) == ["a"]
    _assert_session_kept(controller)


def test_a_wait_that_runs_out_ends_the_session_and_keeps_the_backup(
    controller, instant_sleep, tmp_path, capsys
):
    _reconnecting(controller)
    head, _ = _queue(controller, "a", "b")

    handed_over = _run(controller, lambda: controller.play_song(head))

    assert handed_over is False
    assert _played(controller) == []
    assert controller.panel.ended == 1
    assert controller.guild.voice_client.disconnected is True
    assert _titles(controller) == []
    assert _backup(controller, tmp_path) == ["a", "b"]
    assert set(instant_sleep) == {0.1}
    assert sum(instant_sleep) == pytest.approx(VC_CONNECT_TIMEOUT)
    out, err = capsys.readouterr()
    assert "(playback error)" in out
    (line,) = err.splitlines()
    assert "'guild 1234' (1234)" in line
    assert f"{VC_CONNECT_TIMEOUT} seconds" in line


def test_a_request_whose_wait_runs_out_failed_to_start(
    controller, instant_sleep
):
    _reconnecting(controller)

    outcome = _run(
        controller, lambda: controller.enqueue(_songs(controller, "a"))
    )

    assert outcome.kind is OutcomeKind.START_FAILED


def _during_the_wait(controller, *titles, act):
    """Queues `titles`, starts the head while the client is not
    connected, runs `act` inside the wait, then lets the client
    connect. Returns (the start's result, what `act` returned)."""
    _reconnecting(controller)
    _queue(controller, *titles)

    async def scenario():
        start = asyncio.ensure_future(controller.ensure_playing())
        await _settle()
        acted = await act()
        _reconnected(controller)
        return await start, acted

    return _run(controller, scenario)


def test_a_stop_during_the_wait_drops_the_start(controller, instant_sleep):
    async def act():
        controller.stop()

    handed_over, _ = _during_the_wait(controller, "a", "b", act=act)

    assert handed_over is False
    assert _played(controller) == []
    _assert_session_kept(controller)


def test_a_skip_during_the_wait_plays_the_next_track_instead(
    controller, instant_sleep
):
    async def act():
        controller.skip()

    handed_over, _ = _during_the_wait(controller, "a", "b", act=act)

    assert handed_over is False
    assert _played(controller) == ["b"]
    assert _titles(controller) == ["b"]
    _assert_session_kept(controller)


def test_the_voice_client_going_away_during_the_wait_drops_the_start(
    controller, instant_sleep, capsys
):
    voice_client = controller.guild.voice_client

    async def act():
        controller.guild.voice_client = None
        await _settle()
        idle = controller.is_idle()
        controller.guild.voice_client = voice_client
        return idle and controller.is_idle()

    handed_over, idle = _during_the_wait(controller, "a", "b", act=act)

    assert handed_over is False
    assert idle
    assert _played(controller) == []
    assert _titles(controller) == ["a", "b"]
    assert capsys.readouterr().err == ""
    _assert_session_kept(controller)


def test_a_disconnect_during_the_wait_goes_through_at_once(
    controller, instant_sleep
):
    async def act():
        await controller.udisconnect("test")
        return sum(instant_sleep)

    handed_over, waited = _during_the_wait(controller, "a", "b", act=act)

    assert handed_over is False
    assert waited < VC_CONNECT_TIMEOUT / 2
    assert controller.guild.voice_client.disconnected is True
    assert controller.panel.ended == 1
    assert _played(controller) == []


def test_an_enqueue_during_the_wait_only_queues(controller, instant_sleep):
    async def act():
        return await controller.enqueue(_songs(controller, "added"))

    handed_over, outcome = _during_the_wait(controller, "a", act=act)

    assert outcome.kind is OutcomeKind.QUEUED
    assert outcome.position == 2
    assert handed_over is True
    assert _played(controller) == ["a"]
    assert _titles(controller) == ["a", "added"]


def test_a_restore_during_the_wait_is_refused(controller, instant_sleep):
    ac = sys.modules[type(controller).__module__]

    async def act():
        return controller.load_backup()

    _, result = _during_the_wait(controller, "a", act=act)

    assert result is ac.RestoreResult.REFUSED_WHILE_ACTIVE
    assert _played(controller) == ["a"]


def test_the_inactivity_timeout_during_the_wait_spares_a_listener(
    controller, instant_sleep
):
    controller.bot.sessions.settings(controller.guild).vc_timeout = True
    _human_in_the_channel(controller)

    _during_the_wait(controller, "a", act=controller.timeout_handler)

    assert _played(controller) == ["a"]
    _assert_session_kept(controller)


def test_the_inactivity_timeout_during_the_wait_leaves_an_empty_channel(
    controller, instant_sleep
):
    controller.bot.sessions.settings(controller.guild).vc_timeout = True

    _during_the_wait(controller, "a", act=controller.timeout_handler)

    assert _played(controller) == []
    assert controller.guild.voice_client.disconnected is True


def test_a_second_skip_during_a_reconnect_plays_the_track_after(
    controller, instant_sleep
):
    _queue(controller, "a", "b", "c")

    async def scenario():
        await _start_playing(controller)
        _reconnecting(controller)
        controller.skip()
        await _settle()
        controller.skip()
        await _settle()
        assert _played(controller) == ["a"]
        _reconnected(controller)

    _run(controller, scenario)

    assert _played(controller) == ["a", "c"]
    assert _titles(controller) == ["c"]
    _assert_session_kept(controller)


def test_a_restore_while_not_connected_plays_once_the_client_connects(
    controller, instant_sleep
):
    ac = sys.modules[type(controller).__module__]
    _queue(controller, "a", "b")
    _save_backup(controller)
    controller.playlist.playque.clear()
    _reconnecting(controller)

    async def scenario():
        controller.load_backup()
        restore = asyncio.ensure_future(controller.start_restored())
        await _settle()
        assert _played(controller) == []
        _reconnected(controller)
        return await restore

    assert _run(controller, scenario) is ac.RestoreResult.RESTORED
    assert _played(controller) == ["a"]
    assert _titles(controller) == ["a", "b"]
    _assert_session_kept(controller)


def test_a_step_back_while_not_connected_plays_once_the_client_connects(
    controller, instant_sleep
):
    controller.playlist.playhistory.append(_song(controller, "old"))
    _reconnecting(controller)

    async def scenario():
        assert controller.prev_song()
        await _settle()
        assert _played(controller) == []
        _reconnected(controller)

    _run(controller, scenario)

    assert _played(controller) == ["old"]
    _assert_session_kept(controller)


def test_the_track_after_a_failed_one_plays_once_the_client_connects(
    controller, instant_sleep
):
    broken, _ = _queue(controller, "broken", "next")
    broken.url = None
    _reconnecting(controller)

    async def scenario():
        await controller.ensure_playing()
        await _settle()
        assert controller.panel.skipped == [broken]
        assert _played(controller) == []
        _reconnected(controller)

    _run(controller, scenario)

    assert _played(controller) == ["next"]
    assert _titles(controller) == ["next"]
    _assert_session_kept(controller)


def test_no_audio_source_is_built_while_the_start_waits(
    controller, instant_sleep, monkeypatch
):
    downloads = _recording_downloads(monkeypatch)

    async def act():
        return len(downloads)

    _, built_while_waiting = _during_the_wait(controller, "a", act=act)

    assert built_while_waiting == 0
    assert len(downloads) == 1


def test_a_start_with_a_connected_client_sleeps_not_at_all(
    controller, instant_sleep
):
    _queue(controller, "a")

    _run(controller, controller.ensure_playing)

    assert _played(controller) == ["a"]
    assert instant_sleep == []
