"""d!playnext: the track is placed in the "next" slot as it is queued,
so a command that resolves at the same moment cannot take its place.

Queue order is what the user sees in d!queue: titles by index.
"""

import asyncio

import pytest

from config import config
from musicbot.message_link import CheckedTrack
from musicbot.commands.music import Music
from musicbot.loader import SongError
from musicbot.outcome import OutcomeKind
from musicbot.song import LoadResult
from controller_helpers import (
    ProcessController,
    command_ctx,
    _backup,
    _backup_path,
    _fake_ffmpeg,
    _no_idle_timer,
    _preloaded,
    _queue,
    _settle,
    _titles,
    _run,
    _run_while_playing,
    _song,
)
from discord_fakes import shared_cog
from helpers import run


def _suspended_loads(controller, stub_loader):
    """Makes load_song wait on a per-track future the test resolves."""
    futures = {}

    async def load_song(track):
        future = asyncio.get_running_loop().create_future()
        futures[track.track] = future
        return await future

    stub_loader.load_song = load_song
    return futures


@pytest.mark.parametrize("plain_first", [True, False])
def test_interleaved_playnext_and_plain_keep_their_slots(
    controller, stub_loader, plain_first
):
    _queue(controller, "current", "a", "b")
    futures = _suspended_loads(controller, stub_loader)

    async def go():
        pn = asyncio.ensure_future(
            controller.process_song(CheckedTrack("pn"), playnext=True)
        )
        plain = asyncio.ensure_future(
            controller.process_song(CheckedTrack("plain"))
        )
        await _settle()
        order = ["plain", "pn"] if plain_first else ["pn", "plain"]
        for track in order:
            futures[track].set_result(
                LoadResult.of_song(_song(controller, track))
            )
            await _settle()
        await asyncio.gather(pn, plain)

    _run_while_playing(controller, go)

    assert _titles(controller) == ["current", "pn", "a", "b", "plain"]


def test_playnext_goes_to_index_1_and_refreshes_backup_and_preload_once(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "a", "b")
    stub_loader.results["load_song"] = LoadResult.of_song(
        _song(controller, "x")
    )

    _run_while_playing(
        controller,
        lambda: controller.process_song(CheckedTrack("x"), playnext=True),
    )

    assert _titles(controller) == ["current", "x", "a", "b"]
    assert _backup(controller, tmp_path) == ["current", "x", "a", "b"]
    assert _preloaded(stub_loader) == ["x", "a", "b"]
    assert controller.guild.voice_client.played == []


def test_playnext_on_an_empty_queue_starts_the_track(
    controller, stub_loader, monkeypatch, tmp_path
):
    _fake_ffmpeg(monkeypatch)
    stub_loader.results["load_song"] = LoadResult.of_song(
        _song(controller, "x")
    )

    _run(
        controller,
        lambda: controller.process_song(CheckedTrack("x"), playnext=True),
    )

    assert _titles(controller) == ["x"]
    played = controller.guild.voice_client.played
    assert [s.original.url for s in played] == ["https://stream.invalid/x"]
    assert _backup(controller, tmp_path) == ["x"]


def test_playnext_one_item_playlist_goes_next(controller, stub_loader):
    _queue(controller, "current", "a")
    stub_loader.results["load_song"] = LoadResult.of_song(
        _song(controller, "x")
    )

    _run_while_playing(
        controller,
        lambda: controller.process_song(CheckedTrack("x"), playnext=True),
    )

    assert _titles(controller) == ["current", "x", "a"]


def test_playnext_multi_track_playlist_is_appended(controller, stub_loader):
    _queue(controller, "current", "a")
    stub_loader.results["load_song"] = LoadResult(
        [_song(controller, "x"), _song(controller, "y")], False
    )

    result = _run_while_playing(
        controller,
        lambda: controller.process_song(CheckedTrack("x"), playnext=True),
    )

    assert _titles(controller) == ["current", "a", "x", "y"]
    assert result.kind is OutcomeKind.PLAYLIST
    assert result.count == 2


def test_unloadable_playnext_leaves_everything_alone(
    controller, stub_loader, tmp_path
):
    _queue(controller, "current", "a")

    async def load_song(track):
        raise stub_loader.SongError("nope")

    stub_loader.load_song = load_song

    async def go():
        with pytest.raises(stub_loader.SongError):
            await controller.process_song(CheckedTrack("x"), playnext=True)

    _run_while_playing(controller, go)

    assert _titles(controller) == ["current", "a"]
    assert not (_backup_path(controller, tmp_path)).exists()
    assert _preloaded(stub_loader) == []


def test_play_song_helper_keeps_playnext_slot_when_a_reply_interleaves(
    controller, stub_loader, monkeypatch
):
    _queue(controller, "current", "a")
    songs = {
        "pn": _song(controller, "pn"),
        "plain": _song(controller, "plain"),
    }

    async def load_song(track):
        return LoadResult.of_song(songs[track.track])

    stub_loader.load_song = load_song

    async def on_send(sent):
        if len(sent) == 1:
            await controller.process_song(CheckedTrack("plain"))

    ctx, _ = command_ctx(controller, on_send)

    _no_idle_timer(controller, monkeypatch)
    music = shared_cog(Music)

    async def go():
        await music._play_song(ctx, CheckedTrack("pn"), playnext=True)

    _run_while_playing(controller, go)

    assert _titles(controller) == ["current", "pn", "a", "plain"]


def test_play_replies_with_the_load_error():
    ctx, sent = command_ctx(ProcessController(SongError("nope")))

    run(shared_cog(Music)._play_song(ctx, CheckedTrack("x")))

    assert sent == ["nope"]


def test_songinfo_replies_queue_empty_when_active_with_an_empty_queue(
    controller,
):
    controller.guild.voice_client.playing = True
    ctx, sent = command_ctx(controller)

    run(Music._songinfo.callback(shared_cog(Music), ctx))

    assert sent == [config.QUEUE_EMPTY]


def test_songinfo_replies_with_the_current_songs_info_embed(controller):
    controller.guild.voice_client.playing = True
    _queue(controller, "current")
    ctx, sent = command_ctx(controller)

    run(Music._songinfo.callback(shared_cog(Music), ctx))

    assert sent == [config.SONGINFO_SONGINFO]
