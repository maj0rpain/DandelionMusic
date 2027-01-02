"""The list replies that are split by size, so that Discord never refuses
one: the Music command callbacks on the shared fake command context."""

from musicbot import playlists
from musicbot.commands.music import Music

from controller_helpers import command_ctx, shown_playlist_pages
from discord_fakes import shared_cog
from helpers import run, utf16_units


def _sent_by_playlist_list(monkeypatch, names):
    async def list_names(session_factory, guild_id):
        return names

    monkeypatch.setattr(playlists, "list_names", list_names)
    ctx, sent = command_ctx()
    run(Music._playlist_list.callback(shared_cog(Music), ctx))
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
    run(Music._history.callback(shared_cog(Music), ctx))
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


def _page_units(page):
    return utf16_units(page.title) + sum(
        utf16_units(field.name) + utf16_units(field.value)
        for field in page.fields
    )


def test_playlist_show_keeps_pages_of_long_entries_within_limits(monkeypatch):
    signed = "https://cdn.example.com/" + "s" * 900
    unlinkable = "https://cdn.example.com/" + "s" * 1100
    entries = [
        (signed, "t" * 300),
        (unlinkable, "A song"),
        (unlinkable, None),
        *[("https://example.com/x", "t" * 300)] * 30,
        *[("https://example.com/x", "short")] * 30,
    ]

    pages = shown_playlist_pages(monkeypatch, entries)

    fields = [field for page in pages for field in page.fields]
    assert all(utf16_units(field.value) <= 1024 for field in fields)
    assert all(1 <= len(page.fields) <= 25 for page in pages)
    assert all(_page_units(page) <= 6000 for page in pages)
    assert [field.name for field in fields] == [
        str(number) for number in range(1, len(entries) + 1)
    ]
    assert fields[0].value.endswith(f"…]({signed})")
    assert fields[1].value == "A song"


def test_playlist_show_pages_short_entries_25_to_a_page(monkeypatch):
    entries = [(f"https://example.com/{i}", f"Song {i}") for i in range(26)]

    pages = shown_playlist_pages(monkeypatch, entries, "mix")

    assert [page.title for page in pages] == ["mix", "mix"]
    assert [len(page.fields) for page in pages] == [25, 1]
    last = pages[1].fields[0]
    assert (last.name, last.value, last.inline) == (
        "26",
        "[Song 25](https://example.com/25)",
        False,
    )


def test_playlist_show_cuts_a_long_emoji_name_to_the_title_limit(monkeypatch):
    entries = [("https://example.com/x", "Song")] * 26

    pages = shown_playlist_pages(monkeypatch, entries, "\U0001f600" * 255)

    # 127 emoji are 254 units, and the ellipsis is one more
    assert [page.title for page in pages] == ["\U0001f600" * 127 + "…"] * 2
