"""The list replies that are split by size, so that Discord never refuses
one: the Music command callbacks on the shared fake command context."""

from musicbot import playlists
from musicbot.commands.music import Music

from controller_helpers import command_ctx
from helpers import run, utf16_units


def _sent_by_playlist_list(monkeypatch, names):
    async def list_names(session_factory, guild_id):
        return names

    monkeypatch.setattr(playlists, "list_names", list_names)
    ctx, sent = command_ctx()
    run(Music._playlist_list.callback(Music(None), ctx))
    return sent


def test_playlist_list_splits_many_long_names_over_messages(monkeypatch):
    names = [f"{i:03}".ljust(255, "x") for i in range(30)]

    sent = _sent_by_playlist_list(monkeypatch, names)

    assert len(sent) > 1
    assert all(utf16_units(message) <= 2000 for message in sent)
    assert "\n".join(sent).split("\n") == [
        "**Playlists:**",
        *(f"- {name}" for name in names),
    ]


def test_playlist_list_sends_a_few_names_as_one_message(monkeypatch):
    sent = _sent_by_playlist_list(monkeypatch, ["rock", "jazz"])

    assert sent == ["**Playlists:**\n- rock\n- jazz"]


def test_playlist_list_without_playlists_says_so(monkeypatch):
    assert _sent_by_playlist_list(monkeypatch, []) == ["No playlists."]


def _sent_by_history(controller, names):
    for name in names:
        controller.playlist.add_name(name)
    ctx, sent = command_ctx(controller)
    run(Music._history.callback(Music(None), ctx))
    return sent


def test_history_splits_long_track_names_over_messages(controller):
    names = [f"{i:02}".ljust(400, "x") for i in range(15)]

    sent = _sent_by_history(controller, names)

    assert len(sent) > 1
    assert all(utf16_units(message) <= 2000 for message in sent)
    assert "\n".join(sent).split("\n") == ["Songs Played:", *names]


def test_history_sends_a_few_names_as_one_message(controller):
    sent = _sent_by_history(controller, ["first", "second"])

    assert sent == ["Songs Played:\nfirst\nsecond"]
