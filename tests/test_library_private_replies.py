"""The Library cog's command replies, driven through the command
callbacks on a fake context: replies a slash caller gets ephemerally and
a prefix caller gets plainly, the empty-library and refresh replies, the
index a command hands its view, and the bare `d!library` reply."""

from types import SimpleNamespace

import discord
import pytest

from config import config
from musicbot.commands import library as lc
from discord_fakes import RecordingCtx, command_of, shared_cog
from helpers import run
from library_fakes import library_index, library_song


def make_ctx(slash):
    sent = []

    async def send(*args, **kwargs):
        sent.append(kwargs)
        return "sent"

    class Typing:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    ctx = SimpleNamespace(
        author=SimpleNamespace(id=1),
        interaction=object() if slash else None,
        send=send,
        typing=lambda **kw: Typing(),
    )
    return ctx, sent


INDEX = library_index({"A": {"B": [library_song("t")]}})


def _search(ctx, query):
    run(
        lc.Library._library_search.callback(
            shared_cog(lc.Library), ctx, query=query
        )
    )


def _browse(ctx):
    run(lc.Library._library_browse.callback(shared_cog(lc.Library), ctx))


def test_no_results_reply_is_private_and_mention_free(monkeypatch):
    monkeypatch.setattr(lc.library, "current", lambda: INDEX)
    for slash in (True, False):
        ctx, sent = make_ctx(slash)
        _search(ctx, "q")
        (kw,) = sent
        assert ("ephemeral" in kw) is slash
        assert kw["content"] == config.LIBRARY_SEARCH_NO_RESULTS.format(
            query="q"
        )
        assert isinstance(kw["allowed_mentions"], discord.AllowedMentions)
        assert (
            kw["allowed_mentions"].to_dict()
            == discord.AllowedMentions.none().to_dict()
        )


def test_search_results_reply_is_private_only_for_slash(monkeypatch):
    class FakeView:
        message = None

        def __init__(self, *a):
            pass

        def embed(self):
            return "embed"

    monkeypatch.setattr(lc.library, "current", lambda: INDEX)
    monkeypatch.setattr(lc, "LibrarySearchView", FakeView)
    for slash in (True, False):
        ctx, sent = make_ctx(slash)
        _search(ctx, "t")
        (kw,) = sent
        assert ("ephemeral" in kw) is slash
        assert kw["view"].message == "sent"


def test_browse_view_is_private_only_for_slash(monkeypatch):
    monkeypatch.setattr(lc.library, "current", lambda: INDEX)

    class FakeView:
        session = SimpleNamespace(landed=lambda f: None)

        def embed(self, frame):
            return "embed"

    for slash in (True, False):
        view = FakeView()
        monkeypatch.setattr(
            lc.LibraryBrowseView,
            "open",
            lambda ctx, index, view=view: (view, "f"),
        )
        ctx, sent = make_ctx(slash)
        _browse(ctx)
        (kw,) = sent
        assert ("ephemeral" in kw) is slash
        assert view.message == "sent"


@pytest.mark.parametrize("command", [_browse, lambda ctx: _search(ctx, "t")])
def test_an_empty_library_gets_the_empty_library_reply(monkeypatch, command):
    monkeypatch.setattr(lc.library, "current", lambda: library_index({}))
    ctx = RecordingCtx()
    command(ctx)
    assert ctx.sent == [config.LIBRARY_EMPTY]


@pytest.mark.parametrize("command", [_browse, lambda ctx: _search(ctx, "t")])
def test_the_view_gets_the_index_that_passed_the_empty_check(
    monkeypatch, command
):
    # a refresh that empties the library lands after the first read
    upcoming = [INDEX, library_index({}), library_index({})]
    monkeypatch.setattr(lc.library, "current", lambda: upcoming.pop(0))
    ctx, sent = make_ctx(slash=False)
    command(ctx)
    (kw,) = sent
    assert kw["view"].index is INDEX


def test_refresh_replies_with_the_counts_of_the_index_it_built(monkeypatch):
    songs = [library_song("a"), library_song("b"), library_song("c")]
    built = library_index({"A": {"B": songs, "C": [library_song("d")]}})

    async def build_index_async():
        return built

    monkeypatch.setattr(lc.library, "build_index_async", build_index_async)
    # another refresh has already swapped in a newer index
    monkeypatch.setattr(lc.library, "current", lambda: INDEX)
    ctx = RecordingCtx()
    run(lc.Library._library_refresh.callback(shared_cog(lc.Library), ctx))
    assert ctx.sent == [
        config.LIBRARY_REFRESHED.format(artists=1, albums=2, songs=4)
    ]


def test_bare_library_reply_names_the_non_hidden_subcommands():
    cog = shared_cog(lc.Library)
    group = command_of(cog, "library")
    ctx = RecordingCtx()
    ctx.command = group
    run(group.callback(cog, ctx))
    assert ctx.sent == ["Use subcommands: `browse`, `search`."]
