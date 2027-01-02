"""What the user is told when a saved-playlist command fails.

The `d!playlist` subcommands are driven on a fake context with the
`playlists` operation faked to raise, so no database or Discord is
involved.
"""

import types

import pytest

from config import config
from musicbot import playlists
from musicbot.commands import music
from musicbot.commands.music import Music
from musicbot.song import LoadResult
from controller_helpers import command_ctx, shown_playlist_pages
from discord_fakes import shared_cog
from helpers import imported_names, plain_song, run


def _fail_with(error):
    async def operation(*a):
        raise error

    return operation


def _run_playlist_command(monkeypatch, command, function, error, *args):
    async def load_song(track):
        return LoadResult.of_song(plain_song())

    monkeypatch.setattr(music.loader, "load_song", load_song)
    monkeypatch.setattr(playlists, function, _fail_with(error))
    ctx, sent = command_ctx()
    run(command.callback(shared_cog(Music), ctx, *args))
    return sent


@pytest.mark.parametrize(
    "command, function, args",
    [
        (Music._playlist_remove, "delete", ("p",)),
        (Music._playlist_remove_song, "remove_song", ("p", 1)),
        (Music._playlist_move_song, "move_song", ("p", 1, 2)),
        (Music._playlist_add_song, "add_songs", ("p", "t")),
        (Music._playlist_load, "get", ("p",)),
        (Music._playlist_show, "get", ("p",)),
    ],
    ids=["remove", "remove_song", "move_song", "add_song", "load", "show"],
)
def test_playlist_commands_on_a_missing_playlist_reply_not_found(
    monkeypatch, command, function, args
):
    sent = _run_playlist_command(
        monkeypatch, command, function, playlists.PlaylistNotFound(), *args
    )

    assert sent == [config.PLAYLIST_NOT_FOUND]


@pytest.mark.parametrize(
    "command, function, args",
    [
        (Music._playlist_remove_song, "remove_song", ("p", 9)),
        (Music._playlist_move_song, "move_song", ("p", 1, 9)),
    ],
    ids=["remove_song", "move_song"],
)
def test_playlist_commands_reject_an_out_of_range_position(
    monkeypatch, command, function, args
):
    sent = _run_playlist_command(
        monkeypatch, command, function, playlists.InvalidPosition(3), *args
    )

    assert sent == ["Invalid position. Playlist has 3 songs."]


def test_remove_song_refuses_the_only_song(monkeypatch):
    sent = _run_playlist_command(
        monkeypatch,
        Music._playlist_remove_song,
        "remove_song",
        playlists.OnlySongInPlaylist(),
        "p",
        1,
    )

    assert sent == ["Can't remove the only song from playlist."]


@pytest.mark.parametrize(
    "error, reply",
    [
        (playlists.PlaylistExists(), config.PLAYLIST_ALREADY_EXISTS),
        (
            playlists.PlaylistNameTooLong(40),
            config.PLAYLIST_NAME_TOO_LONG.format(max_length=40),
        ),
    ],
    ids=["already_exists", "name_too_long"],
)
def test_save_that_fails_replies_with_the_reason(monkeypatch, error, reply):
    monkeypatch.setattr(playlists, "save", _fail_with(error))
    controller = types.SimpleNamespace(queued_songs=lambda: (plain_song(),))
    ctx, sent = command_ctx(controller)

    run(Music._playlist_save.callback(shared_cog(Music), ctx, "p"))

    assert sent == [reply]


@pytest.mark.parametrize(
    "command, function, args",
    [
        (Music._playlist_load, "get", ("p",)),
        (Music._playlist_show, "get", ("p",)),
        (Music._playlist_remove_song, "remove_song", ("p", 1)),
        (Music._playlist_move_song, "move_song", ("p", 1, 2)),
        (Music._playlist_add_song, "add_songs", ("p", "t")),
    ],
    ids=["load", "show", "remove_song", "move_song", "add_song"],
)
def test_playlist_commands_on_an_unreadable_playlist_reply_corrupt(
    monkeypatch, command, function, args
):
    sent = _run_playlist_command(
        monkeypatch, command, function, playlists.CorruptPlaylist("p"), *args
    )

    assert sent == [config.PLAYLIST_CORRUPT]


def test_show_lists_an_untitled_entry_by_its_url(monkeypatch):
    shown = shown_playlist_pages(monkeypatch, [("u", None)])

    assert "[u](u)" in shown[0].fields[0].value


def test_show_pages_26_entries_by_25_with_the_numbering_carried_on(
    monkeypatch,
):
    async def get(session_factory, ref):
        entries = [playlists.PlaylistEntry(f"u{n}", None) for n in range(26)]
        return playlists.PlaylistContents(ref, entries)

    sent_views = []

    async def send(embed, view):
        sent_views.append(view)

    monkeypatch.setattr(playlists, "get", get)
    ctx, _ = command_ctx()
    ctx.send = send

    run(Music._playlist_show.callback(Music(None), ctx, "p"))

    (view,) = sent_views
    numbers = [[field.name for field in page.fields] for page in view.pages]
    assert numbers == [[str(n) for n in range(1, 26)], ["26"]]


@pytest.mark.parametrize("title", [None, " \t"], ids=["none", "whitespace"])
def test_show_names_an_untitled_entry_by_its_bare_url(monkeypatch, title):
    shown = shown_playlist_pages(
        monkeypatch, [("https://example.com/x", title)]
    )

    assert shown[0].fields[0].value == "[example.com/x](https://example.com/x)"


def test_show_names_a_blank_titled_unlinkable_entry_by_its_cut_bare_url(
    monkeypatch,
):
    url = "https://example.com/" + "s" * 1100

    shown = shown_playlist_pages(monkeypatch, [(url, " \t")])

    # 12 units of "example.com/" and the ellipsis leave 1011
    assert shown[0].fields[0].value == "example.com/" + "s" * 1011 + "…"


def test_the_music_cog_imports_nothing_from_the_settings_module():
    assert not {
        name
        for name in imported_names(music)
        if name == "musicbot.settings" or name.startswith("musicbot.settings.")
    }
