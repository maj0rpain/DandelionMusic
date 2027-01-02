"""AudioController, built with no Discord connection.

Every test here goes through the `controller` fixture (tests/conftest.py,
built on tests/controller_seam.py): a real AudioController over a stub
musicbot.loader, a fake bot, guild and voice client, with the working
directory set to tmp_path so the controller's backup/ lands there.
"""

import asyncio
import inspect
import os
import subprocess
import sys
import threading
import types

import pytest

from musicbot import playlists
from musicbot.library import LocalTrack
from musicbot.outcome import OutcomeKind
from musicbot.panel_snapshot import PanelSnapshot
from musicbot.playlist import LoopMode, PauseState, Playlist
from musicbot.commands.music import Music
from controller_helpers import (
    _recording_downloads,
    _backup,
    _backup_path,
    _fake_ffmpeg,
    _local_batch,
    _played,
    _preloaded,
    command_ctx,
    _queue,
    _run,
    _run_while_playing,
    _settle,
    _song,
    _songs,
    _save_backup,
    _start_playing,
    _titles,
    sleep_forever,
)
from controller_seam import (
    PlaybackVoiceClient,
    RecordingPanel,
    StubLoader,
    controller_seam,
)
from db_seam import in_memory_db
from discord_fakes import shared_cog
from helpers import (
    attribute_names,
    fail_backup_writes,
    imported_names,
    run,
)

MIX = playlists.PlaylistRef("1234", "mix")


def _run_playing(controller, scenario):
    """Runs `scenario(controller)` through `_run`, with the queue head
    started first and the loop given time to settle afterwards."""

    async def main():
        await _start_playing(controller)
        await scenario(controller)

    _run(controller, main)


def test_controller_saves_its_queue_into_the_temp_backup_dir(
    controller, tmp_path
):
    _queue(controller, "first track", "second track")

    _save_backup(controller)

    assert _backup_path(controller, tmp_path) == (
        tmp_path / "backup" / f"playlist_{controller.guild.id}.json"
    )
    assert _backup(controller, tmp_path) == ["first track", "second track"]


def test_controller_starts_at_the_guild_default_volume(controller):
    assert controller.volume == 70


def test_stub_loader_records_preload_calls(controller, stub_loader):
    song = object()
    assert run(stub_loader.preload(song)) is stub_loader.Preload.EXTRACTED
    assert stub_loader.calls == [("preload", (song,))]


def test_seam_leaves_no_stub_and_no_backup_behind(tmp_path, monkeypatch):
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    work = tmp_path / "work"
    before = sys.modules.get("musicbot.loader")
    from config import config

    announce_before = config.ANNOUNCE_DISCONNECT

    with controller_seam(work) as (built, _):
        assert isinstance(sys.modules["musicbot.loader"], StubLoader)
        _queue(built, "probe")
        _save_backup(built)

    after = sys.modules.get("musicbot.loader")
    assert after is before
    assert config.ANNOUNCE_DISCONNECT == announce_before
    assert not isinstance(
        getattr(sys.modules.get("musicbot"), "loader", None), StubLoader
    )
    controller_module = sys.modules.get("musicbot.audiocontroller")
    assert not isinstance(
        getattr(controller_module, "loader", None), StubLoader
    )
    assert not (caller / "backup").exists()
    assert _backup_path(built, work).exists()


