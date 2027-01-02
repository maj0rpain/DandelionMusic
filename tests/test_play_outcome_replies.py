"""The replies of d!play, d!playnext, search picks and d!playlist load
are exactly what `render` returns for the controller's outcome."""

import pytest

from config import config
from musicbot.message_link import CheckedTrack
from musicbot import playlists
from musicbot.commands.music import Music
from musicbot.outcome import EnqueueOutcome, OutcomeKind, render
from controller_helpers import (
    ProcessController,
    _fake_ffmpeg,
    _run,
    command_ctx,
)
from discord_fakes import shared_cog
from helpers import plain_song, run

OUTCOMES = [
    EnqueueOutcome(OutcomeKind.STARTED, song=plain_song()),
    EnqueueOutcome(OutcomeKind.QUEUED, song=plain_song(), position=3),
    EnqueueOutcome(OutcomeKind.START_FAILED, song=plain_song()),
]


@pytest.mark.parametrize("announce", [True, False])
@pytest.mark.parametrize("outcome", OUTCOMES, ids=lambda o: o.kind.name)
def test_play_sends_exactly_what_render_returns(outcome, announce):
    """d!playnext reaches this same `_play_song` reply path, and the reply
    depends only on the returned outcome. Where playnext places the song
    is tested against a real controller in test_playnext.py and
    test_enqueue_outcome.py."""
    ctx, sent = command_ctx(
        ProcessController(outcome), announce_songs=announce
    )

    run(shared_cog(Music)._play_song(ctx, CheckedTrack("t")))

    expected = render(outcome, announce)
    assert sent == ([] if expected is None else [expected.embed.title])


def test_loading_a_one_entry_saved_playlist_replies_queued_playlist(
    controller, monkeypatch
):
    _fake_ffmpeg(monkeypatch)
    ref = playlists.PlaylistRef("1", "mix")
    contents = playlists.PlaylistContents(
        ref,
        [playlists.PlaylistEntry("https://example.invalid/a", "a")],
    )

    async def get(*args):
        return contents

    monkeypatch.setattr(playlists, "get", get)
    ctx, sent = command_ctx(controller)

    _run(
        controller,
        lambda: Music._playlist_load.callback(shared_cog(Music), ctx, "mix"),
    )

    assert sent == [config.SONGINFO_PLAYLIST_QUEUED]