def test_ensure_playing_starts_the_head_of_the_queue_when_idle(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first track", "second track")

    async def scenario():
        await _start_playing(controller)

    _run(controller, scenario)

    played = controller.guild.voice_client.played
    assert [source.original.url for source in played] == [
        "https://stream.invalid/first track"
    ]
    assert _titles(controller) == ["first track", "second track"]
    # ensure_playing() writes no backup: that is enqueue()'s job
    assert not _backup_path(controller, tmp_path).exists()
    # play_song preloads the track it starts, then the queue behind it
    assert _preloaded(stub_loader) == ["first track", "second track"]


def test_ensure_playing_only_preloads_while_something_is_playing(
    controller, stub_loader, tmp_path
):
    controller.guild.voice_client.playing = True
    _queue(controller, "current track", "next track")

    async def scenario():
        await _start_playing(controller)

    _run(controller, scenario)

    assert controller.guild.voice_client.played == []
    assert _titles(controller) == ["current track", "next track"]
    assert not _backup_path(controller, tmp_path).exists()
    assert _preloaded(stub_loader) == ["next track"]


def test_skip_moves_on_to_the_next_track(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario():
        await controller.ensure_playing()
        controller.skip()

    _run(controller, scenario)

    assert _played(controller) == ["first", "second"]
    assert _titles(controller) == ["second", "third"]
    assert _backup(controller, tmp_path) == ["second", "third"]
    # play_song preloads the track it starts, then the queue behind
    # it: "third" once behind "first" (after skip moved past it) and
    # once behind "second"
    assert _preloaded(stub_loader) == ["first", "third", "second", "third"]


def test_stop_ends_playback_and_empties_the_queue_but_keeps_the_backup(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()

    _run(controller, scenario)

    assert controller.guild.voice_client.stopped == 1
    assert _played(controller) == ["first"]
    assert _titles(controller) == []
    # the snapshot is taken before the queue is cleared: d!restore
    # brings back what was queued at the time of d!stop
    assert _backup(controller, tmp_path) == ["first", "second", "third"]
    # only the track that started; the queue behind it was gone
    # before its preload ran
    assert _preloaded(stub_loader) == ["first"]


def test_after_a_stop_track_changes_refresh_the_backup_again(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()
        _queue(controller, "second", "third")
        await controller.ensure_playing()
        controller.skip()

    _run(controller, scenario)

    assert _played(controller) == ["first", "second", "third"]
    assert _backup(controller, tmp_path) == ["third"]


def test_a_stop_while_idle_does_not_hold_back_the_next_backup(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)

    async def scenario():
        controller.stop()
        _queue(controller, "first", "second")
        await controller.ensure_playing()
        controller.skip()

    _run(controller, scenario)

    assert _played(controller) == ["first", "second"]
    assert _backup(controller, tmp_path) == ["second"]


def test_a_late_teardown_callback_does_not_overwrite_the_stop_backup(
    controller, monkeypatch, tmp_path
):
    # discord.py runs the `after` callback later, on its audio thread:
    # here it fires only once a new track has already started
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    voice_client = controller.guild.voice_client

    async def scenario():
        await controller.ensure_playing()
        stale_after = voice_client.detach_after()
        controller.stop()
        _queue(controller, "third", "fourth", "fifth")
        await controller.ensure_playing()
        stale_after(None)
        await _settle()
        await controller.backup.flush()
        frozen = _backup(controller, tmp_path)
        controller.skip()
        await _settle()
        return frozen

    assert _run(controller, scenario) == ["first", "second"]
    # the stale callback neither ended "third" nor used up the latch,
    # so the skip after it - a genuine advance - snapshots
    assert _played(controller) == ["first", "third", "fourth"]
    assert _backup(controller, tmp_path) == ["fourth", "fifth"]


def test_restore_brings_back_the_queue_a_stop_cleared(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()
        loaded = controller.load_backup()
        restored = await controller.start_restored()
        await _settle()
        return loaded, restored

    ac = sys.modules[type(controller).__module__]
    assert _run(controller, scenario) == (
        ac.RestoreResult.READY,
        ac.RestoreResult.RESTORED,
    )
    assert _played(controller) == ["first", "first"]
    assert _titles(controller) == ["first", "second"]
    assert _backup(controller, tmp_path) == ["first", "second"]
    # "first" each time it starts; "second" by the one sweep that
    # survives: stop() ended the first, and start_restored() started the next
    assert _preloaded(stub_loader) == ["first", "first", "second"]


def test_restore_with_no_backup_and_an_empty_queue_plays_nothing(
    controller,
):
    async def scenario():
        return (
            controller.load_backup(),
            await controller.start_restored(),
        )

    ac = sys.modules[type(controller).__module__]
    nothing = ac.RestoreResult.NOTHING_TO_RESTORE
    assert _run(controller, scenario) == (nothing, nothing)
    assert controller.guild.voice_client.played == []


def test_load_backup_reports_ready_for_a_backup_with_tracks(
    controller, tmp_path
):
    _queue(controller, "first", "second")
    _save_backup(controller)
    controller.playlist.clear()

    ac = sys.modules[type(controller).__module__]
    assert controller.load_backup() is ac.RestoreResult.READY
    assert _titles(controller) == ["first", "second"]
    assert controller.guild.voice_client.played == []


def test_load_backup_of_an_empty_backup_has_nothing_to_restore(
    controller, tmp_path
):
    _save_backup(controller)

    ac = sys.modules[type(controller).__module__]
    assert controller.load_backup() is ac.RestoreResult.NOTHING_TO_RESTORE


def test_a_restore_fills_the_playlist_playback_drives(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")
    playlist = controller.playlist

    async def scenario():
        await controller.ensure_playing()
        controller.stop()
        controller.load_backup()
        await controller.start_restored()
        controller.skip()

    _run(controller, scenario)

    assert controller.playlist is playlist
    assert _played(controller) == ["first", "first", "second"]
    assert _titles(controller) == ["second", "third"]


def test_load_backup_leaves_nothing_of_the_old_playlist(controller):
    playlist = controller.playlist
    playlist.playhistory.extend(_songs(controller, "saved played"))
    playlist.add_name("saved played")
    playlist.loop = LoopMode.ALL
    _queue(controller, "saved")
    _save_backup(controller)

    playlist.playque.clear()
    _queue(controller, "old")
    playlist.playhistory.extend(_songs(controller, "old played"))
    playlist.add_name("old played")
    playlist.loop = LoopMode.SINGLE
    controller.load_backup()

    assert controller.playlist is playlist
    assert _titles(controller) == ["saved"]
    assert [song.title for song in playlist.playhistory] == ["saved played"]
    assert list(playlist.trackname_history) == ["saved played"]
    assert playlist.loop == LoopMode.ALL


def _leave_playing(voice_client):
    """The restore tests' plain case: the track just keeps playing."""


def _pause(voice_client):
    voice_client.pause()


def _end_track(voice_client):
    """Ends the playing track as the audio itself running out does:
    the player goes idle, and the track's `after` callback is handed
    back for the test to fire from whichever thread it likes."""
    voice_client.playing = False
    return voice_client.detach_after()


def _restore_after(controller, monkeypatch, tmp_path, change_player):
    """Starts the queue head, saves the backup, puts the voice client
    in the condition `change_player` makes, then loads the backup.
    Returns the playlist and backup bytes from before, and the result."""
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    backup = _backup_path(controller, tmp_path)

    async def scenario():
        await controller.ensure_playing()
        _save_backup(controller)
        change_player(controller.guild.voice_client)
        await controller.backup.flush()
        before = (controller.playlist, backup.read_bytes())
        result = controller.load_backup()
        await _settle()
        return before, result

    return _run(controller, scenario)


# _end_track holds the after= hop back: the gap between a track's own end
# and its track-end hop
@pytest.mark.parametrize("change_player", [_leave_playing, _pause, _end_track])
def test_restore_unless_idle_is_refused_and_changes_nothing(
    controller, monkeypatch, tmp_path, change_player
):
    ac = sys.modules[type(controller).__module__]
    (playlist, backup_bytes), result = _restore_after(
        controller, monkeypatch, tmp_path, change_player
    )

    assert result is ac.RestoreResult.REFUSED_WHILE_ACTIVE
    assert controller.guild.voice_client.disconnected is False
    assert _played(controller) == ["first"]
    assert _titles(controller) == ["first", "second"]
    assert controller.playlist is playlist
    backup = _backup_path(controller, tmp_path)
    assert backup.read_bytes() == backup_bytes


def test_set_volume_sets_the_playing_source_volume(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "next")

    controller.set_volume(30)

    assert controller.volume == 30
    assert controller.guild.voice_client.source.volume == 0.3
    # the queue, its backup and its preloads are left alone
    assert _titles(controller) == ["current", "next"]
    assert not _backup_path(controller, tmp_path).exists()
    assert stub_loader.calls == []


def test_shuffle_refreshes_backup_and_preload(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "a", "b", "c", "d", "e")

    _run_while_playing(controller, controller.shuffle)

    titles = _titles(controller)
    assert sorted(titles) == ["a", "b", "c", "current", "d", "e"]
    assert _backup(controller, tmp_path) == titles
    assert _preloaded(stub_loader) == titles[1:]


def test_move_reorders_the_queue_and_refreshes_backup_and_preload(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "a", "b", "c")

    _run_while_playing(controller, lambda: controller.move(3, 1))

    assert _titles(controller) == ["current", "c", "a", "b"]
    assert _backup(controller, tmp_path) == ["current", "c", "a", "b"]
    assert _preloaded(stub_loader) == ["c", "a", "b"]


def test_remove_drops_a_track_and_refreshes_backup_and_preload(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "a", "b", "c")

    removed = _run_while_playing(controller, lambda: controller.remove(2))

    assert removed.title == "b"
    assert _titles(controller) == ["current", "a", "c"]
    assert _backup(controller, tmp_path) == ["current", "a", "c"]
    assert _preloaded(stub_loader) == ["a", "c"]


def test_clear_keeps_the_current_track_refreshes_backup_and_preloads_nothing(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "a", "b")

    _run_while_playing(controller, controller.clear)

    assert _titles(controller) == ["current"]
    assert _backup(controller, tmp_path) == ["current"]
    assert stub_loader.calls == []


def test_enqueue_appends_while_playing_and_refreshes_backup_and_preload(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current")
    songs = _songs(controller, "a", "b")

    async def scenario():
        controller.guild.voice_client.playing = True
        await controller.enqueue(songs)

    _run(controller, scenario)

    assert controller.guild.voice_client.played == []
    assert _titles(controller) == ["current", "a", "b"]
    assert _backup(controller, tmp_path) == ["current", "a", "b"]
    assert _preloaded(stub_loader) == ["a", "b"]


def test_enqueue_starts_the_first_track_when_idle(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    songs = _songs(controller, "a", "b")

    async def scenario():
        await controller.enqueue(songs)

    _run(controller, scenario)

    assert _played(controller) == ["a"]
    assert _titles(controller) == ["a", "b"]
    assert _backup(controller, tmp_path) == ["a", "b"]
    # play_song preloads the track it starts, then the queue behind it
    assert _preloaded(stub_loader) == ["a", "b"]


class _RecordingLoop:
    """Stands in for bot.loop: records call_soon_threadsafe and runs
    nothing."""

    def __init__(self):
        self.calls = []

    def call_soon_threadsafe(self, callback, *args):
        self.calls.append((callback, args))


def _in_thread(fn, *args):
    """Runs fn(*args) on a fresh plain thread, as discord.py's audio
    thread would; returns (thread id, exception or None)."""
    outcome = {}

    def body():
        outcome["thread"] = threading.get_ident()
        try:
            fn(*args)
        except BaseException as e:
            outcome["error"] = e

    thread = threading.Thread(target=body)
    thread.start()
    thread.join()
    return outcome["thread"], outcome.get("error")


async def _start_and_end_first_track(controller):
    """Starts the queue head on the running loop, then ends it as in
    _end_track(), returning its `after` callback."""
    await _start_playing(controller)
    return _end_track(controller.guild.voice_client)


async def _end_first_track_on_audio_thread(controller, error=None):
    """Starts the queue head on the running loop, fires its `after`
    callback with `error` from a plain thread, as discord.py's audio
    thread would, and lets the loop run the hop."""
    after = await _start_and_end_first_track(controller)
    await _fire_without_raising(after, error)


@pytest.fixture
def threads_seen(monkeypatch):
    """The (name, thread) of each queue write and backup file write so
    far. Name it before `controller` in a test's arguments: Playback
    holds the playlist's bound methods, so they are wrapped before the
    controller is built."""
    seen = []

    def record(owner, name):
        original = getattr(owner, name)

        def wrapper(*args, **kwargs):
            seen.append((name, threading.get_ident()))
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    record(os, "replace")
    record(Playlist, "next")
    record(Playlist, "add_name")
    return seen


def test_the_after_callback_only_hands_the_track_end_to_the_loop(
    threads_seen, controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        threads_seen.clear()
        fake_loop = controller.bot.loop = _RecordingLoop()

        _, error = _in_thread(after, None)

        assert error is None
        assert threads_seen == []
        assert _titles(controller) == ["first", "second"]
        await controller.backup.flush()
        assert not _backup_path(controller, tmp_path).exists()
        ((_, _),) = fake_loop.calls

    _run(controller, scenario)


def test_a_track_end_changes_the_queue_on_the_loop_and_writes_off_it(
    threads_seen, controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await _end_first_track_on_audio_thread(controller)
        return threading.get_ident()

    loop_thread = _run(controller, scenario)

    assert _played(controller) == ["first", "second"]
    on_the_loop = {
        name for name, thread in threads_seen if thread == loop_thread
    }
    off_the_loop = {
        name for name, thread in threads_seen if thread != loop_thread
    }
    assert on_the_loop == {"next", "add_name"}
    assert off_the_loop == {"replace"}


def _track_end_stderr(controller, capsys, monkeypatch, error):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    _run(
        controller,
        lambda: _end_first_track_on_audio_thread(controller, error),
    )
    return capsys.readouterr().err


def test_a_track_ended_by_an_error_logs_the_error_and_advances_once(
    controller, capsys, monkeypatch
):
    err = _track_end_stderr(
        controller, capsys, monkeypatch, RuntimeError("boom")
    )

    expected = (
        f"Playback error in guild 'guild {controller.guild.id}' "
        f"({controller.guild.id}): RuntimeError('boom')"
    )
    assert expected in err
    assert _played(controller) == ["first", "second"]
    assert _titles(controller) == ["second", "third"]


def test_a_track_started_from_idle_logs_it_with_the_guild_label(
    controller, capsys, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")

    _run(controller, lambda: _start_playing(controller))

    guild = controller.guild
    assert (
        "Started playing 'first'" f" in guild 'guild {guild.id}' ({guild.id})"
    ) in capsys.readouterr().out


def test_a_pending_start_is_not_active_until_the_track_plays(
    controller, stub_loader, monkeypatch
):
    seen = []

    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow"
        )
        await _settle()
        seen.append(controller.is_active())
        release.set()
        await _finish(task)
        seen.append(controller.is_active())

    _run(controller, scenario)

    assert seen == [False, True]


def test_a_track_ended_without_an_error_logs_no_playback_error(
    controller, capsys, monkeypatch
):
    err = _track_end_stderr(controller, capsys, monkeypatch, None)

    assert "Playback error" not in err
    assert _played(controller) == ["first", "second"]


def test_skip_off_the_loop_raises(controller):
    _queue(controller, "first", "second")

    _, error = _in_thread(controller.skip)

    assert isinstance(error, RuntimeError)
    assert _titles(controller) == ["first", "second"]


def test_a_track_end_from_a_replaced_track_changes_nothing(
    threads_seen, controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    voice_client = controller.guild.voice_client
    backup = _backup_path(controller, tmp_path)

    async def scenario():
        await _start_playing(controller)
        # the first track's end is held back while a skip starts the
        # next track, then fires late
        stale_after = _end_track(voice_client)
        controller.skip()
        await _settle()
        await controller.backup.flush()
        snapshot = backup.read_bytes()
        threads_seen.clear()
        _in_thread(stale_after, None)
        await _settle()
        return snapshot

    snapshot = _run(controller, scenario)

    assert threads_seen == []
    assert _titles(controller) == ["second"]
    assert voice_client.stopped == 0
    assert voice_client.is_playing()
    assert _played(controller) == ["first", "second"]
    assert backup.read_bytes() == snapshot


def test_a_track_end_from_a_replaced_track_drops_its_pending_pick(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario():
        await _start_playing(controller)
        # a skip picks "second" and stops "first"; before its hop
        # runs, the queue head - "second" - is started anew
        controller.skip()
        await controller.ensure_playing()
        await _settle()
        after = _end_track(controller.guild.voice_client)
        _in_thread(after, None)

    _run(controller, scenario)

    assert _played(controller) == ["first", "second", "third"]


def test_a_stop_skips_the_backup_after_the_hop(
    threads_seen, controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()
        # stop() snapshots the queue itself; what follows is the hop
        threads_seen.clear()
        await _settle()

    _run(controller, scenario)

    # the hop ran - it advanced the emptied queue - and saved nothing:
    # the backup is the one stop() made
    assert "next" in [name for name, _ in threads_seen]
    assert _backup(controller, tmp_path) == ["first", "second"]
    assert controller.guild.voice_client.stopped == 1


def test_the_idle_timer_starts_after_the_last_track_ends(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        assert controller.timer._task is None
        _in_thread(after, None)
        await _settle()
        return controller.timer._task

    timer_task = _run(controller, scenario)

    assert timer_task is not None
    assert _titles(controller) == []


def test_the_after_callback_drops_the_track_end_once_the_loop_is_closed(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    # run() closes its loop on the way out, as bot shutdown does
    after = run(_start_and_end_first_track(controller))
    assert controller.bot.loop.is_closed()

    _, error = _in_thread(after, None)

    assert error is None
    assert _titles(controller) == ["first", "second"]
    assert _played(controller) == ["first"]


SAVED_URL = "https://example.invalid/track"


def _queue_saved_playlist_song(controller, from_saved_playlist=True):
    """Queues one song behind a playing track, stored as "stale title"
    in a saved playlist and loaded as "fresh title"; lets the preload
    run, and returns the saved playlist's entries and the queue."""

    async def queue_and_preload(ac, factory):
        await controller.enqueue(
            [
                ac.Song(
                    ac.SiteTypes.YT_DLP,
                    SAVED_URL,
                    title="fresh title",
                    saved_entry=(
                        ac.playlists.SavedEntry(
                            MIX,
                            SAVED_URL,
                        )
                        if from_saved_playlist
                        else None
                    ),
                )
            ]
        )
        await _settle(controller)
        contents = await ac.playlists.get(factory, MIX)
        return contents.entries, _titles(controller)

    return _with_saved_playlist_db(controller, queue_and_preload)


def _entry(controller, title):
    ac = sys.modules[type(controller).__module__]
    return ac.playlists.PlaylistEntry(SAVED_URL, title)


@pytest.mark.parametrize(
    "from_saved_playlist, stored_title",
    [(True, "fresh title"), (False, "stale title")],
)
def test_preloading_a_saved_playlist_song_refreshes_its_stored_title(
    controller, from_saved_playlist, stored_title
):
    entries, _ = _queue_saved_playlist_song(controller, from_saved_playlist)
    assert entries == [_entry(controller, stored_title)]


@pytest.mark.parametrize(
    "outcome, queue",
    [
        ("CURRENT", ["playing", "fresh title"]),
        # a failed preload leaves the song queued
        ("FAILED", ["playing", "fresh title"]),
    ],
)
def test_a_preload_that_extracted_nothing_leaves_the_stored_title_stale(
    controller, stub_loader, outcome, queue
):
    stub_loader.results["preload"] = stub_loader.Preload[outcome]
    entries, titles = _queue_saved_playlist_song(controller)
    assert entries == [_entry(controller, "stale title")]
    assert titles == queue


def test_a_failing_title_refresh_still_counts_as_a_successful_preload(
    controller, monkeypatch
):
    ac = sys.modules[type(controller).__module__]

    async def set_title(*args):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(ac.playlists, "set_title", set_title)
    entries, titles = _queue_saved_playlist_song(controller)
    assert entries == [_entry(controller, "stale title")]
    assert titles == ["playing", "fresh title"]


# an external disconnect is not a track end (#202)


async def _fire_without_raising(after, error=None):
    """Fires the after= callback from a plain thread and lets the loop
    run the hop; fails if either the thread or the loop raised."""
    loop = asyncio.get_running_loop()
    raised = []
    loop.set_exception_handler(lambda _loop, context: raised.append(context))
    _, thread_error = _in_thread(after, error)
    await _settle()
    assert thread_error is None
    assert raised == []


async def _start_then_disconnect(controller):
    """Starts the queue head, then writes its backup, then drops the
    guild's voice client as discord.py's cleanup does and fires the
    track's after= callback."""
    controller.bot.loop = asyncio.get_running_loop()
    await controller.ensure_playing()
    _save_backup(controller)
    await _settle()
    after = _end_track(controller.guild.voice_client)
    controller.guild.voice_client = None
    await _fire_without_raising(after)


def _fresh_voice_client(controller):
    controller.guild.voice_client = PlaybackVoiceClient()


# --- d!history: a song is recorded when it starts ---------------------


def _track_names(controller):
    return list(controller.playlist.trackname_history)


async def _nothing(controller):
    pass


async def _skip(controller):
    controller.skip()


def test_a_skip_in_the_middle_of_the_queue_records_the_skipped_song(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")
    _run_playing(controller, _skip)

    assert _track_names(controller) == ["first", "second"]


def test_skipping_the_last_song_records_it(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")
    _run_playing(controller, _skip)

    assert _track_names(controller) == ["only"]


def test_a_skip_with_loop_all_records_the_skipped_song(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")
    ac = sys.modules[type(controller).__module__]
    controller.playlist.loop = ac.LoopMode.ALL
    _run_playing(controller, _skip)

    assert _track_names(controller) == ["first", "second"]


def test_two_skips_before_the_end_hops_back_record_each_started_song_once(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third", "fourth")

    async def scenario(c):
        c.skip()
        c.skip()

    _run_playing(controller, scenario)

    assert _track_names(controller) == ["first", "third"]
    assert _played(controller) == ["first", "third"]
    assert _announced(controller) == ["first", "third"]


def _announced(controller):
    return [song.display_name for song in controller.panel.announced]


def _skipped(controller):
    return [song.title for song in controller.panel.skipped]


def test_a_stop_right_after_a_skip_plays_nothing_more(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario(c):
        c.skip()
        c.stop()

    _run_playing(controller, scenario)

    assert _played(controller) == ["first"]
    assert _announced(controller) == ["first"]
    assert _titles(controller) == []
    assert controller.is_idle()
    # the one stop() made
    assert _backup(controller, tmp_path) == ["second", "third"]


def test_a_disconnect_right_after_a_skip_starts_nothing(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario(c):
        c.skip()
        await c.udisconnect("test")

    _run_playing(controller, scenario)

    assert _played(controller) == ["first"]
    assert _announced(controller) == ["first"]
    assert controller.is_idle()
    assert not controller.guild.voice_client.is_playing()


def test_a_stop_right_after_prev_starts_nothing_new(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario(c):
        c.skip()
        await _settle()
        c.prev_song()
        c.stop()

    _run_playing(controller, scenario)

    assert _played(controller) == ["first", "second"]
    assert _titles(controller) == []
    assert controller.is_idle()


def test_a_skip_after_a_kick_plays_the_current_queue(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario(c):
        c.skip()
        await c.udisconnect("removed from voice channel")
        await _settle()
        _queue(c, "old", "fresh")
        c.skip()
        await _settle()

    _run_playing(controller, scenario)

    assert "second" not in _played(controller)
    assert _played(controller)[-1] == "fresh"


def test_prev_while_playing_records_the_outgoing_song(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario(c):
        c.skip()
        await _settle()
        c.prev_song()

    _run_playing(controller, scenario)

    assert _track_names(controller) == ["first", "second", "first"]


def test_a_stop_while_playing_leaves_the_stopped_song_in_the_history(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario(c):
        c.stop()

    _run_playing(controller, scenario)

    assert _track_names(controller) == ["first"]


def test_a_disconnect_while_playing_leaves_the_song_in_the_history(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario(c):
        await c.udisconnect("test")

    _run_playing(controller, scenario)

    assert _track_names(controller) == ["first"]


def test_a_song_that_fails_to_preload_is_not_recorded(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "broken")
    stub_loader.results["preload"] = stub_loader.Preload.FAILED

    _run_playing(controller, _nothing)

    assert _track_names(controller) == []
    assert _played(controller) == []


def test_a_song_without_a_direct_url_is_not_recorded(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "no url")
    controller.playlist[0].url = None

    _run_playing(controller, _nothing)

    assert _track_names(controller) == []
    assert _played(controller) == []


def test_a_play_the_voice_client_refuses_is_not_recorded(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)
    _queue(controller, "refused")
    controller.guild.voice_client.playing = True

    async def scenario():
        await controller.play_song(controller.playlist[0])

    _run(controller, scenario)
    assert _track_names(controller) == []
    # the on_play_failed teardown snapshots the queue, then empties it
    assert _backup(controller, tmp_path) == ["refused"]
    assert _titles(controller) == []
    assert started[0].killed and started[0].waited


def test_a_source_that_cannot_be_built_goes_the_play_failed_path(
    controller, monkeypatch, tmp_path
):
    import discord

    _fake_ffmpeg(monkeypatch)
    _queue(controller, "no ffmpeg")

    def refuse(song):
        raise discord.ClientException("ffmpeg was not found.")

    monkeypatch.setattr(controller.playback, "_make_source", refuse)

    async def scenario():
        await controller.play_song(controller.playlist[0])

    _run(controller, scenario)
    assert _track_names(controller) == []
    assert _backup(controller, tmp_path) == ["no ffmpeg"]
    assert _titles(controller) == []


def test_a_song_that_finishes_on_its_own_is_recorded_once(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")

    _run(controller, lambda: _end_first_track_on_audio_thread(controller))

    assert _track_names(controller) == ["first"]


def test_the_song_playing_now_is_in_the_history(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    _run_playing(controller, _nothing)

    assert controller.track_history().splitlines()[-1] == "first"


def test_each_repeat_of_a_single_track_loop_is_recorded(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")
    ac = sys.modules[type(controller).__module__]
    controller.playlist.loop = ac.LoopMode.SINGLE

    async def scenario(c):
        for _ in range(2):
            _in_thread(_end_track(c.guild.voice_client), None)
            await _settle()

    _run_playing(controller, scenario)

    assert _track_names(controller) == ["first", "first", "first"]


def test_restore_after_an_external_disconnect_starts_the_cut_off_song(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")

    async def scenario():
        await _start_then_disconnect(controller)
        assert _titles(controller) == ["first"]
        await controller.backup.flush()
        assert _backup(controller, tmp_path) == ["first"]
        await controller.udisconnect("test")
        _fresh_voice_client(controller)
        controller.load_backup()
        restored = await controller.start_restored()
        await _settle()
        return restored

    ac = sys.modules[type(controller).__module__]
    assert _run(controller, scenario) is ac.RestoreResult.RESTORED
    assert _played(controller) == ["first"]


def test_rejoining_before_the_timeout_plays_the_cut_off_song_again(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await _start_then_disconnect(controller)
        _fresh_voice_client(controller)
        await controller.ensure_playing()

    _run(controller, scenario)

    assert _played(controller) == ["first"]
    assert _titles(controller) == ["first", "second"]


def test_a_track_end_while_reconnecting_still_advances(
    controller, monkeypatch, instant_sleep
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await _start_playing(controller)
        voice_client = controller.guild.voice_client
        voice_client.connected = False
        _in_thread(_end_track(voice_client), None)
        await _settle()
        assert _played(controller) == ["first"]
        voice_client.connected = True

    _run(controller, scenario)

    assert _played(controller) == ["first", "second"]
    assert controller.guild.voice_client.disconnected is False
    assert _titles(controller) == ["second"]


def test_the_teardown_hop_after_a_disconnect_keeps_the_backup(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    old = controller.guild.voice_client

    async def scenario():
        after = await _start_and_end_first_track(controller)
        await controller.udisconnect("test")
        controller.guild.voice_client = None
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _backup(controller, tmp_path) == ["first", "second"]
    assert len(old.played) == 1


def _install_gated_preload(stub_loader, title, gate):
    """Wraps preload(): a song titled `title` is awaited through
    `gate(song)`; other titles fall through to the original preload."""
    original = stub_loader.preload

    async def preload(song):
        if song.title != title:
            return await original(song)
        return await gate(song)

    stub_loader.preload = preload


def _gated_preload(stub_loader, title):
    """Makes preload() of `title` wait on one future per call, in call
    order; returns those futures. Other titles succeed at once."""
    futures = []

    async def gate(song):
        stub_loader.calls.append(("preload", (song,)))
        future = asyncio.get_running_loop().create_future()
        futures.append(future)
        return await future

    _install_gated_preload(stub_loader, title, gate)
    return futures


def test_a_background_preload_failing_after_the_song_became_head_skips_only_it(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "a", "b", "c")

    async def scenario():
        futures = _gated_preload(stub_loader, "b")
        await _start_playing(controller)
        # the queue preload of "b" is pending; skipping makes "b" the
        # head, and the player's own preload of it pends too
        controller.skip()
        await _settle()
        assert len(futures) == 2
        futures[0].set_result(stub_loader.Preload.FAILED)
        await _settle()
        futures[1].set_result(stub_loader.Preload.FAILED)

    _run(controller, scenario)

    assert _played(controller) == ["a", "c"]


def test_every_preload_failing_leaves_a_long_queue_whole_and_silent(
    controller, stub_loader
):
    _queue(controller, "current")
    songs = _songs(controller, *[f"s{i}" for i in range(100)])
    stub_loader.results["preload"] = stub_loader.Preload.FAILED

    async def scenario():
        controller.guild.voice_client.playing = True
        await controller.enqueue(songs)

    _run(controller, scenario)

    assert len(_titles(controller)) == 101
    assert controller.panel.skipped == []


@pytest.mark.parametrize(
    "head_result, played, skipped",
    [
        pytest.param(
            StubLoader.Preload.EXTRACTED, ["a", "b"], [], id="head-extracted"
        ),
        pytest.param(
            StubLoader.Preload.FAILED, ["a", "c"], ["b"], id="head-failed"
        ),
    ],
)
def test_a_track_whose_background_preload_fails_plays_or_is_a_failed_track_once_by_its_head_preload(  # noqa: E501
    controller, stub_loader, monkeypatch, head_result, played, skipped
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "a", "b", "c")

    async def scenario():
        futures = _gated_preload(stub_loader, "b")
        await _start_playing(controller)
        futures[0].set_result(stub_loader.Preload.FAILED)
        await _settle()
        controller.skip()
        await _settle()
        futures[1].set_result(head_result)

    _run(controller, scenario)

    assert _played(controller) == played
    assert _skipped(controller) == skipped


@pytest.mark.parametrize(
    "end_sweep",
    [
        pytest.param(lambda c: c.stop(), id="stop"),
        pytest.param(lambda c: c.udisconnect("test"), id="teardown"),
    ],
)
def test_ending_a_sweep_keeps_it_ended_when_songs_are_queued_again(
    controller, stub_loader, monkeypatch, end_sweep
):
    _fake_ffmpeg(monkeypatch)
    songs = _queue(controller, "a", "b", "c")

    async def scenario():
        futures = _gated_preload(stub_loader, "b")
        await _start_playing(controller)
        result = end_sweep(controller)
        if inspect.isawaitable(result):
            await result
        await _settle()
        controller.playlist.add(songs[2])
        futures[0].set_result(stub_loader.Preload.EXTRACTED)

    _run(controller, scenario)

    assert "c" not in _preloaded(stub_loader)


def test_a_new_sweep_supersedes_the_running_one(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "a", "b", "c")
    extra = _songs(controller, "d")

    async def scenario():
        futures = _gated_preload(stub_loader, "b")
        await _start_playing(controller)
        await controller.enqueue(extra)
        await _settle()
        for future in futures:
            future.set_result(stub_loader.Preload.EXTRACTED)

    _run(controller, scenario)

    assert _preloaded(stub_loader).count("c") == 1


def _shared_gated_preload(stub_loader, title):
    """Like loader.preload for `title`: one in-flight future per song
    shared by its callers, resolved as failed when the caller that
    started it is cancelled. Returns the in-flight futures by song."""
    inflight = {}

    async def gate(song):
        future = inflight.get(song)
        if future is not None:
            return await asyncio.shield(future)
        stub_loader.calls.append(("preload", (song,)))
        future = inflight[song] = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if not future.done():
                future.set_result(stub_loader.Preload.FAILED)
            raise

    _install_gated_preload(stub_loader, title, gate)
    return inflight


def test_ending_a_sweep_does_not_fail_the_head_play_sharing_its_preload(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "a", "b")
    extra = _songs(controller, "c")

    async def scenario():
        inflight = _shared_gated_preload(stub_loader, "b")
        await _start_playing(controller)
        controller.skip()
        await _settle()
        # a new sweep supersedes the one awaiting "b"
        await controller.enqueue(extra)
        await _settle()
        for future in inflight.values():
            if not future.done():
                future.set_result(stub_loader.Preload.EXTRACTED)

    _run(controller, scenario)

    assert _played(controller) == ["a", "b"]
    assert controller.panel.skipped == []


def test_a_sweep_skips_a_song_removed_while_it_awaited_an_earlier_one(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    songs = _queue(controller, "a", "b", "c", "d")

    async def scenario():
        futures = _gated_preload(stub_loader, "b")
        await _start_playing(controller)
        controller.playlist.playque.remove(songs[2])
        futures[0].set_result(stub_loader.Preload.EXTRACTED)

    _run(controller, scenario)

    assert "c" not in _preloaded(stub_loader)
    assert "d" in _preloaded(stub_loader)


def _idle_timer_that_fires_at_once(controller, monkeypatch):
    """Lets the idle timer fire straight away, and returns the list a
    voice client disconnect() appends to: one entry per disconnect."""
    from config import config

    monkeypatch.setattr(config, "VC_TIMEOUT", 0)
    controller.bot.sessions.settings(controller.guild).vc_timeout = True
    voice_client = controller.guild.voice_client
    disconnects = []
    original = voice_client.disconnect

    async def disconnect(*, force=False):
        disconnects.append(force)
        await original(force=force)

    voice_client.disconnect = disconnect
    return disconnects


def _during_disconnect(controller, during, yields=1):
    """Makes the voice client's disconnect() run `during()` first, then
    yield `yields` times before disconnecting."""
    voice_client = controller.guild.voice_client
    original = voice_client.disconnect

    async def disconnect(*, force=False):
        during()
        for _ in range(yields):
            await asyncio.sleep(0)
        await original(force=force)

    voice_client.disconnect = disconnect


def test_a_track_end_hop_during_a_disconnect_starts_no_idle_timer(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")

    async def scenario():
        await _start_playing(controller)
        disconnects = _idle_timer_that_fires_at_once(controller, monkeypatch)
        after = controller.guild.voice_client.detach_after()
        _during_disconnect(
            controller,
            lambda: after(None),
            yields=3,  # the hop and the task it schedules run first
        )
        await controller.udisconnect("test")
        await _settle()
        return disconnects

    # a timer started by the hop would disconnect a second time
    assert len(_run(controller, scenario)) == 1


def test_a_disposed_controller_leaves_no_timer_running(
    controller, monkeypatch
):
    async def scenario():
        disconnects = _idle_timer_that_fires_at_once(controller, monkeypatch)
        _during_disconnect(
            controller, lambda: controller.add_task(controller.timer.start())
        )
        await controller.dispose()
        await _settle()
        return disconnects

    assert len(_run(controller, scenario)) == 1


def test_a_track_end_after_a_plain_stop_starts_the_idle_timer(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")

    async def scenario():
        await _start_playing(controller)
        _idle_timer_that_fires_at_once(controller, monkeypatch)
        controller.stop()
        await _settle()
        return controller.guild.voice_client.disconnected

    assert _run(controller, scenario)


def test_a_track_end_after_the_idle_timer_expired_starts_it_again(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")

    async def scenario():
        await _start_playing(controller)
        disconnects = _idle_timer_that_fires_at_once(controller, monkeypatch)
        after = controller.guild.voice_client.detach_after()
        controller.guild.voice_client.playing = False
        await controller.timer.start()
        await _settle()
        assert len(disconnects) == 1
        after(None)
        await _settle()
        return disconnects

    assert len(_run(controller, scenario)) == 2


def test_a_queue_that_ends_while_a_timeouts_backup_is_written_times_out(
    controller, monkeypatch, held_write
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")
    client = controller.guild.voice_client

    async def scenario():
        await _start_playing(controller)
        disconnects = _idle_timer_that_fires_at_once(controller, monkeypatch)
        client.playing = False
        await controller.timer.start()
        await held_write.reached()
        await _settle()
        assert len(disconnects) == 1

        # a new session, whose only track ends with the write still held
        _queue(controller, "next")
        await _start_playing(controller)
        after = client.detach_after()
        client.playing = False
        after(None)
        await _settle()
        timeouts = len(disconnects)
        held_write.release()
        return timeouts

    assert _run(controller, scenario) == 2


def test_volume_down_lowers_the_volume_to_zero_from_five(controller):
    _queue(controller, "current")
    controller.guild.voice_client.playing = True
    controller.set_volume(5)

    controller.volume_down()

    assert controller.volume == 0


def test_the_snapshot_is_inactive_with_nothing_playing_or_paused(controller):
    _queue(controller, "current")

    snapshot = controller.panel_snapshot()

    assert not snapshot.active
    assert snapshot.current_song is None


def test_the_snapshot_of_a_playing_track(controller):
    _queue(controller, "current")
    controller.guild.voice_client.playing = True

    snapshot = controller.panel_snapshot()

    assert snapshot.active and not snapshot.paused
    assert snapshot.current_song is controller.playlist[0]
    assert snapshot.volume == 70


def test_the_snapshot_of_a_paused_track(controller):
    _queue(controller, "current")
    controller.guild.voice_client.paused = True

    snapshot = controller.panel_snapshot()

    assert snapshot.active and snapshot.paused


def test_the_snapshot_has_next_only_with_a_song_behind_the_current_one(
    controller,
):
    _queue(controller, "current")
    controller.guild.voice_client.playing = True
    assert not controller.panel_snapshot().has_next

    _queue(controller, "behind")

    assert controller.panel_snapshot().has_next


def test_the_snapshot_has_previous_only_with_history(controller):
    _queue(controller, "current")
    controller.guild.voice_client.playing = True
    assert not controller.panel_snapshot().has_previous

    controller.playlist.playhistory.append(_song(controller, "old"))

    assert controller.panel_snapshot().has_previous


def test_has_prev_follows_its_playlist(controller):
    assert controller.has_prev() == controller.playlist.has_prev()
    assert not controller.has_prev()

    controller.playlist.playhistory.append(_song(controller, "old"))
    assert controller.has_prev() == controller.playlist.has_prev()
    assert controller.has_prev()


def test_current_song_is_nothing_when_active_with_an_empty_queue(controller):
    controller.guild.voice_client.playing = True

    assert controller.current_song is None
    assert controller.panel_snapshot().current_song is None


def test_the_snapshot_reports_an_empty_queue(controller):
    controller.guild.voice_client.playing = True

    assert controller.panel_snapshot().queue_empty
    _queue(controller, "current")
    assert not controller.panel_snapshot().queue_empty


def test_the_snapshot_follows_the_loop_mode_and_the_volume(controller):
    _queue(controller, "current")
    controller.guild.voice_client.playing = True
    controller.loop()
    controller.set_volume(30)

    snapshot = controller.panel_snapshot()

    assert snapshot.loop_mode == controller.playlist.loop
    assert snapshot.loop_mode != "off"
    assert snapshot.volume == 30


def test_the_queue_embed_is_the_playlists_queue_embed(controller):
    _queue(controller, "current")

    assert controller.queue_embed().to_dict() == (
        controller.playlist.queue_embed().to_dict()
    )


def _rewriting_preload(stub_loader, normalised):
    """Makes every extraction rewrite the song's web page URL, as
    yt-dlp does when it normalises it or resolves a Spotify entry."""

    async def preload(song):
        song.webpage_url = normalised
        return stub_loader.Preload.EXTRACTED

    stub_loader.preload = preload


def _with_saved_playlist_db(controller, run_in_db):
    """Queues a playing track and a "stale title" saved playlist `MIX`,
    awaits `run_in_db(ac, factory)` with the module and the DB session
    factory, and returns what it returns."""
    ac = sys.modules[type(controller).__module__]
    _queue(controller, "playing")

    async def scenario():
        async with in_memory_db(sys.modules["musicbot.settings"]) as factory:
            await ac.playlists.save(
                factory,
                MIX,
                [ac.playlists.PlaylistEntry(SAVED_URL, "stale title")],
            )
            controller.bot.DbSession = factory
            controller.guild.voice_client.playing = True
            return await run_in_db(ac, factory)

    return _run(controller, scenario)


def _stored_titles(ac, factory):
    async def get():
        contents = await ac.playlists.get(factory, MIX)
        return [entry.title for entry in contents.entries]

    return get()


def test_a_song_loaded_from_a_saved_playlist_keeps_its_title_refresh(
    controller, stub_loader
):
    _rewriting_preload(stub_loader, "https://example.invalid/normalised")

    async def load_and_preload(ac, factory):
        ctx, _ = command_ctx(
            controller, db_session=factory, announce_songs=True
        )
        await Music._playlist_load.callback(shared_cog(Music), ctx, "mix")
        await _settle(controller)
        song = controller.playlist.playque[-1]
        titles = []
        for n in range(2):
            # the stream URL expired: the song is extracted again
            song.title = f"fresh title {n}"
            assert await controller._preload(song)
            titles.append(await _stored_titles(ac, factory))
        return titles

    assert _with_saved_playlist_db(controller, load_and_preload) == [
        ["fresh title 0"],
        ["fresh title 1"],
    ]


# --- a pending start: the gap between committing to a track and
# handing it to the voice client (#193, #203, #218) ---


def _pending_start(controller, stub_loader, monkeypatch, *titles, result=None):
    """Queues `titles` and starts the first one with its preload held.
    Returns (release event, the start's task, its song)."""
    _fake_ffmpeg(monkeypatch)
    _queue(controller, *titles)
    slow = controller.playlist[0]
    release = stub_loader.hold(slow, result)
    task = asyncio.ensure_future(controller.ensure_playing())
    return release, task, slow


def _without_url(controller, title):
    song = _song(controller, title)
    song.url = None
    return song


def _old_track(controller):
    song = _song(controller, "old")
    controller.playlist.playhistory.append(song)
    return song


async def _finish(task):
    await _settle()
    await task
    await _settle()


def test_queueing_during_a_pending_start_starts_nothing_new(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow", "next"
        )
        await _settle()
        await controller.enqueue(_songs(controller, "added"))
        release.set()
        await _finish(task)

    _run(controller, scenario)

    assert _played(controller) == ["slow"]
    assert controller.guild.voice_client.disconnected is False
    assert _titles(controller) == ["slow", "next", "added"]


def test_the_inactivity_timeout_during_a_pending_start_does_not_disconnect(
    controller, stub_loader, monkeypatch
):
    import types

    sett = controller.bot.sessions.settings(controller.guild)
    sett.vc_timeout = True
    controller.guild.voice_client.channel.members = [
        types.SimpleNamespace(bot=False)
    ]

    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow"
        )
        await _settle()
        await controller.timeout_handler()
        release.set()
        await _finish(task)

    _run(controller, scenario)

    assert controller.guild.voice_client.disconnected is False
    assert _played(controller) == ["slow"]


def test_the_inactivity_timeout_of_a_paused_bot_disconnects(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")
    controller.bot.sessions.settings(controller.guild).vc_timeout = True
    voice_client = controller.guild.voice_client
    voice_client.channel.members = [types.SimpleNamespace(bot=False)]

    async def scenario():
        await _start_playing(controller)
        controller.pause()
        assert voice_client.is_paused()
        await controller.timeout_handler()

    _run(controller, scenario)

    assert voice_client.disconnected is True


def test_a_local_batch_during_a_pending_start_starts_nothing_new(
    controller, stub_loader, monkeypatch
):
    batch = _local_batch(
        controller, stub_loader, monkeypatch, ("a", "b"), ["a", "b"]
    )

    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow"
        )
        await _settle()
        await controller.process_local_tracks(batch, "test")
        release.set()
        await _finish(task)

    _run(controller, scenario)

    assert _played(controller) == ["slow"]
    assert controller.guild.voice_client.disconnected is False
    assert _titles(controller) == ["slow", "a", "b"]


def test_restore_during_a_pending_start_is_refused(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]

    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow", "next"
        )
        await _settle()
        result = controller.load_backup()
        release.set()
        await _finish(task)
        return result

    result = _run(controller, scenario)

    assert result is ac.RestoreResult.REFUSED_WHILE_ACTIVE
    assert _played(controller) == ["slow"]
    assert controller.guild.voice_client.disconnected is False


# --- a restore's second half: start_restored(), after the voice join ---


def _load_backup_of(controller, monkeypatch, *titles):
    """Reloads a queue backup holding `titles`, as the first half of
    a restore does."""
    _fake_ffmpeg(monkeypatch)
    _queue(controller, *titles)
    _save_backup(controller)
    controller.playlist.clear()
    controller.load_backup()
    assert _titles(controller) == list(titles)


@pytest.mark.parametrize("pause", [False, True])
def test_a_restore_overtaken_by_a_playing_start_is_refused(
    controller, monkeypatch, tmp_path, pause
):
    ac = sys.modules[type(controller).__module__]
    backup = _backup_path(controller, tmp_path)

    async def scenario():
        _load_backup_of(controller, monkeypatch, "first", "second")
        await controller.ensure_playing()
        if pause:
            controller.guild.voice_client.pause()
        await controller.backup.flush()
        before = (_titles(controller), backup.read_bytes())
        result = await controller.start_restored()
        await controller.backup.flush()
        return result, before, (_titles(controller), backup.read_bytes())

    result, before, after = _run(controller, scenario)

    assert result is ac.RestoreResult.REFUSED_WHILE_ACTIVE
    assert controller.guild.voice_client.disconnected is False
    assert _played(controller) == ["first"]
    assert after == before


def test_a_restore_overtaken_by_a_pending_start_is_refused(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]

    async def scenario():
        _load_backup_of(controller, monkeypatch, "slow", "next")
        release = stub_loader.hold(controller.playlist[0])
        task = asyncio.ensure_future(controller.ensure_playing())
        await _settle()
        result = await controller.start_restored()
        handed = _played(controller)
        release.set()
        await _finish(task)
        return result, handed

    result, handed = _run(controller, scenario)

    assert result is ac.RestoreResult.REFUSED_WHILE_ACTIVE
    assert handed == []
    assert _played(controller) == ["slow"]
    assert controller.guild.voice_client.disconnected is False


def test_two_restores_started_together_start_the_queue_once(
    controller, monkeypatch
):
    ac = sys.modules[type(controller).__module__]

    async def scenario():
        _load_backup_of(controller, monkeypatch, "first", "second")
        return await asyncio.gather(
            controller.start_restored(), controller.start_restored()
        )

    assert _run(controller, scenario) == [
        ac.RestoreResult.RESTORED,
        ac.RestoreResult.REFUSED_WHILE_ACTIVE,
    ]
    assert _played(controller) == ["first"]
    assert controller.guild.voice_client.disconnected is False


def test_a_restore_whose_only_track_fails_has_nothing_to_restore(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]
    _failing_preloads(stub_loader, "bad")

    async def scenario():
        _load_backup_of(controller, monkeypatch, "bad")
        return await controller.start_restored()

    result = _run(controller, scenario)

    assert result is ac.RestoreResult.NOTHING_TO_RESTORE
    assert _skipped(controller) == ["bad"]
    assert _played(controller) == []


def test_a_restore_whose_first_track_fails_goes_on_to_the_next(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]
    _failing_preloads(stub_loader, "bad")

    async def scenario():
        _load_backup_of(controller, monkeypatch, "bad", "good")
        return await controller.start_restored()

    assert _run(controller, scenario) is ac.RestoreResult.RESTORED
    assert _skipped(controller) == ["bad"]
    assert _played(controller) == ["good"]


def _restore_overtaken_while_loading(
    controller, stub_loader, monkeypatch, overtake
):
    """Restores "slow" and "next" with the preload of "slow" held, runs
    `overtake()` meanwhile, and returns what start_restored() did."""

    async def scenario():
        _load_backup_of(controller, monkeypatch, "slow", "next")
        release = stub_loader.hold(controller.playlist[0])
        task = asyncio.ensure_future(controller.start_restored())
        await _settle()
        overtake()
        await _settle()
        release.set()
        return await task

    return _run(controller, scenario)


def test_a_stop_while_a_restore_loads_leaves_nothing_to_restore(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]

    result = _restore_overtaken_while_loading(
        controller, stub_loader, monkeypatch, controller.stop
    )

    assert result is ac.RestoreResult.NOTHING_TO_RESTORE
    assert _played(controller) == []


def test_a_step_back_while_a_restore_loads_plays_the_previous_track(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]

    def step_back():
        _old_track(controller)
        assert controller.prev_song()

    result = _restore_overtaken_while_loading(
        controller, stub_loader, monkeypatch, step_back
    )

    assert result is ac.RestoreResult.RESTORED
    assert _played(controller) == ["old"]
    assert controller.guild.voice_client.disconnected is False


def test_losing_the_voice_client_while_a_restore_loads_is_a_disconnect(
    controller, stub_loader, monkeypatch
):
    ac = sys.modules[type(controller).__module__]
    client = controller.guild.voice_client

    def leave_voice():
        controller.guild.voice_client = None

    result = _restore_overtaken_while_loading(
        controller, stub_loader, monkeypatch, leave_voice
    )

    assert result is ac.RestoreResult.REFUSED_WHILE_DISCONNECTING
    assert client.played == []


def test_a_restore_whose_play_is_refused_disconnects_and_keeps_the_backup(
    controller, monkeypatch, tmp_path
):
    import discord

    ac = sys.modules[type(controller).__module__]
    guild = controller.guild
    client = guild.voice_client = _UnregisteringVoiceClient(guild)

    def refuse(source, *, after=None):
        raise discord.ClientException("Not connected to voice.")

    client.play = refuse

    async def scenario():
        _load_backup_of(controller, monkeypatch, "first", "second")
        return await controller.start_restored()

    result = _run(controller, scenario)

    assert result is ac.RestoreResult.REFUSED_WHILE_DISCONNECTING
    assert client.disconnected is True
    assert _titles(controller) == []
    assert _backup(controller, tmp_path) == ["first", "second"]


def test_prev_during_a_pending_start_plays_the_previous_track_only(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow", "next"
        )
        await _settle()
        _old_track(controller)
        assert controller.prev_song()
        await _settle()
        before = len(stub_loader.calls)
        release.set()
        await _finish(task)
        await _settle()
        return _preloaded(stub_loader, since=before)

    later = _run(controller, scenario)

    assert _played(controller) == ["old"]
    assert "slow" not in later
    assert controller.guild.voice_client.disconnected is False
    assert controller.panel.skipped == []


def test_next_during_a_pending_start_skips_it_and_plays_the_one_after(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow", "next", "third"
        )
        await _settle()
        controller.skip()
        await _settle()
        before = len(stub_loader.calls)
        release.set()
        await _finish(task)
        await _settle()
        return _preloaded(stub_loader, since=before)

    later = _run(controller, scenario)

    assert _played(controller) == ["next"]
    assert later == []
    assert controller.guild.voice_client.disconnected is False
    assert _titles(controller) == ["next", "third"]
    assert controller.panel.skipped == []


def _preloads_after_release(controller, stub_loader, monkeypatch, act):
    """Holds a start's preload, runs `act`, releases the preload and
    returns the titles preloaded after the release."""

    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow", "next"
        )
        await _settle()
        await act()
        before = len(stub_loader.calls)
        release.set()
        await _finish(task)
        return _preloaded(stub_loader, since=before)

    return _run(controller, scenario)


def test_a_stop_during_a_pending_start_leaves_nothing_playing(
    controller, stub_loader, monkeypatch
):
    async def act():
        controller.stop()

    later = _preloads_after_release(controller, stub_loader, monkeypatch, act)

    assert _played(controller) == []
    assert later == []
    assert controller.panel.skipped == []
    assert controller.guild.voice_client.disconnected is False


def test_a_disconnect_during_a_pending_start_leaves_nothing_playing(
    controller, stub_loader, monkeypatch
):
    async def act():
        await controller.udisconnect("test")

    later = _preloads_after_release(controller, stub_loader, monkeypatch, act)

    assert _played(controller) == []
    assert later == []
    assert controller.panel.skipped == []
    assert controller.guild.voice_client.disconnected is True


def test_losing_the_voice_client_during_a_pending_start_plays_nothing(
    controller, stub_loader, monkeypatch
):
    voice_client = controller.guild.voice_client

    async def act():
        controller.guild.voice_client = None

    later = _preloads_after_release(controller, stub_loader, monkeypatch, act)

    assert voice_client.played == []
    assert later == []
    assert controller.panel.skipped == []
    # the abandoned start no longer holds the bot busy
    controller.guild.voice_client = voice_client
    assert controller.is_idle()


def test_a_stale_failed_preload_skips_nothing_and_moves_nothing(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller,
            stub_loader,
            monkeypatch,
            "slow",
            "next",
            result=stub_loader.Preload.FAILED,
        )
        await _settle()
        _old_track(controller)
        controller.prev_song()
        release.set()
        await _finish(task)

    _run(controller, scenario)
    assert _played(controller) == ["old"]
    assert controller.panel.skipped == []
    # the queue preload behind "old" met a FAILED result for "slow" and
    # left it queued; "next" was not started or dropped by the stale one
    assert _titles(controller) == ["old", "slow", "next"]


def test_a_current_failed_preload_skips_to_the_next_track(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller,
            stub_loader,
            monkeypatch,
            "slow",
            "next",
            result=stub_loader.Preload.FAILED,
        )
        await _settle()
        release.set()
        await _finish(task)

    _run(controller, scenario)

    assert len(controller.panel.skipped) == 1
    assert _played(controller) == ["next"]


def test_a_current_failed_preload_with_nothing_after_it_ends_the_start(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller,
            stub_loader,
            monkeypatch,
            "slow",
            result=stub_loader.Preload.FAILED,
        )
        await _settle()
        release.set()
        await _finish(task)
        await controller.enqueue(_songs(controller, "later"))

    _run(controller, scenario)

    assert _played(controller) == ["later"]


def test_a_stale_start_without_a_url_moves_nothing(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        controller.playlist.add(_without_url(controller, "slow"))
        _queue(controller, "next")
        _fake_ffmpeg(monkeypatch)
        release = stub_loader.hold(controller.playlist[0])
        task = asyncio.ensure_future(controller.ensure_playing())
        await _settle()
        _old_track(controller)
        controller.prev_song()
        release.set()
        await _finish(task)

    _run(controller, scenario)

    assert _played(controller) == ["old"]
    assert _titles(controller) == ["old", "slow", "next"]


def test_a_current_start_without_a_url_ends_the_start(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        controller.playlist.add(_without_url(controller, "slow"))
        _fake_ffmpeg(monkeypatch)
        await controller.ensure_playing()
        await controller.enqueue(_songs(controller, "later"))

    _run(controller, scenario)

    assert _played(controller) == ["later"]


def test_a_superseded_start_dropping_out_leaves_the_newer_one_pending(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        release, task, _ = _pending_start(
            controller, stub_loader, monkeypatch, "slow", "next"
        )
        await _settle()
        old = _old_track(controller)
        newer = stub_loader.hold(old)
        controller.prev_song()
        await _settle()
        before = len(stub_loader.calls)
        release.set()
        await _finish(task)
        later = _preloaded(stub_loader, since=before)
        await controller.enqueue(_songs(controller, "added"))
        await _settle()
        assert _played(controller) == []
        newer.set()
        await _settle()
        return later

    later = _run(controller, scenario)

    assert _played(controller) == ["old"]
    assert "slow" not in later
    assert controller.guild.voice_client.disconnected is False


# An idle controller with an empty queue must leave the last real backup
# alone: it is what d!restore reloads.


def test_a_second_disconnect_leaves_the_backup_holding_the_queue(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await controller.ensure_playing()
        await controller.udisconnect("d!disconnect")
        controller.guild.voice_client = None
        await controller.udisconnect("voice state")

    _run(controller, scenario)

    assert _backup(controller, tmp_path) == ["first", "second"]


def test_a_disconnect_after_a_stop_leaves_the_stop_backup(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()
        await controller.udisconnect("inactivity timeout")

    _run(controller, scenario)

    assert _backup(controller, tmp_path) == ["first", "second"]


def test_disconnecting_a_new_idle_controller_keeps_an_existing_backup(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "kept", "also kept")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()
        restarted = type(controller)(
            controller.bot, controller.guild, controller.panel
        )
        await restarted.udisconnect("shutdown")

    _run(controller, scenario)

    assert _backup(controller, tmp_path) == ["kept", "also kept"]


@pytest.mark.parametrize("intent", ["pause", "clear"])
def test_pause_and_clear_on_an_idle_empty_queue_keep_the_backup(
    controller, monkeypatch, tmp_path, intent
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "kept")

    async def scenario():
        await controller.ensure_playing()
        controller.stop()

    _run(controller, scenario)
    assert _titles(controller) == []

    getattr(controller, intent)()

    assert _backup(controller, tmp_path) == ["kept"]


def test_a_queue_that_plays_to_its_end_leaves_an_empty_backup(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        after(None)

    _run(controller, scenario)

    assert _backup(controller, tmp_path) == []


def test_disconnecting_while_playing_leaves_the_backup_holding_the_queue(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await controller.ensure_playing()
        await controller.udisconnect("d!disconnect")

    _run(controller, scenario)

    assert _backup(controller, tmp_path) == ["first", "second"]


def _title_less_song(controller):
    song = _song(controller, "untitled")
    song.title = None
    controller.playlist.add(song)
    return song


def test_a_title_less_song_is_in_the_history_by_its_webpage_url(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    song = _title_less_song(controller)

    _run_playing(controller, _nothing)

    assert song.webpage_url in controller.track_history()


def test_a_title_less_song_whose_preload_fails_is_skipped_by_its_url(
    controller, stub_loader, monkeypatch
):
    async def scenario():
        song = _title_less_song(controller)
        stub_loader.results["preload"] = stub_loader.Preload.FAILED
        await controller.play_song(song)
        return song

    song = _run(controller, scenario)

    (reported,) = controller.panel.skipped
    assert reported is song


def test_remove_names_a_title_less_song_by_its_webpage_url(controller):
    _queue(controller, "current")
    song = _title_less_song(controller)
    ctx, sent = command_ctx(controller)

    async def scenario():
        await Music._remove.callback(shared_cog(Music), ctx, 2)

    _run(controller, scenario)

    assert sent == [f"Removed #2: {song.webpage_url}"]


def test_start_idle_timer_starts_the_timer(controller):
    async def scenario():
        await controller.start_idle_timer(True)
        return controller.timer._task

    assert run(scenario()) is not None


def test_start_idle_timer_starts_none_while_disconnecting(controller):
    async def scenario():
        observed = []

        async def attempt():
            await controller.start_idle_timer(True)
            observed.append(controller.timer._task)

        _during_disconnect(controller, lambda: controller.add_task(attempt()))
        await controller.udisconnect("test")
        return observed

    assert _run(controller, scenario) == [None]


def test_pause_at_the_first_await_of_a_disconnect_leaves_no_timer(controller):
    async def scenario():
        controller.bot.loop = asyncio.get_running_loop()
        controller.guild.voice_client.playing = True
        reached = asyncio.Event()
        release = asyncio.Event()

        async def playback_ended():
            reached.set()
            await release.wait()

        controller.panel.playback_ended = playback_ended
        disconnect = asyncio.create_task(controller.udisconnect("test"))
        await reached.wait()
        controller.pause()
        release.set()
        await disconnect
        await _settle()
        return controller.timer._task

    assert run(scenario()) is None


@pytest.mark.parametrize(
    "loaded, requested, skipped",
    [
        (("a", "c"), ["a", "b", "c"], ["b"]),
        (("a", "b"), ["a", "b"], []),
    ],
)
def test_a_local_batch_reports_what_it_loaded_and_skipped(
    controller, stub_loader, monkeypatch, loaded, requested, skipped
):
    _fake_ffmpeg(monkeypatch)
    batch = _local_batch(
        controller, stub_loader, monkeypatch, loaded, requested
    )

    async def scenario():
        return await controller.process_local_tracks(batch, "test")

    outcome = _run(controller, scenario)

    assert (outcome.kind.value, outcome.count, outcome.skipped) == (
        "library_pick",
        len(loaded),
        tuple(f"Name {t}" for t in skipped),
    )


def test_a_disconnect_tells_the_panel_that_playback_ended(controller):
    _run(controller, lambda: controller.udisconnect("test"))

    assert controller.panel.ended == 1


def test_the_controller_imports_nothing_from_discord_ui():
    import musicbot.audiocontroller as module

    imported = imported_names(module)

    assert [m for m in imported if m.startswith("discord.ui")] == []
    assert "musicbot.player_panel" not in imported
    assert "discord.ui" not in attribute_names(module)


# --- the expired-token regression: the real panel over a channel whose
# send raises 50027 never stalls playback ---


def test_a_failed_announcement_still_lets_the_next_preload_be_scheduled(
    expired_panel_seam, monkeypatch
):
    real, stub_loader = expired_panel_seam
    _fake_ffmpeg(monkeypatch)
    _queue(real, "first", "second")

    _run(real, lambda: _start_playing(real))

    assert _preloaded(stub_loader) == ["first", "second"]


def test_a_failed_skipped_notice_still_lets_the_queue_advance(
    expired_panel_seam, monkeypatch
):
    real, stub_loader = expired_panel_seam

    async def scenario():
        release, task, _ = _pending_start(
            real,
            stub_loader,
            monkeypatch,
            "slow",
            "next",
            result=stub_loader.Preload.FAILED,
        )
        await _settle()
        release.set()
        await _finish(task)

    _run(real, scenario)

    assert _played(real) == ["next"]
    assert "slow" not in _titles(real)
    assert _titles(real)[0] == "next"


def _custom_song(controller):
    ac = sys.modules[type(controller).__module__]
    return ac.Song(
        ac.SiteTypes.CUSTOM,
        "https://example.invalid/custom",
        url="https://example.invalid/custom.mp3",
        title="custom",
    )


def test_a_custom_song_opens_only_the_http_protocol_stack(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    source = controller._make_source(_custom_song(controller))

    before = source.original.kwargs["before_options"]
    assert source.original.url == "https://example.invalid/custom.mp3"
    assert "-protocol_whitelist http,https,tcp,tls,crypto" in before
    assert "-reconnect 1" in before


def test_a_piped_song_reads_ffmpeg_from_a_pipe_with_no_reconnect(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    source = controller._make_source(_song(controller, "piped"))

    kwargs = source.original.kwargs
    assert "pipe" not in kwargs
    assert kwargs["before_options"] == "-protocol_whitelist pipe,fd"


@pytest.mark.parametrize(
    "host, piped",
    [
        ("YT_DLP", True),
        ("SPOTIFY", True),
        ("NOT_URL", True),
        ("CUSTOM", False),
        ("LOCAL_LIBRARY", False),
    ],
)
def test_make_source_pipes_every_host_but_custom_and_local(
    controller, monkeypatch, host, piped
):
    import discord

    _fake_ffmpeg(monkeypatch)
    ac = sys.modules["musicbot.audiocontroller"]
    song = ac.Song(
        ac.SiteTypes[host],
        "https://example.invalid/page",
        url="https://example.invalid/stream",
        title=host,
    )
    song.download_info = {"url": "https://example.invalid/stream"}

    source = controller._make_source(song)

    assert isinstance(source, discord.PCMVolumeTransformer)
    assert isinstance(source.original, ac._PipedSource) is piped
    assert source.original.url == "https://example.invalid/stream"


def test_a_piped_ffmpeg_takes_the_download_as_its_process_stdin(monkeypatch):
    """No pipe=True writer thread: ffmpeg reads `-` straight from the
    stdin it is spawned with."""
    import discord

    ac = sys.modules["musicbot.audiocontroller"]
    spawned = []

    class Recording(discord.AudioSource):
        def __init__(self, source, **kwargs):
            self.source, self.kwargs = source, kwargs
            self._spawn_process(["ffmpeg"], stdin=subprocess.DEVNULL)

        def _spawn_process(self, args, **subprocess_kwargs):
            spawned.append(subprocess_kwargs)

    monkeypatch.setattr(discord, "FFmpegPCMAudio", Recording)
    download_stdout = object()
    source = ac._piped_ffmpeg(download_stdout, options="-loglevel error")

    assert source.source == "-"
    assert "pipe" not in source.kwargs
    assert spawned == [{"stdin": download_stdout}]


def _popen_spy(monkeypatch, stdin_error=None):
    import subprocess

    ac = sys.modules["musicbot.audiocontroller"]
    calls = []

    class Stdin:
        def __init__(self):
            self.written = b""
            self.closed = False

        def write(self, data):
            if stdin_error:
                raise stdin_error
            self.written += data

        def close(self):
            self.closed = True

    class Process:
        def __init__(self, args, **kwargs):
            calls.append((args, kwargs))
            self.stdin = Stdin()
            self.stdout = object()

    monkeypatch.setattr(subprocess, "Popen", Process)
    return ac, calls


def test_the_download_runs_yt_dlp_with_the_info_json_on_its_stdin(
    monkeypatch,
):
    import json

    ac, calls = _popen_spy(monkeypatch)
    process = ac._start_download({"id": "x", "url": "https://s/x"})

    args, kwargs = calls[0]
    assert args == [
        sys.executable,
        "-m",
        "yt_dlp",
        "--quiet",
        "--no-progress",
        "--load-info-json",
        "-",
        "-o",
        "-",
    ]
    assert "stderr" not in kwargs
    assert kwargs["stdout"] == __import__("subprocess").PIPE
    assert json.loads(process.stdin.written) == {
        "id": "x",
        "url": "https://s/x",
    }
    assert process.stdin.closed


def test_a_stdin_write_to_an_exited_yt_dlp_is_swallowed(monkeypatch):
    ac, _ = _popen_spy(monkeypatch, stdin_error=BrokenPipeError())

    assert ac._start_download({"id": "x"}).stdout is not None


def test_cleaning_up_a_piped_source_kills_and_reaps_yt_dlp(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    started = _recording_downloads(monkeypatch)
    source = controller._make_source(_song(controller, "piped"))
    source.cleanup()

    assert (started[0].killed, started[0].waited) == (True, True)


def test_a_failed_ffmpeg_build_kills_and_reaps_yt_dlp(controller, monkeypatch):
    import discord

    started = _recording_downloads(monkeypatch)

    def refuse(*args, **kwargs):
        raise discord.ClientException("ffmpeg was not found.")

    monkeypatch.setattr(
        sys.modules["musicbot.audiocontroller"], "_piped_ffmpeg", refuse
    )

    with pytest.raises(discord.ClientException):
        controller._make_source(_song(controller, "piped"))
    assert (started[0].killed, started[0].waited) == (True, True)


def test_a_song_without_download_info_starts_no_yt_dlp(
    controller, monkeypatch, capsys
):
    _fake_ffmpeg(monkeypatch)
    ac = sys.modules["musicbot.audiocontroller"]

    def start(info):
        raise AssertionError("no process expected")

    monkeypatch.setattr(ac, "_start_download", start)
    song = _song(controller, "bare")
    song.download_info = None
    source = controller._make_source(song)

    assert source.original.url is subprocess.DEVNULL
    assert "no download info" in capsys.readouterr().err


def test_a_local_library_song_opens_only_file(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    ac = sys.modules[type(controller).__module__]
    song = ac.Song(
        ac.SiteTypes.LOCAL_LIBRARY,
        "file:///music/a.mp3",
        url="/music/a.mp3",
        title="local",
    )
    source = controller._make_source(song)

    assert source.original.kwargs["before_options"] == (
        "-protocol_whitelist file"
    )


class _UnregisteringVoiceClient(PlaybackVoiceClient):
    """As discord.py's: closing it unregisters whatever client the guild
    has registered."""

    def __init__(self, guild):
        super().__init__()
        self.guild = guild

    async def disconnect(self, *, force=False):
        await super().disconnect(force=force)
        self.guild.voice_client = None


def _announcing_disconnect(controller, monkeypatch, during):
    """Switches ANNOUNCE_DISCONNECT on (monkeypatch restores it) and
    makes the announcement end after one poll, running `during()` at
    that poll; the poll's sleep does not wait."""
    _quick_goodbye(monkeypatch)
    client = controller.guild.voice_client
    polls = []

    def is_playing():
        if not client.played:  # the sound has not started yet
            return client.playing
        polls.append(1)
        if len(polls) == 1:
            during()
            return True
        client.playing = False
        return False

    client.is_playing = is_playing
    return client


def test_a_disconnect_survives_the_voice_client_vanishing_mid_sound(
    controller, monkeypatch
):
    guild = controller.guild
    _announcing_disconnect(
        controller, monkeypatch, lambda: setattr(guild, "voice_client", None)
    )

    assert _run(controller, lambda: controller.udisconnect("test")) is True


def test_a_disconnect_leaves_a_replacement_voice_client_alone(
    controller, monkeypatch
):
    guild = controller.guild
    replacement = PlaybackVoiceClient()
    old = _announcing_disconnect(
        controller,
        monkeypatch,
        lambda: setattr(guild, "voice_client", replacement),
    )

    result = _run(controller, lambda: controller.udisconnect("test"))

    assert result is True
    assert not old.disconnected
    assert not replacement.disconnected
    assert guild.voice_client is replacement


def test_a_disconnect_closes_the_voice_client_after_the_sound(
    controller, monkeypatch
):
    client = _announcing_disconnect(controller, monkeypatch, lambda: None)

    assert _run(controller, lambda: controller.udisconnect("test")) is True
    assert client.disconnected


def test_a_disconnect_with_no_connection_returns_false(controller):
    controller.guild.voice_client = None

    assert _run(controller, lambda: controller.udisconnect("test")) is False


async def _disconnect_with_the_write_held(controller, held_write):
    """Disconnects, releasing the write of the stop's queue only once
    the disconnect has done all it can without it. Returns whether the
    disconnect waited for it, and the disconnect's finished task."""
    await controller.ensure_playing()
    task = asyncio.ensure_future(controller.udisconnect("test"))
    await held_write.reached()
    await _settle()
    waited = not task.done()
    held_write.release()
    await asyncio.wait([task])
    return waited, task


@pytest.mark.parametrize("connected", [True, False])
def test_a_disconnect_returns_with_the_stops_queue_on_disk(
    controller, monkeypatch, tmp_path, held_write, connected
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def vanish():
        if not connected:
            controller.guild.voice_client = None

    monkeypatch.setattr(controller.panel, "playback_ended", vanish)

    async def scenario():
        waited, task = await _disconnect_with_the_write_held(
            controller, held_write
        )
        return waited, task.result(), _backup(controller, tmp_path)

    assert _run(controller, scenario) == (
        True,
        connected,
        ["first", "second"],
    )


def test_a_disconnect_that_raises_leaves_the_stops_queue_on_disk(
    controller, monkeypatch, tmp_path, held_write
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def failing_disconnect(*, force=False):
        raise RuntimeError("disconnect failed")

    controller.guild.voice_client.disconnect = failing_disconnect

    async def scenario():
        waited, task = await _disconnect_with_the_write_held(
            controller, held_write
        )
        return waited, str(task.exception()), _backup(controller, tmp_path)

    assert _run(controller, scenario) == (
        True,
        "disconnect failed",
        ["first", "second"],
    )


def test_two_concurrent_disconnects_both_succeed(controller, monkeypatch):
    _quick_goodbye(monkeypatch)
    guild = controller.guild
    client = guild.voice_client = _UnregisteringVoiceClient(guild)

    async def scenario():
        both = asyncio.gather(
            controller.udisconnect("one"), controller.udisconnect("two")
        )
        await _settle()  # both are inside the announcement
        client.playing = False
        return await both

    assert _run(controller, scenario) == [True, True]
    assert guild.voice_client is None


def test_dispose_cancels_tasks_and_timer_when_the_disconnect_raises(
    controller,
):
    async def failing_disconnect(*, force=False):
        raise RuntimeError("disconnect failed")

    controller.guild.voice_client.disconnect = failing_disconnect

    async def scenario():
        await controller.timer.start()
        timer_task = controller.timer._task
        pending = []
        controller.add_task(sleep_forever(pending))
        await _settle()
        (pending_task,) = pending
        with pytest.raises(RuntimeError):
            await controller.dispose()
        await _settle()
        # read before the loop's own shutdown cancels what is left
        return timer_task.cancelled(), pending_task.cancelled()

    assert _run(controller, scenario) == (True, True)


# -- a backup write that fails, and a backup that cannot be read -----------


def test_a_track_end_starts_the_next_song_when_the_backup_write_fails(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")
    fail_backup_writes(monkeypatch)

    _run(controller, lambda: _end_first_track_on_audio_thread(controller))

    assert _played(controller) == ["first", "second"]
    assert _titles(controller) == ["second", "third"]
    assert not controller.is_idle()


def test_stop_empties_the_queue_when_the_backup_write_fails(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    fail_backup_writes(monkeypatch)

    async def scenario():
        await controller.ensure_playing()
        controller.stop()

    _run(controller, scenario)

    assert controller.guild.voice_client.stopped == 1
    assert _titles(controller) == []


def test_a_disconnect_goes_through_when_the_backup_write_fails(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    fail_backup_writes(monkeypatch)

    reported = []

    async def scenario():
        await controller.ensure_playing()
        reported.append(await controller.udisconnect("d!disconnect"))

    _run(controller, scenario)

    assert reported == [True]
    assert controller.guild.voice_client.disconnected is True
    assert controller.guild.voice_client.stopped == 1
    assert _titles(controller) == []


def test_pause_and_resume_write_no_backup(controller, tmp_path):
    _queue(controller, "current")
    results = []

    async def scenario():
        client = controller.guild.voice_client
        client.playing = True
        results.append(controller.pause())
        results.append((client.is_paused(), client.is_playing()))
        results.append(controller.pause())
        results.append((client.is_paused(), client.is_playing()))

    _run(controller, scenario)

    assert results == [
        PauseState.PAUSED,
        (True, False),
        PauseState.RESUMED,
        (False, True),
    ]
    assert not _backup_path(controller, tmp_path).exists()


def test_an_enqueue_works_when_the_backup_write_fails(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "current")
    songs = _songs(controller, "a")
    fail_backup_writes(monkeypatch)

    async def scenario():
        await controller.enqueue(songs)

    _run(controller, scenario)

    assert _titles(controller) == ["current", "a"]


def test_back_starts_the_previous_song_when_the_backup_write_fails(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    fail_backup_writes(monkeypatch)
    results = []

    async def scenario(c):
        c.skip()
        await _settle()
        results.append(c.prev_song())

    _run_playing(controller, scenario)

    assert results == [True]
    assert _titles(controller)[0] == "first"
    assert not controller.is_idle()


def test_an_os_error_write_failure_logs_the_guild_and_no_traceback(
    controller, monkeypatch, capsys
):
    _queue(controller, "first")
    fail_backup_writes(monkeypatch)

    _save_backup(controller)

    err = capsys.readouterr().err
    assert f"({controller.guild.id})" in err
    assert "disk full" in err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1


def test_restore_of_an_unreadable_backup_changes_nothing(
    controller, tmp_path, capsys
):
    content = b"not json"
    _queue(controller, "keep")
    _backup_path(controller, tmp_path).write_bytes(content)

    async def scenario():
        return controller.load_backup()

    ac = sys.modules[type(controller).__module__]
    assert _run(controller, scenario) is ac.RestoreResult.BACKUP_UNREADABLE
    assert _titles(controller) == ["keep"]
    assert controller.guild.voice_client.played == []
    assert _backup_path(controller, tmp_path).read_bytes() == content
    err = capsys.readouterr().err
    assert "Queue backup unreadable in guild" in err
    assert f"({controller.guild.id})" in err
    assert "Error(" in err


def _failing_preloads(stub_loader, *titles, when=lambda song: True):
    """Makes the preload of every song titled in `titles` fail, when
    `when(song)` holds."""
    original = stub_loader.preload

    async def preload(song):
        result = await original(song)
        if song.title in titles and when(song):
            return stub_loader.Preload.FAILED
        return result

    stub_loader.preload = preload


def _preload_counts(stub_loader):
    counts = {}
    for title in _preloaded(stub_loader):
        counts[title] = counts.get(title, 0) + 1
    return counts


def _loop_all(controller):
    controller.playlist.loop = LoopMode.ALL


def _play_history(controller):
    return [s.title for s in controller.playlist.playhistory]


def _queue_history_and_backup(controller, tmp_path):
    return (
        _titles(controller),
        _play_history(controller),
        _backup_path(controller, tmp_path).read_bytes(),
    )


async def _goodbye_snapshot(controller, tmp_path):
    await controller.backup.flush()
    return (
        _queue_history_and_backup(controller, tmp_path),
        len(controller.guild.voice_client.played),
    )


def test_loop_all_every_preload_failing_drains_to_idle(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "a", "b", "c")
    _loop_all(controller)
    _failing_preloads(stub_loader, "a", "b", "c")

    _run(controller, lambda: _start_playing(controller))

    assert _skipped(controller) == ["a", "b", "c"]
    assert _titles(controller) == []
    assert controller.timer._task is not None
    assert _played(controller) == []
    assert _preload_counts(stub_loader) == {"a": 1, "b": 1, "c": 1}
    assert _backup(controller, tmp_path) == []
    assert _play_history(controller) == []


def test_loop_all_song_without_a_url_is_reported_once_and_removed(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    controller.playlist.add(_without_url(controller, "no url"))
    _loop_all(controller)

    _run(controller, lambda: _start_playing(controller))

    assert _skipped(controller) == ["no url"]
    assert _titles(controller) == []
    assert controller.timer._task is not None
    assert _played(controller) == []
    assert _preload_counts(stub_loader) == {"no url": 1}
    assert _backup(controller, tmp_path) == []
    assert _play_history(controller) == []


def _failing_at_the_head(controller, stub_loader, *titles):
    """Makes the preload of a song titled in `titles` fail only while
    it is the queue head, so the preload sweep behind the head leaves
    it for the failed-track path."""

    def at_the_head(song):
        queue = controller.playlist.playque
        return bool(queue) and queue[0] is song

    _failing_preloads(stub_loader, *titles, when=at_the_head)


def test_loop_all_mixed_queue_drops_failing_songs_and_keeps_the_rest(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "bad", "good", "worse", "fine")
    _loop_all(controller)
    _failing_at_the_head(controller, stub_loader, "bad", "worse")

    async def next_round():
        controller.playback.skip()
        await _settle()
        controller.guild.voice_client.playing = False
        await _settle()

    async def scenario():
        await _start_playing(controller)
        assert _played(controller) == ["good"]
        # "worse" rotates to the head and fails there; "fine" follows
        await next_round()
        assert _played(controller) == ["good", "fine"]
        await next_round()

    _run(controller, scenario)

    assert _skipped(controller) == ["bad", "worse"]
    assert sorted(_titles(controller)) == ["fine", "good"]
    assert _play_history(controller) == []


class _HookedPanel(RecordingPanel):
    """A recording panel whose failure notice runs `on_notice(song)`
    after recording it; a raising hook stands for a failed send, which
    a real panel logs and swallows."""

    on_notice = None

    async def report_skipped(self, song):
        await super().report_skipped(song)
        if self.on_notice is not None:
            try:
                await self.on_notice(song)
            except Exception:
                pass


@pytest.fixture
def hooked_controller(tmp_path):
    with controller_seam(tmp_path, lambda guild, get: _HookedPanel()) as (
        built
    ):
        yield built


def test_a_start_overtaken_after_its_report_drops_and_starts_nothing(
    hooked_controller, monkeypatch
):
    controller, stub_loader = hooked_controller
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "broken", "next")
    _failing_preloads(stub_loader, "broken")

    voice = controller.guild.voice_client

    async def disconnect_during_notice(song):
        controller.guild.voice_client = None

    controller.panel.on_notice = disconnect_during_notice

    _run(controller, lambda: _start_playing(controller))

    assert _skipped(controller) == ["broken"]
    assert _titles(controller) == ["broken", "next"]
    assert voice.played == []


# --- a track that ends on its own having produced no audio ------------


def _silent_voice(controller):
    controller.guild.voice_client.produces_nothing = True


@pytest.mark.parametrize("mode", list(LoopMode))
def test_a_track_ending_on_its_own_with_no_audio_is_a_failed_track(
    controller, stub_loader, monkeypatch, tmp_path, mode
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "dead", "next")
    controller.playlist.loop = mode
    _silent_voice(controller)

    _run(controller, lambda: _end_first_track_on_audio_thread(controller))

    assert _skipped(controller) == ["dead"]
    assert _titles(controller) == ["next"]
    assert _played(controller) == ["dead", "next"]
    assert _preload_counts(stub_loader)["dead"] == 1
    assert _backup(controller, tmp_path) == ["next"]
    assert _play_history(controller) == []
    assert "dead" in _track_names(controller)


def test_a_lone_track_ending_with_no_audio_under_loop_single_idles(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "dead")
    controller.playlist.loop = LoopMode.SINGLE
    _silent_voice(controller)

    _run(controller, lambda: _end_first_track_on_audio_thread(controller))

    assert _skipped(controller) == ["dead"]
    assert _titles(controller) == []
    assert _played(controller) == ["dead"]
    assert controller.timer._task is not None


def test_a_lone_track_failing_with_no_audio_leaves_the_controller_idle(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "dead")
    _silent_voice(controller)

    async def scenario():
        await _end_first_track_on_audio_thread(controller)
        assert controller.is_idle()
        assert controller.timer._task is not None
        controller.guild.voice_client.produces_nothing = False
        await controller.enqueue(_songs(controller, "later"))

    _run(controller, scenario)

    assert _played(controller) == ["dead", "later"]


async def _end_with_notice_in_flight(controller, command):
    """Ends the silent head on its own with the failure notice held,
    runs `command(controller)`, then lets the notice finish."""
    gate = asyncio.Event()

    async def held_notice(song):
        await gate.wait()

    controller.panel.on_notice = held_notice
    after = await _start_and_end_first_track(controller)
    await _fire_without_raising(after)
    assert _skipped(controller) == ["first"]
    await command(controller)
    gate.set()
    await _settle()


async def _cmd_stop(controller):
    controller.stop()


async def _cmd_skip(controller):
    controller.skip()


async def _cmd_back(controller):
    controller.prev_song()


async def _cmd_newer_start(controller):
    await controller.play_song(controller.playlist[1])


async def _cmd_disconnect(controller):
    controller.guild.voice_client = None


@pytest.mark.parametrize(
    "command, played, titles",
    [
        (_cmd_stop, ["first"], []),
        (_cmd_skip, ["first", "second"], ["second"]),
        (_cmd_back, ["first", "old"], ["old", "first", "second"]),
        (_cmd_newer_start, ["first", "second"], ["first", "second"]),
    ],
)
def test_a_command_overtakes_a_failure_notice_in_flight(
    hooked_controller, monkeypatch, command, played, titles
):
    controller, _ = hooked_controller
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    _silent_voice(controller)
    _old_track(controller)

    _run(controller, lambda: _end_with_notice_in_flight(controller, command))

    assert _played(controller) == played
    assert _titles(controller) == titles


def test_a_disconnect_overtaking_a_failure_notice_keeps_backup_no_idle(
    hooked_controller, monkeypatch, tmp_path
):
    controller, _ = hooked_controller
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    _silent_voice(controller)

    async def scenario():
        controller.bot.loop = asyncio.get_running_loop()
        await controller.ensure_playing()
        _save_backup(controller)
        await _end_with_notice_in_flight(controller, _cmd_disconnect)

    _run(controller, scenario)

    assert _titles(controller) == ["first", "second"]
    assert _backup(controller, tmp_path) == ["first", "second"]
    assert controller.timer._task is None


def _no_audio_user_command(controller, monkeypatch, command, mode):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    controller.playlist.loop = mode
    _silent_voice(controller)
    _old_track(controller)

    async def scenario(c):
        await command(c)
        await _settle()

    _run_playing(controller, scenario)

    # no track was reported as failed
    assert controller.panel.skipped == []


@pytest.mark.parametrize(
    "mode, played, titles",
    [
        (LoopMode.OFF, [], []),
        (LoopMode.SINGLE, [], []),
        (LoopMode.ALL, [], []),
    ],
)
def test_a_stop_on_a_track_with_no_audio_is_not_a_failure(
    controller, monkeypatch, mode, played, titles
):
    _no_audio_user_command(controller, monkeypatch, _cmd_stop, mode)

    assert _played(controller)[1:] == played
    assert _titles(controller) == titles


# a skip follows the loop mode's normal advance: rotation under ALL, the
# song into the play history otherwise
@pytest.mark.parametrize(
    "mode, played, titles, history",
    [
        (LoopMode.OFF, ["second"], ["second"], ["old", "first"]),
        (LoopMode.SINGLE, ["second"], ["second"], ["old", "first"]),
        (LoopMode.ALL, ["second"], ["second", "first"], ["old"]),
    ],
)
def test_a_skip_on_a_track_with_no_audio_is_not_a_failure(
    controller, monkeypatch, mode, played, titles, history
):
    _no_audio_user_command(controller, monkeypatch, _cmd_skip, mode)

    assert _played(controller)[1:] == played
    assert _titles(controller) == titles
    assert _play_history(controller) == history


# the queue's real step-back: history under OFF/SINGLE, rotation under ALL
@pytest.mark.parametrize(
    "mode, played",
    [
        (LoopMode.OFF, ["old"]),
        (LoopMode.SINGLE, ["old"]),
        (LoopMode.ALL, ["second"]),
    ],
)
def test_a_step_back_on_a_track_with_no_audio_is_not_a_failure(
    controller, monkeypatch, mode, played
):
    _no_audio_user_command(controller, monkeypatch, _cmd_back, mode)

    assert _played(controller)[1:] == played
    # loose on purpose (deviation, #1012)
    assert "first" in _titles(controller)


@pytest.mark.parametrize(
    "mode, played",
    [
        (LoopMode.OFF, ["first", "second"]),
        (LoopMode.SINGLE, ["first", "first"]),
    ],
)
def test_a_track_with_audio_then_an_error_advances_as_finished(
    controller, stub_loader, monkeypatch, mode, played
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    controller.playlist.loop = mode

    _run(
        controller,
        lambda: _end_first_track_on_audio_thread(
            controller, RuntimeError("boom")
        ),
    )

    assert _played(controller) == played
    assert controller.panel.skipped == []


# --- the gap between a track's own end and its track-end hop ----------


def test_an_enqueue_in_the_gap_is_queued_and_the_hop_moves_on_once(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        outcome = await controller.enqueue(_songs(controller, "added"))
        await _settle()
        assert (outcome.kind, outcome.position) == (OutcomeKind.QUEUED, 3)
        assert _played(controller) == ["first"]
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _played(controller) == ["first", "second"]
    assert _titles(controller) == ["second", "added"]
    assert _track_names(controller) == ["first", "second"]
    assert _play_history(controller) == ["first"]
    assert _announced(controller) == ["first", "second"]


def test_a_play_next_in_the_gap_is_what_the_hop_starts(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        outcome = await controller.enqueue_next(_song(controller, "added"))
        await _settle()
        assert (outcome.kind, outcome.position) == (OutcomeKind.QUEUED, 2)
        assert _titles(controller) == ["first", "added", "second"]
        assert _played(controller) == ["first"]
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _played(controller) == ["first", "added"]
    assert _titles(controller) == ["added", "second"]


@pytest.mark.parametrize("silent, skipped", [(False, []), (True, ["only"])])
def test_an_enqueue_in_the_gap_after_the_last_track_plays_next(
    controller, monkeypatch, silent, skipped
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")
    controller.guild.voice_client.produces_nothing = silent

    async def scenario():
        after = await _start_and_end_first_track(controller)
        outcome = await controller.enqueue(_songs(controller, "added"))
        assert (outcome.kind, outcome.position) == (OutcomeKind.QUEUED, 2)
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _skipped(controller) == skipped
    assert _played(controller) == ["only", "added"]
    assert _titles(controller) == ["added"]


def test_the_last_track_ending_is_idle_only_after_its_hop(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        assert not controller.is_idle()
        await _fire_without_raising(after)
        assert controller.is_idle()
        return await controller.enqueue(_songs(controller, "later"))

    assert _run(controller, scenario).kind is OutcomeKind.STARTED
    assert _played(controller) == ["only", "later"]


def test_the_gap_reads_neither_idle_nor_active(controller, monkeypatch):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        await _start_and_end_first_track(controller)

    _run(controller, scenario)

    assert not controller.is_idle()
    assert not controller.is_active()
    assert controller.panel_snapshot() == PanelSnapshot.inactive()


def test_a_library_pick_in_the_gap_is_queued_whole_behind_the_track(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    picked = ["a", "b", "c"]
    batch = _local_batch(controller, stub_loader, monkeypatch, picked, picked)

    async def scenario():
        after = await _start_and_end_first_track(controller)
        outcome = await controller.process_local_tracks(batch, "test")
        await _settle()
        assert (outcome.kind, outcome.count) == (OutcomeKind.LIBRARY_PICK, 3)
        assert _played(controller) == ["first"]
        assert _titles(controller) == ["first", "second", "a", "b", "c"]
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _played(controller) == ["first", "second"]
    assert _titles(controller) == ["second", "a", "b", "c"]


def test_an_enqueue_in_the_gap_under_loop_single_repeats_the_track_once(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")
    controller.playlist.loop = LoopMode.SINGLE

    async def scenario():
        after = await _start_and_end_first_track(controller)
        await controller.enqueue(_songs(controller, "added"))
        await _settle()
        assert _played(controller) == ["first"]
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _played(controller) == ["first", "first"]
    assert _titles(controller) == ["first", "added"]
    assert _track_names(controller) == ["first", "first"]


@pytest.mark.parametrize(
    "command, queued, played",
    [
        (_cmd_stop, ["first", "second"], ["first", "added"]),
        (_cmd_skip, ["only"], ["only", "added"]),
    ],
)
def test_a_command_emptying_the_queue_in_the_gap_lets_a_request_start(
    controller, monkeypatch, command, queued, played
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, *queued)

    async def scenario():
        after = await _start_and_end_first_track(controller)
        await command(controller)
        outcome = await controller.enqueue(_songs(controller, "added"))
        await _fire_without_raising(after)
        return outcome

    assert _run(controller, scenario).kind is OutcomeKind.STARTED
    assert _played(controller) == played
    assert _titles(controller) == ["added"]
    assert controller.is_active()


def test_a_stop_in_the_gap_of_a_silent_track_is_not_a_failure(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "dead", "next")
    _silent_voice(controller)
    backup = _backup_path(controller, tmp_path)

    async def scenario():
        after = await _start_and_end_first_track(controller)
        controller.stop()
        await controller.backup.flush()
        snapshot = backup.read_bytes()
        assert controller.timer._task is None
        await _fire_without_raising(after)
        return snapshot

    snapshot = _run(controller, scenario)

    assert _skipped(controller) == []
    assert backup.read_bytes() == snapshot
    assert _backup(controller, tmp_path) == ["dead", "next"]
    assert controller.timer._task is not None


def test_a_disconnect_in_the_gap_of_a_silent_track_is_not_a_failure(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "dead", "next")
    _silent_voice(controller)

    async def scenario():
        after = await _start_and_end_first_track(controller)
        disconnects = _idle_timer_that_fires_at_once(controller, monkeypatch)
        _during_disconnect(
            controller,
            lambda: after(None),
            yields=3,  # the hop and the task it schedules run first
        )
        await controller.udisconnect("test")
        await _settle()
        return disconnects

    # a timer started by the hop would disconnect a second time
    assert len(_run(controller, scenario)) == 1
    assert _skipped(controller) == []
    assert _backup(controller, tmp_path) == ["dead", "next"]


def test_a_skip_in_the_gap_is_not_left_ending_when_the_next_start_fails(
    controller, stub_loader, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "broken")
    _failing_preloads(stub_loader, "broken")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        controller.skip()
        await _fire_without_raising(after)
        assert _skipped(controller) == ["broken"]
        return await controller.enqueue(_songs(controller, "later"))

    assert _run(controller, scenario).kind is OutcomeKind.STARTED
    assert _played(controller) == ["first", "later"]


def test_a_late_hop_releases_nothing_of_the_track_a_skip_started(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second", "third")

    async def scenario():
        first_after = await _start_and_end_first_track(controller)
        controller.skip()
        await _settle()
        second_after = _end_track(controller.guild.voice_client)
        await _fire_without_raising(first_after)
        assert _titles(controller) == ["second", "third"]
        outcome = await controller.enqueue(_songs(controller, "added"))
        await _settle()
        assert outcome.kind is OutcomeKind.QUEUED
        assert _played(controller) == ["first", "second"]
        await _fire_without_raising(second_after)

    _run(controller, scenario)

    assert _played(controller) == ["first", "second", "third"]
    assert _titles(controller) == ["third", "added"]


@pytest.mark.parametrize("silent, skipped", [(False, []), (True, ["only"])])
def test_a_skip_in_the_gap_after_the_last_track_leaves_it_idle(
    controller, monkeypatch, silent, skipped
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "only")
    controller.guild.voice_client.produces_nothing = silent

    async def scenario():
        after = await _start_and_end_first_track(controller)
        controller.skip()
        assert controller.is_idle()
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert controller.is_idle()
    assert _titles(controller) == []
    assert _track_names(controller) == ["only"]
    assert _play_history(controller) == ["only"]
    assert _skipped(controller) == skipped
    assert controller.timer._task is not None


def test_a_step_back_in_the_gap_plays_the_previous_track_once(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    _old_track(controller)

    async def scenario():
        after = await _start_and_end_first_track(controller)
        controller.prev_song()
        await _settle()
        await _fire_without_raising(after)

    _run(controller, scenario)

    assert _played(controller) == ["first", "old"]
    assert _titles(controller) == ["old", "first", "second"]
    assert controller.is_active()


def test_a_replaced_voice_client_in_the_gap_starts_the_head_anew(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        after = await _start_and_end_first_track(controller)
        _fresh_voice_client(controller)
        await controller.ensure_playing()
        await _fire_without_raising(after)

    _run(controller, scenario)

    # what the new client played
    assert _played(controller) == ["first"]
    assert _titles(controller) == ["first", "second"]


def test_a_voice_client_gone_in_the_gap_leaves_the_queue_as_it_is(
    controller, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first", "second")
    old = controller.guild.voice_client

    async def scenario():
        after = await _start_and_end_first_track(controller)
        _save_backup(controller)
        await controller.backup.flush()
        before = _queue_history_and_backup(controller, tmp_path)
        controller.guild.voice_client = None
        assert controller.is_idle()
        await _fire_without_raising(after)
        return before

    before = _run(controller, scenario)

    assert _queue_history_and_backup(controller, tmp_path) == before
    assert _track_names(controller) == ["first"]
    assert len(old.played) == 1


def test_a_volume_change_reaches_the_wrapped_source(controller, monkeypatch):
    import discord

    _fake_ffmpeg(monkeypatch)
    _queue(controller, "first")
    built = []

    class RecordingTransformer(discord.PCMVolumeTransformer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(discord, "PCMVolumeTransformer", RecordingTransformer)

    async def scenario(c):
        c.set_volume(25)

    _run_playing(controller, scenario)

    given = controller.guild.voice_client.source
    assert given.volume == 0.25
    assert len(built) == 1
    assert built[0].volume == 0.25


# -- requests while the bot is disconnecting --------------------------------


def _quick_goodbye(monkeypatch, announce=True):
    """Sets ANNOUNCE_DISCONNECT, and makes the goodbye's polling sleep
    yield only once, so the sound stays "playing" until a test ends it."""
    from config import config

    _fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(config, "ANNOUNCE_DISCONNECT", announce)
    real_sleep = asyncio.sleep

    async def quick_sleep(delay, *args):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", quick_sleep)


async def _hold_goodbye(controller):
    """Plays "first" and "second", then starts a disconnect that stops
    inside the goodbye sound. Returns the disconnect task."""
    await _start_playing(controller)
    _save_backup(controller)
    task = asyncio.ensure_future(controller.udisconnect("test"))
    await _settle()
    return task


async def _end_goodbye(controller, task):
    controller.guild.voice_client.playing = False
    await task
    await _settle()


def test_requests_during_the_goodbye_are_refused_and_place_nothing(
    controller, stub_loader, monkeypatch, tmp_path
):
    ac = sys.modules[type(controller).__module__]
    _quick_goodbye(monkeypatch)
    _queue(controller, "first", "second")
    batch = _local_batch(controller, stub_loader, monkeypatch, "a", "a")
    extra = _songs(controller, "x", "y", "z")

    async def scenario():
        task = await _hold_goodbye(controller)
        before = await _goodbye_snapshot(controller, tmp_path)
        results = [
            (await controller.enqueue(extra[:1])).kind,
            (await controller.enqueue_next(extra[1])).kind,
            (await controller.process_local_tracks(batch, "test")).kind,
            controller.load_backup(),
        ]
        after = await _goodbye_snapshot(controller, tmp_path)
        await _end_goodbye(controller, task)
        return results, before, after

    results, before, after = _run(controller, scenario)

    refused = ac.OutcomeKind.REFUSED_DISCONNECTING
    assert results == [
        refused,
        refused,
        refused,
        ac.RestoreResult.REFUSED_WHILE_DISCONNECTING,
    ]
    (titles, _, _), _ = before
    assert titles == []
    assert after == before


def test_prev_during_the_goodbye_is_refused_and_changes_nothing(
    controller, monkeypatch, tmp_path
):
    _quick_goodbye(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        task = await _hold_goodbye(controller)
        _old_track(controller)
        before = await _goodbye_snapshot(controller, tmp_path)
        result = controller.prev_song()
        await _settle()
        after = await _goodbye_snapshot(controller, tmp_path)
        await _end_goodbye(controller, task)
        return result, before, after

    result, before, after = _run(controller, scenario)

    assert result is False
    assert after == before


def test_prev_out_of_voice_is_refused_and_changes_nothing(
    controller, tmp_path
):
    _queue(controller, "first")
    _save_backup(controller)
    _old_track(controller)
    controller.guild.voice_client = None

    before = _queue_history_and_backup(controller, tmp_path)

    async def scenario():
        return controller.prev_song()

    result = _run(controller, scenario)

    assert result is False
    assert _queue_history_and_backup(controller, tmp_path) == before


def test_a_request_after_the_goodbye_starts_on_a_reconnected_client(
    controller, monkeypatch
):
    _quick_goodbye(monkeypatch)
    _queue(controller, "first", "second")

    async def scenario():
        task = await _hold_goodbye(controller)
        await _end_goodbye(controller, task)
        client = controller.guild.voice_client = PlaybackVoiceClient()
        outcome = await controller.enqueue(_songs(controller, "fresh"))
        await _settle()
        return outcome, client

    outcome, client = _run(controller, scenario)

    assert outcome.kind.value == "started"
    assert len(client.played) == 1


def test_a_request_after_a_disconnect_that_raised_is_not_refused(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)

    async def failing_disconnect(*, force=False):
        raise RuntimeError("disconnect failed")

    controller.guild.voice_client.disconnect = failing_disconnect

    async def scenario():
        with pytest.raises(RuntimeError):
            await controller.udisconnect("test")
        return await controller.enqueue(_songs(controller, "fresh"))

    assert _run(controller, scenario).kind.value != "refused_disconnecting"


def test_a_request_inside_the_voice_disconnect_is_refused_without_the_sound(
    controller, monkeypatch
):
    _quick_goodbye(monkeypatch, announce=False)
    seen = []

    async def scenario():
        async def during():
            seen.append(await controller.enqueue(_songs(controller, "x")))

        original = controller.guild.voice_client.disconnect

        async def disconnect(*, force=False):
            await during()
            await original(force=force)

        controller.guild.voice_client.disconnect = disconnect
        await controller.udisconnect("test")

    _run(controller, scenario)

    assert [o.kind.value for o in seen] == ["refused_disconnecting"]
    assert _titles(controller) == []


def _library_pick_in_the_goodbye(
    controller, stub_loader, monkeypatch, titles, gated_call
):
    """Picks the library tracks `titles` while a goodbye begins, holding
    the load call at 0-based index `gated_call` until the goodbye has
    started. Returns (outcome, handed, after)."""
    _quick_goodbye(monkeypatch)
    songs = {f"/music/{s.title}.mp3": s for s in _songs(controller, *titles)}
    gate = asyncio.Event()
    calls = []

    async def load_local_songs(uris):
        calls.append(uris)
        if len(calls) == gated_call + 1:
            await gate.wait()
        return [songs.get(u) for u in uris]

    monkeypatch.setattr(stub_loader, "load_local_songs", load_local_songs)
    batch = [LocalTrack(f"/music/{t}.mp3", f"Name {t}") for t in titles]

    async def scenario():
        controller.bot.loop = asyncio.get_running_loop()
        pick = asyncio.ensure_future(
            controller.process_local_tracks(batch, "test")
        )
        await _settle()
        client = controller.guild.voice_client
        teardown = asyncio.ensure_future(controller.udisconnect("test"))
        await _settle()
        handed = len(client.played)
        gate.set()
        outcome = await pick
        await _end_goodbye(controller, teardown)
        return outcome, handed, len(client.played)

    return _run(controller, scenario)


def test_a_library_pick_whose_load_lands_in_the_goodbye_places_no_tail(
    controller, stub_loader, monkeypatch, tmp_path
):
    outcome, handed, after = _library_pick_in_the_goodbye(
        controller, stub_loader, monkeypatch, "abc", gated_call=1
    )

    assert outcome.kind.value == "refused_disconnecting"
    assert _titles(controller) == []
    # "a" and the goodbye sound only
    assert (handed, after) == (2, 2)
    assert _backup(controller, tmp_path) == ["a"]


def test_restore_started_during_the_goodbye_is_refused_and_plays_nothing(
    controller, monkeypatch, tmp_path
):
    _quick_goodbye(monkeypatch)
    _queue(controller, "first", "second")
    ac = sys.modules[type(controller).__module__]

    async def scenario():
        controller.bot.loop = asyncio.get_running_loop()
        _save_backup(controller)
        loaded = controller.load_backup()
        task = asyncio.ensure_future(controller.udisconnect("test"))
        await _settle()
        await controller.backup.flush()
        client = controller.guild.voice_client
        backup = _backup_path(controller, tmp_path).read_bytes()
        handed = len(client.played)
        restored = await controller.start_restored()
        await controller.backup.flush()
        state = (
            len(client.played),
            _backup_path(controller, tmp_path).read_bytes(),
        )
        await _end_goodbye(controller, task)
        return loaded, restored, state, (handed, backup)

    loaded, restored, state, expected = _run(controller, scenario)

    assert loaded == ac.RestoreResult.READY
    assert restored == ac.RestoreResult.REFUSED_WHILE_DISCONNECTING
    assert state == expected


def test_a_library_pick_whose_first_track_load_lands_in_the_goodbye_is_refused(
    controller, stub_loader, monkeypatch
):
    outcome, handed, after = _library_pick_in_the_goodbye(
        controller, stub_loader, monkeypatch, "ab", gated_call=0
    )

    assert outcome.kind.value == "refused_disconnecting"
    assert _titles(controller) == []
    assert after == handed
