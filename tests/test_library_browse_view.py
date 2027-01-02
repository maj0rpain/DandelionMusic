"""What LibraryBrowseView does when a message edit fails, and with
clicks made while an edit is in flight.

A failed edit used to brick the browse message until its timeout, and
clicks made while an edit was in flight were dropped by discord.py
before reaching the view: build_items() detached the old components
before the edit, and discord.py discards a click on any item whose
.view is None. Clicks here are dispatched through discord.py's real
ViewStore, against a fake interaction whose edit can raise or be held
in flight.

Each test runs its coroutine through asyncio.run(): constructing a
discord.ui.View needs a running event loop, and the dev group has no
pytest-asyncio.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple, Optional

import aiohttp
import discord
import pytest

from musicbot.commands import library as library_commands
from musicbot.commands.library import (
    BackButton,
    LibraryBrowseView,
    LibrarySearchView,
    LibrarySelect,
    PageButton,
    QueueLevelButton,
)
from musicbot.outcome import EnqueueOutcome, OutcomeKind, render
from musicbot.library import SearchResult
from musicbot.library_metadata import ArtInfo, Enrichment
from config import config
from discord_fakes import (
    EditRecordingMessage,
    FakeFollowup,
    VoiceGuild,
    context_client,
    admission_settings,
    http_error,
    make_bot,
)
from helpers import run
from library_fakes import external_stats, library_index, library_song

INDEX = library_index(
    {
        "Radiohead": {
            "OK Computer": [library_song("Airbag"), library_song("Lucky")],
            "Kid A": [library_song("Zoo")],
        },
        "The Beatles": {"Abbey Road": [library_song("Come Together")]},
    }
)

COVER = Enrichment(
    stats=None, art=ArtInfo(url=None, data=b"\x89PNG", extension="png")
)


AUTHOR_ID = 1
MESSAGE_ID = 4242


class EditingInteraction:
    """Records every edit; raises from it while `fail` is set.

    `hold(n)` holds this interaction's n-th edit (0-based) in flight
    until `release()`: `in_flight` is set once it is waiting. Every
    landed edit is also appended to `log`, when one is shared between
    interactions, as (self, kwargs) - the order edits reached the
    message in. `deferred` counts the interaction's acknowledgements.
    """

    def __init__(
        self,
        log=None,
        clicks=None,
        fail=False,
        fail_on=None,
        edit_error=None,
        defer_error=None,
    ):
        self.edits = []
        self.fail = fail
        self.fail_on = set() if fail_on is None else fail_on
        # what a failing edit / defer() raises; an HTTPException by
        # default for the edit, nothing for defer()
        self.edit_error = edit_error
        self.defer_error = defer_error
        self.log = log
        self.clicks = clicks
        self.message = SimpleNamespace(id=MESSAGE_ID)
        self.data = {}
        self.user = SimpleNamespace(id=AUTHOR_ID)
        self.deferred = 0
        self._attempts = 0
        self._held = None
        self._gate = None
        self.in_flight = None

        async def defer():
            if self.defer_error is not None:
                raise self.defer_error
            self.deferred += 1

        self.response = SimpleNamespace(defer=defer)

    def hold(self, n):
        self._held = n
        self._gate = asyncio.Event()
        self.in_flight = asyncio.Event()

    def release(self):
        self._gate.set()

    async def edit_original_response(self, **kwargs):
        attempt = self._attempts
        self._attempts += 1
        if attempt == self._held:
            self.in_flight.set()
            await self._gate.wait()
        if self.fail or attempt in self.fail_on:
            raise self.edit_error or http_error()
        self.edits.append(kwargs)
        if self.clicks is not None:
            self.clicks.landed(kwargs["view"])
        if self.log is not None:
            self.log.append((self, kwargs))


def make_ctx():
    return SimpleNamespace(
        author=SimpleNamespace(id=AUTHOR_ID), interaction=None
    )


def make_view(index=INDEX):
    return LibraryBrowseView.open(make_ctx(), index)[0]


class Clicks:
    """Dispatches clicks the way discord.py does: through a real
    ViewStore, with the view registered under one message id as the
    first send would, and re-added when an edit lands (EditingInteraction
    calls landed()). A click targets the components the message is
    showing, never the view's not-yet-landed children, and is dropped
    - click() returns None - when discord.py would drop it."""

    def __init__(self, view):
        self.view = view
        self.store = discord.ui.view.ViewStore(SimpleNamespace())
        self.tasks = []
        self.store.add_task = self.tasks.append
        self.landed(view)

    def landed(self, view):
        self.shown = list(view.children)
        self.store.add_view(view, MESSAGE_ID)

    def interaction(self, log=None, **kwargs):
        return EditingInteraction(log, clicks=self, **kwargs)

    def click(self, kind, interaction, label=None):
        """Clicks the shown `kind` component; for a Select, the
        option labelled `label`."""
        item = next(i for i in self.shown if isinstance(i, kind))
        if label is not None:
            pick_data(item, interaction, label)
        before = len(self.tasks)
        self.store.dispatch_view(item.type.value, item.custom_id, interaction)
        return self.tasks[-1] if len(self.tasks) > before else None


def pick_data(select, interaction, label):
    """Sets the data of a click on the option of `select` labelled
    `label`; dispatch_view refreshes the select's state from it."""
    value = next(o.value for o in select.options if o.label == label)
    interaction.data = {"values": [value]}


def pick(select, interaction, label):
    """Picks the option of `select` labelled `label`, as discord.py
    does before it calls the select's callback directly."""
    pick_data(select, interaction, label)
    select._refresh_state(interaction, interaction.data)


def level_of(view):
    return view.session.scope()


async def finish(*tasks):
    await asyncio.gather(*[t for t in tasks if t is not None])


def test_failed_render_keeps_previous_components_live(capsys):
    async def scenario():
        view = make_view()
        before = list(view.children)
        interaction = EditingInteraction(fail=True)
        view.session.descend("Radiohead")
        result = await view.render(interaction)
        return view, before, result

    view, before, result = run(scenario())

    assert result is False
    assert view.children == before
    assert all(a is b for a, b in zip(view.children, before))
    assert all(item.view is view for item in view.children)
    assert "library: render failed:" in capsys.readouterr().err


def test_non_http_edit_failure_restores_items_and_propagates():
    async def scenario():
        view = make_view()
        before = list(view.children)
        interaction = EditingInteraction(
            fail=True, edit_error=RuntimeError("boom")
        )
        view.session.descend("Radiohead")
        try:
            await view.render(interaction)
        except RuntimeError:
            raised = True
        else:
            raised = False
        return view, before, raised

    view, before, raised = run(scenario())

    assert raised
    assert view.children == before
    assert all(item.view is view for item in view.children)


def test_click_after_failed_first_draw_acts_on_the_shown_level(monkeypatch):
    async def scenario():
        view = make_view()
        stub_enrichment(monkeypatch)
        clicks = Clicks(view)
        failing = clicks.interaction(fail=True)
        await finish(clicks.click(LibrarySelect, failing, label="Radiohead"))
        undone = level_of(view)
        again = clicks.interaction()
        await finish(clicks.click(LibrarySelect, again, label="The Beatles"))
        return undone, view

    undone, view = run(scenario())

    assert undone == (None, None)
    assert level_of(view) == ("The Beatles", None)


def test_click_after_failed_page_turn_acts_on_the_shown_page(monkeypatch):
    async def scenario():
        view = make_view(PAGED)
        stub_enrichment(monkeypatch)
        clicks = Clicks(view)
        failing = clicks.interaction(fail=True)
        await finish(clicks.click(PageButton, failing))
        undone_page = view.session.position().page
        again = clicks.interaction()
        await finish(clicks.click(LibrarySelect, again, label="Artist 03"))
        return undone_page, view

    undone_page, view = run(scenario())

    assert undone_page == 0
    assert level_of(view) == ("Artist 03", None)


def test_click_after_failed_enrichment_edit_acts_on_the_shown_level(
    monkeypatch,
):
    async def scenario():
        view = make_view()
        stub_enrichment(monkeypatch, {("Radiohead", None): COVER})
        clicks = Clicks(view)
        entering = clicks.interaction(fail_on={1})
        await finish(clicks.click(LibrarySelect, entering, label="Radiohead"))
        again = clicks.interaction()
        await finish(clicks.click(BackButton, again))
        return view

    view = run(scenario())

    assert level_of(view) == (None, None)


def _enter_artist(view):
    view.session.descend("Radiohead")
    return view.session.enter_level()


def _drawn(enrichment, draws=1, index=INDEX):
    """The edits of `draws` renders of the artist level, the first
    carrying `enrichment`."""

    async def scenario():
        view = make_view(index)
        token = _enter_artist(view)
        view.session.offer_enrichment(token, enrichment)
        interaction = EditingInteraction()
        for _ in range(draws):
            await view.render(interaction)
        return interaction.edits

    return run(scenario())


def test_edit_carries_attachments_when_the_frame_changes_them():
    (edit,) = _drawn(COVER)

    assert [f.filename for f in edit["attachments"]] == ["cover.png"]
    assert edit["embed"].thumbnail.url == "attachment://cover.png"


def test_edit_omits_attachments_when_the_frame_does_not_change_them():
    first, second = _drawn(COVER, draws=2)

    assert "attachments" in first
    assert "attachments" not in second


def test_edit_clears_attachments_when_leaving_an_attached_level():
    async def scenario():
        view = make_view()
        token = _enter_artist(view)
        view.session.offer_enrichment(token, COVER)
        interaction = EditingInteraction()
        await view.render(interaction)
        view.session.back()
        view.session.enter_level()
        await view.render(interaction)
        return interaction.edits

    _, leaving = run(scenario())

    assert leaving["attachments"] == []


def test_url_art_becomes_the_thumbnail_without_attachments():
    url = Enrichment(
        stats=None,
        art=ArtInfo(url="http://x/y.jpg", data=None, extension=None),
    )

    (edit,) = _drawn(url)

    assert "attachments" not in edit
    assert edit["embed"].thumbnail.url == "http://x/y.jpg"


def test_empty_frame_becomes_the_library_empty_text():
    async def scenario():
        view = make_view(library_index({}))
        interaction = EditingInteraction()
        await view.render(interaction)
        return interaction.edits[0]["embed"]

    embed = run(scenario())

    assert embed.description == library_commands.config.LIBRARY_EMPTY
    assert embed.fields == []


def test_stat_fields_become_inline_embed_fields():
    (edit,) = _drawn(None)

    fields = {f.name: f.value for f in edit["embed"].fields}
    assert fields["Albums"] == "2"
    assert all(f.inline for f in edit["embed"].fields)


def test_queue_and_back_are_present_exactly_below_the_root():
    def has(view):
        kinds = {type(c) for c in view.children}
        return QueueLevelButton in kinds, BackButton in kinds

    view = make_view()
    view.build_items(view.session.frame())
    assert has(view) == (False, False)
    view.session.descend("Radiohead")
    view.build_items(view.session.frame())
    assert has(view) == (True, True)
    view.session.descend("OK Computer")
    view.build_items(view.session.frame())
    assert has(view) == (True, True)


# thirty artists: two pages of the root's Select
PAGED = library_index(
    {f"Artist {n:02}": {"Album": [library_song("Song")]} for n in range(30)}
)


def test_failed_descend_is_undone(monkeypatch):
    async def scenario():
        view = make_view(PAGED)
        resolved = stub_enrichment(monkeypatch, default=COVER)
        await view.turn_page(EditingInteraction(), 1)
        interaction = EditingInteraction(fail=True)
        await view.descend(interaction, "Artist 27")
        return view, resolved

    view, resolved = run(scenario())

    assert level_of(view) == (None, None)
    assert view.session.position().page == 1
    assert resolved == []


def test_failed_back_is_undone(monkeypatch):
    async def scenario():
        view = make_view()
        resolved = stub_enrichment(monkeypatch)
        await view.descend(EditingInteraction(), "Radiohead")
        await view.descend(EditingInteraction(), "OK Computer")
        resolved.clear()
        interaction = EditingInteraction(fail=True)
        await view.go_back(interaction)
        return view, resolved

    view, resolved = run(scenario())

    assert level_of(view) == ("Radiohead", "OK Computer")
    assert resolved == []


def test_failed_enrichment_edit_is_healed_by_next_page_turn(monkeypatch):
    async def scenario():
        view = make_view()
        stub_enrichment(monkeypatch, default=COVER)
        interaction = EditingInteraction()

        async def edit(**kwargs):
            # the first draw lands; the enrichment edit fails
            if interaction.edits:
                raise http_error()
            interaction.edits.append(kwargs)

        interaction.edit_original_response = edit
        await view.descend(interaction, "Radiohead")
        page_turn = EditingInteraction()
        await view.turn_page(page_turn, 0)
        return page_turn

    page_turn = run(scenario())

    assert [f.filename for f in page_turn.edits[-1]["attachments"]] == [
        "cover.png"
    ]


async def settle():
    """Lets every task that can run do so, up to its next real wait."""
    for _ in range(20):
        await asyncio.sleep(0)


STALE = Enrichment(
    stats=external_stats(listeners=424242, tags=("stale-tag",), popularity=77),
    art=ArtInfo(url=None, data=b"\x89PNG", extension="png"),
)


class Gated(NamedTuple):
    """A stubbed resolution that waits for `gate` before answering."""

    gate: asyncio.Event
    result: Optional[Enrichment]


def stub_enrichment(monkeypatch, results=None, default=None, indexes=None):
    """Replaces library_metadata.get_enrichment with a fake answering
    per the (artist, album) it receives from `results`, `default` for
    a level it does not name. Returns the list each *finished*
    resolution's level is appended to. `indexes`, when given, is a list
    each received `index` is appended to."""
    results = results or {}
    finished = []

    async def get_enrichment(index, artist, album):
        if indexes is not None:
            indexes.append(index)
        level = (artist, album)
        result = results.get(level, default)
        if isinstance(result, Gated):
            await result.gate.wait()
            result = result.result
        finished.append(level)
        return result

    monkeypatch.setattr(
        library_commands.library_metadata,
        "get_enrichment",
        get_enrichment,
    )
    return finished


def carries_enrichment(edit):
    embed = edit["embed"]
    names = {field.name for field in embed.fields}
    return bool(
        embed.thumbnail.url
        or edit.get("attachments")
        or {"Listeners", "Popularity"} & names
        or "stale-tag" in (embed.description or "")
    )


class EditClick(NamedTuple):
    view: LibraryBrowseView
    moved_to: tuple
    page: int
    handler: Optional[asyncio.Task]
    entering: EditingInteraction
    clicking: EditingInteraction
    log: list

    @property
    def edit_order(self):
        return [interaction for interaction, _ in self.log]


def _click_during_enrichment_edit(
    monkeypatch, click, index=INDEX, artist="Radiohead"
):
    """Holds the artist level's enrichment edit in flight and
    dispatches `click(clicks, interaction)` meanwhile."""

    async def scenario():
        view = make_view(index)
        stub_enrichment(monkeypatch, {(artist, None): COVER})
        clicks = Clicks(view)
        log = []
        entering = clicks.interaction(log)
        entering.hold(1)
        entry = clicks.click(LibrarySelect, entering, label=artist)
        await entering.in_flight.wait()
        clicking = clicks.interaction(log)
        handler = click(clicks, clicking)
        await settle()
        moved_to = level_of(view)
        page = view.session.position().page
        entering.release()
        await finish(entry, handler)
        return EditClick(
            view, moved_to, page, handler, entering, clicking, log
        )

    return run(scenario())


def test_back_click_during_enrichment_edit_is_accepted(monkeypatch):
    result = _click_during_enrichment_edit(
        monkeypatch, lambda clicks, i: clicks.click(BackButton, i)
    )

    assert result.handler is not None
    assert result.moved_to == (None, None)
    assert result.clicking.deferred == 1
    assert len(result.entering.edits) == 2
    assert result.edit_order[:3] == [
        result.entering,
        result.entering,
        result.clicking,
    ]
    assert result.log[1][1]["attachments"][0].filename == "cover.png"


def test_select_click_during_enrichment_edit_is_accepted(monkeypatch):
    result = _click_during_enrichment_edit(
        monkeypatch,
        lambda clicks, i: clicks.click(LibrarySelect, i, label="OK Computer"),
    )

    assert result.handler is not None
    assert result.moved_to == ("Radiohead", "OK Computer")
    assert len(result.entering.edits) == 2
    assert result.edit_order[:3] == [
        result.entering,
        result.entering,
        result.clicking,
    ]
    assert result.log[2][1]["embed"].title != result.log[1][1]["embed"].title


def test_queue_click_during_enrichment_edit_queues_the_level(monkeypatch):
    queued = []

    async def queue_songs(interaction, index, triples, source):
        await interaction.response.defer()
        queued.extend(triples)

    monkeypatch.setattr(library_commands, "queue_songs", queue_songs)

    result = _click_during_enrichment_edit(
        monkeypatch, lambda clicks, i: clicks.click(QueueLevelButton, i)
    )

    assert result.handler is not None
    assert result.clicking.deferred == 1
    assert sorted(f for _, _, f in queued) == [
        "Airbag.flac",
        "Lucky.flac",
        "Zoo.flac",
    ]


# one artist, thirty albums: two pages of the artist level's Select
PAGED_ALBUMS = library_index(
    {"Artist": {f"Album {n:02}": [library_song("Song")] for n in range(30)}}
)


def test_page_click_during_enrichment_edit_turns_the_page_once(monkeypatch):
    result = _click_during_enrichment_edit(
        monkeypatch,
        lambda clicks, i: clicks.click(PageButton, i),
        index=PAGED_ALBUMS,
        artist="Artist",
    )

    assert result.handler is not None
    assert result.page == 1
    assert result.view.session.position().page == 1


def test_enrichment_resolving_after_moving_on_is_not_drawn(monkeypatch):
    async def scenario():
        view = make_view()
        gate = asyncio.Event()
        finished = stub_enrichment(
            monkeypatch, {("Radiohead", None): Gated(gate, STALE)}
        )
        entering = EditingInteraction()
        entry = asyncio.create_task(view.descend(entering, "Radiohead"))
        await settle()
        # move on to the album, and hold its own enrichment edit in
        # flight so the render lock stays taken
        clicking = EditingInteraction()
        clicking.hold(1)
        accepted = await view.interaction_check(clicking)
        handler = asyncio.create_task(view.descend(clicking, "OK Computer"))
        await clicking.in_flight.wait()
        # a redraw of the album that queues behind that edit, so it is
        # built only after the stale enrichment below has resolved
        paging = EditingInteraction()
        page_accepted = await view.interaction_check(paging)
        page_turn = asyncio.create_task(view.turn_page(paging, 0))
        await settle()
        gate.set()
        await settle()
        resolved_while_pending = ("Radiohead", None) in finished
        clicking.release()
        await asyncio.gather(entry, handler, page_turn)
        redraws = clicking.edits + paging.edits
        return (
            accepted and page_accepted,
            resolved_while_pending,
            entering,
            paging,
            redraws,
        )

    accepted, resolved_while_pending, entering, paging, redraws = run(
        scenario()
    )

    assert accepted is True
    assert resolved_while_pending is True
    assert len(entering.edits) == 1
    assert paging.edits
    assert not any(carries_enrichment(edit) for edit in redraws)


def test_second_select_click_during_first_draw_is_turned_away(monkeypatch):
    async def scenario():
        view = make_view()
        stub_enrichment(monkeypatch)
        clicks = Clicks(view)
        entering = clicks.interaction()
        entering.hold(0)
        entry = clicks.click(LibrarySelect, entering, label="Radiohead")
        await entering.in_flight.wait()
        second = clicks.interaction()
        handler = clicks.click(LibrarySelect, second, label="The Beatles")
        await handler
        entering.release()
        await finish(entry, handler)
        return handler, second, view

    handler, second, view = run(scenario())

    assert handler is not None
    assert second.deferred == 1
    assert level_of(view) == ("Radiohead", None)


def test_second_click_during_page_turn_is_turned_away():
    async def scenario():
        view = make_view(PAGED)
        clicks = Clicks(view)
        turning = clicks.interaction()
        turning.hold(0)
        turn = clicks.click(PageButton, turning)
        await turning.in_flight.wait()
        second = clicks.interaction()
        handler = clicks.click(PageButton, second)
        await handler
        turning.release()
        await finish(turn, handler)
        return handler, second, view

    handler, second, view = run(scenario())

    assert handler is not None
    assert second.deferred == 1
    assert view.session.position().page == 1


def test_select_from_previous_page_during_page_turn_opens_its_entry(
    monkeypatch,
):
    # The one test here that does not dispatch through the ViewStore:
    # while a page turn's edit is held the double-click guard turns
    # every dispatched click away, and once it lands discord.py has
    # dropped the old Select's custom_id. What is left is a pick whose
    # callback is already past both checks when the page moves, so its
    # callback is awaited directly.
    async def scenario():
        view = make_view(PAGED)
        stub_enrichment(monkeypatch)
        clicks = Clicks(view)
        previous = next(
            i for i in view.children if isinstance(i, LibrarySelect)
        )
        turning = clicks.interaction()
        turning.hold(0)
        turn = clicks.click(PageButton, turning)
        await turning.in_flight.wait()
        turning.release()
        await finish(turn)
        assert view.session.position().page == 1
        picking = clicks.interaction()
        pick(previous, picking, "Artist 03")
        await previous.callback(picking)
        return view

    view = run(scenario())

    assert level_of(view) == ("Artist 03", None)


async def _descended(monkeypatch, index, label):
    """A view on `index` descended into `label`, with the components
    from before the descend landed kept."""
    view = make_view(index)
    stub_enrichment(monkeypatch)
    clicks = Clicks(view)
    kept = list(clicks.shown)
    await finish(
        clicks.click(LibrarySelect, clicks.interaction(), label=label)
    )
    return view, clicks, kept


@pytest.mark.parametrize(
    "kind", [LibrarySelect, BackButton, PageButton, QueueLevelButton]
)
def test_component_from_an_earlier_scope_is_acknowledged_and_ignored(
    kind, monkeypatch
):
    queued = []

    async def queue_songs(interaction, index, triples, source):
        queued.append(triples)

    monkeypatch.setattr(library_commands, "queue_songs", queue_songs)

    async def scenario():
        view, clicks, _ = await _descended(monkeypatch, PAGED_ALBUMS, "Artist")
        kept = next(i for i in clicks.shown if isinstance(i, kind))
        await finish(
            clicks.click(LibrarySelect, clicks.interaction(), label="Album 00")
        )
        where = view.session.position()
        picking = clicks.interaction()
        if kind is LibrarySelect:
            pick(kept, picking, "Album 01")
        await kept.callback(picking)
        return view, where, picking

    view, where, picking = run(scenario())

    assert picking.deferred == 1
    assert view.session.position() == where
    assert where[:2] == ("Artist", "Album 00")
    assert queued == []


def test_every_browse_component_is_built_on_the_stale_guard_base():
    async def scenario():
        views = []
        view = make_view()
        views.append(list(view.children))
        view.session.descend("Radiohead")
        view.build_items(view.session.frame())
        views.append(list(view.children))
        view.session.descend("Kid A")
        view.build_items(view.session.frame())
        views.append(list(view.children))
        paged = make_view(PAGED_ALBUMS)
        paged.session.descend("Artist")
        paged.build_items(paged.session.frame())
        views.append(list(paged.children))
        return views

    views = run(scenario())

    items = [item for children in views for item in children]
    assert any(isinstance(i, PageButton) for i in items)
    for item in items:
        assert isinstance(item, library_commands._BrowseItem)
        assert type(item).callback is library_commands._BrowseItem.callback


def test_stranger_on_a_stale_scope_component_is_told_it_is_not_theirs(
    monkeypatch,
):
    async def scenario():
        view, clicks, kept = await _descended(monkeypatch, INDEX, "Radiohead")
        select = next(i for i in kept if isinstance(i, LibrarySelect))
        replies = []

        async def send_message(content, ephemeral):
            replies.append(content)

        stranger = clicks.interaction()
        stranger.user = SimpleNamespace(id=AUTHOR_ID + 1)
        stranger.response = SimpleNamespace(
            send_message=send_message, defer=stranger.response.defer
        )
        pick_data(select, stranger, "The Beatles")
        # discord.py drops a replaced component's custom_id once its
        # edit lands; put it back to reach the guard through dispatch
        clicks.store._views[MESSAGE_ID][
            (select.type.value, select.custom_id)
        ] = select
        before = len(clicks.tasks)
        clicks.store.dispatch_view(
            select.type.value, select.custom_id, stranger
        )
        assert len(clicks.tasks) > before
        await finish(clicks.tasks[-1])
        return view, replies, stranger

    view, replies, stranger = run(scenario())

    assert replies == ["This belongs to someone else."]
    assert stranger.deferred == 0
    assert level_of(view) == ("Radiohead", None)


def reset_error():
    return aiohttp.ClientOSError(104, "Connection reset by peer")


def not_found():
    return discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"), "expired"
    )


async def attempt(coro):
    """Awaits `coro`; returns the exception it raised, or None."""
    try:
        await coro
    except BaseException as e:
        return e
    return None


def test_descend_edit_reset_is_undone_and_next_pick_opens_it(monkeypatch):
    async def scenario():
        view = make_view()
        resolved = stub_enrichment(monkeypatch)
        interaction = EditingInteraction(fail=True, edit_error=reset_error())
        raised = await attempt(view.descend(interaction, "Radiohead"))
        cursor = level_of(view)
        await view.descend(EditingInteraction(), "The Beatles")
        return view, resolved, raised, cursor

    view, resolved, raised, cursor = run(scenario())

    assert isinstance(raised, aiohttp.ClientOSError)
    assert cursor == (None, None)
    assert level_of(view) == ("The Beatles", None)
    assert resolved == [("The Beatles", None)]


def test_failed_clamped_page_turn_is_undone():
    async def scenario():
        view = make_view(PAGED)
        await view.turn_page(EditingInteraction(), 1)
        last = view.session.position().page
        failing = EditingInteraction(fail=True)
        await view.turn_page(failing, 5)
        return last, view.session.position().page

    last, page = run(scenario())

    assert last == 1
    assert page == 1


@pytest.mark.parametrize(
    "click, error",
    [
        ("descend", reset_error),
        ("back", not_found),
        ("page", reset_error),
    ],
)
def test_failed_defer_leaves_cursor_unchanged(click, error, monkeypatch):
    async def scenario():
        view = make_view(PAGED if click == "page" else INDEX)
        resolved = stub_enrichment(monkeypatch)
        if click == "back":
            await view.descend(EditingInteraction(), "Radiohead")
            resolved.clear()
        before = (*level_of(view), view.session.position().page)
        interaction = EditingInteraction(defer_error=error())
        if click == "descend":
            coro = view.descend(interaction, "Radiohead")
        elif click == "back":
            coro = view.go_back(interaction)
        else:
            coro = view.turn_page(interaction, 1)
        raised = await attempt(coro)
        after = (*level_of(view), view.session.position().page)
        return before, after, raised, resolved

    before, after, raised, resolved = run(scenario())

    assert isinstance(raised, (aiohttp.ClientOSError, discord.NotFound))
    assert after == before
    assert resolved == []


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def has_lone_surrogate(text):
    try:
        text.encode("utf-16-le")
    except UnicodeEncodeError:
        return True
    return False


def assert_cut(text, limit):
    assert utf16_units(text) <= limit
    assert not has_lone_surrogate(text)
    assert text.endswith("…")


EMOJI60 = "\U0001f600" * 60


def select_labels(view, kind=LibrarySelect):
    select = next(i for i in view.children if isinstance(i, kind))
    return [o.label for o in select.options]


def test_browse_select_cuts_a_non_bmp_artist_label_to_the_limit():
    view = make_view(library_index({EMOJI60: {"Album": [library_song("S")]}}))

    (label,) = select_labels(view)

    assert_cut(label, 100)


def test_browse_select_keeps_99_units_and_cuts_100_with_an_ellipsis():
    view = make_view(
        library_index(
            {
                "a" * 99: {"Album": [library_song("S")]},
                "b" * 100: {"Album": [library_song("S")]},
            }
        )
    )

    assert sorted(select_labels(view)) == ["a" * 99, "b" * 99 + "…"]


def test_clicking_a_cut_song_option_queues_that_track(monkeypatch):
    queued = []

    async def queue_songs(interaction, index, triples, source):
        await interaction.response.defer()
        queued.extend(triples)

    monkeypatch.setattr(library_commands, "queue_songs", queue_songs)
    index = library_index(
        {"Artist": {"Album": [library_song("Other"), library_song(EMOJI60)]}}
    )

    async def scenario():
        view = make_view(index)
        stub_enrichment(monkeypatch)
        clicks = Clicks(view)
        for label in ("Artist", "Album"):
            await finish(
                clicks.click(LibrarySelect, clicks.interaction(), label=label)
            )
        (cut,) = [x for x in select_labels(view) if x != "Other"]
        assert_cut(cut, 100)
        await finish(
            clicks.click(LibrarySelect, clicks.interaction(), label=cut)
        )

    run(scenario())

    assert [f for _, _, f in queued] == [EMOJI60 + ".flac"]


def test_search_select_cuts_labels_like_the_browse_select():
    results = [
        SearchResult("artist", EMOJI60, None, None, EMOJI60, 1.0),
        SearchResult("artist", "Short", None, None, "Short", 0.5),
    ]
    ctx = make_ctx()
    view = LibrarySearchView(ctx, library_index({}), "q", results)

    cut, short = select_labels(view, library_commands.SearchSelect)

    assert_cut(cut, 100)
    assert short == "Short"


# --- Timeout ---


class ClickInteraction:
    def __init__(self, user_id=AUTHOR_ID, message_id=MESSAGE_ID, fail=False):
        self.user = SimpleNamespace(id=user_id)
        self.message = SimpleNamespace(id=message_id)
        self.followup = FakeFollowup(fail=fail)
        self.original_edits = []
        self.deleted = 0
        self.sent = []
        self.deferred = 0

        async def send_message(*args, **kwargs):
            self.sent.append(args)

        async def defer():
            self.deferred += 1

        self.response = SimpleNamespace(
            send_message=send_message,
            defer=defer,
            is_done=lambda: bool(self.sent) or bool(self.deferred),
        )

    async def edit_original_response(self, **kwargs):
        self.original_edits.append(kwargs)

    async def delete_original_response(self):
        self.deleted += 1


class RecordingWebhookMessage(discord.WebhookMessage):
    """A WebhookMessage that records its edits."""

    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


def timeout_view(message=None, command_interaction=None):
    view = make_view()
    view.ctx.interaction = command_interaction
    view.message = message
    return view


def test_timeout_after_a_click_edits_by_id_through_its_followup():
    async def go():
        view = timeout_view(SimpleNamespace())
        click = ClickInteraction()
        assert await view.interaction_check(click)
        await view.on_timeout()
        return view, click

    view, click = run(go())
    assert click.followup.edits == [(MESSAGE_ID, {"view": view})]
    assert click.original_edits == []
    assert all(item.disabled for item in view.children)


def voice_ctx_for(view, in_voice):
    """Gives the view's context a real guild, bot and sessions: the
    bot is in voice, or out of it with the author in no channel."""
    guild = VoiceGuild()
    view.ctx.guild = guild
    view.ctx.channel = SimpleNamespace(id=1)
    view.ctx.command = None
    view.ctx.controllers = {guild: LibraryController("first")}
    view.ctx.bot = make_bot(
        view.ctx.controllers,
        settings={guild: admission_settings(user_must_be_in_vc=False)},
    )
    view.ctx.author.voice = None
    if in_voice:
        guild.put_bot_in(guild.channel("a"))
    return guild


class LibraryController:
    def is_disconnecting(self):
        return False

    def __init__(self, name):
        self.name = name
        self.queued = []

    async def dispose(self, reason=None):
        pass

    async def process_local_tracks(self, tracks, source, user=None):
        self.queued.append(tracks)
        return EnqueueOutcome(OutcomeKind.LIBRARY_PICK, count=len(tracks))


def test_a_library_pick_made_after_a_reset_queues_on_the_new_controller():
    async def go():
        view = timeout_view(SimpleNamespace())
        voice_ctx_for(view, in_voice=True)
        old = view.ctx.controllers[view.ctx.guild]
        new = view.ctx.controllers[view.ctx.guild] = LibraryController("new")
        await view.ctx.bot.sessions.reset(view.ctx.guild)
        click = ClickInteraction()
        _click_context(click, view.ctx)
        assert await view.interaction_check(click)
        await view.queue(click, [("A", "B", "c.mp3")], "test")
        return old, new

    old, new = run(go())
    assert old.queued == []
    assert len(new.queued) == 1


def test_a_refused_library_pick_replies_in_its_placeholder():
    async def go():
        view = timeout_view(SimpleNamespace())
        guild = voice_ctx_for(view, in_voice=False)
        click = ClickInteraction()
        _click_context(click, view.ctx)
        assert await view.interaction_check(click)
        await view.queue(click, [("A", "B", "c.mp3")], "test")
        return guild, click

    guild, click = run(go())
    assert click.sent == [("Queueing...",)]
    assert click.original_edits == [{"content": config.USER_NOT_IN_VC_MESSAGE}]
    assert guild.events == []


def test_timeout_after_a_bulk_queue_click_edits_the_view_not_the_placeholder():
    async def go():
        view = timeout_view(SimpleNamespace())
        voice_ctx_for(view, in_voice=False)
        click = ClickInteraction()
        _click_context(click, view.ctx)
        assert await view.interaction_check(click)
        await view.queue(click, [("A", "B", "c.mp3")], "test")
        # the click's original response is now the "Queueing..." message
        assert click.sent == [("Queueing...",)]
        await view.on_timeout()
        return view, click

    view, click = run(go())
    assert click.followup.edits == [(MESSAGE_ID, {"view": view})]
    assert all("view" not in edit for edit in click.original_edits)


def test_timeout_uses_the_later_of_two_accepted_clicks():
    async def go():
        view = timeout_view(SimpleNamespace())
        first, second = ClickInteraction(), ClickInteraction()
        assert await view.interaction_check(first)
        assert await view.interaction_check(second)
        await view.on_timeout()
        return first, second

    first, second = run(go())
    assert first.followup.edits == []
    assert len(second.followup.edits) == 1


def test_timeout_never_uses_a_non_owner_click():
    async def go():
        view = timeout_view(SimpleNamespace())
        owner, stranger = ClickInteraction(), ClickInteraction(user_id=99)
        assert await view.interaction_check(owner)
        assert not await view.interaction_check(stranger)
        await view.on_timeout()
        return owner, stranger

    owner, stranger = run(go())
    assert stranger.followup.edits == []
    assert len(owner.followup.edits) == 1


def test_timeout_never_uses_a_click_turned_away_as_busy():
    async def go():
        view = timeout_view(SimpleNamespace())
        owner, busy = ClickInteraction(), ClickInteraction()
        assert await view.interaction_check(owner)
        with view.busy():
            assert not await view.interaction_check(busy)
        await view.on_timeout()
        return owner, busy

    owner, busy = run(go())
    assert busy.followup.edits == []
    assert len(owner.followup.edits) == 1


def test_timeout_edits_a_webhook_message_view_through_the_click_followup():
    async def go():
        message = RecordingWebhookMessage()
        view = timeout_view(message)
        click = ClickInteraction()
        assert await view.interaction_check(click)
        await view.on_timeout()
        return message, click, view

    message, click, view = run(go())
    assert message.edits == []
    assert click.followup.edits == [(MESSAGE_ID, {"view": view})]


def test_timeout_without_a_click_edits_a_webhook_message_directly():
    async def go():
        message = RecordingWebhookMessage()
        view = timeout_view(message)
        await view.on_timeout()
        return message, view

    message, view = run(go())
    assert message.edits == [{"view": view}]


def test_timeout_without_a_click_edits_the_original_response():
    async def go():
        command = ClickInteraction()
        view = timeout_view(SimpleNamespace(), command)
        await view.on_timeout()
        return command, view

    command, view = run(go())
    assert command.original_edits == [{"view": view}]


def test_timeout_after_a_click_still_edits_a_prefix_message_directly():
    async def go():
        message = EditRecordingMessage()
        view = timeout_view(message)
        click = ClickInteraction()
        assert await view.interaction_check(click)
        await view.on_timeout()
        return message, click, view

    message, click, view = run(go())
    assert message.edits == [{"view": view}]
    assert click.followup.edits == []


def test_timeout_swallows_a_failed_followup_edit():
    async def go():
        view = timeout_view(SimpleNamespace())
        assert await view.interaction_check(ClickInteraction(fail=True))
        await view.on_timeout()
        return view

    assert all(item.disabled for item in run(go()).children)


def test_first_message_is_drawn_from_one_frame(monkeypatch):
    monkeypatch.setattr(library_commands.library, "current", lambda: INDEX)
    sent = []

    async def send(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(id=MESSAGE_ID)

    ctx = SimpleNamespace(
        author=SimpleNamespace(id=AUTHOR_ID), interaction=None, send=send
    )
    frames = []
    real = library_commands.BrowseSession.frame

    def counting(self):
        frames.append(real(self))
        return frames[-1]

    monkeypatch.setattr(library_commands.BrowseSession, "frame", counting)

    run(
        library_commands.Library._library_browse.callback(
            library_commands.Library(None), ctx
        )
    )

    assert len(frames) == 1
    assert sent[0]["embed"].title == frames[0].title


class _PickController:
    def __init__(self, missing):
        self.missing = missing

    async def process_local_tracks(self, tracks, source, user=None):
        skipped = tuple(t.name for t in tracks if t.uri in self.missing)
        return EnqueueOutcome(
            OutcomeKind.LIBRARY_PICK,
            count=len(tracks) - len(skipped),
            skipped=skipped,
        )


def _click_context(interaction, ctx=None):
    """Gives the interaction a client whose get_context answers the
    click's own context."""
    ctx = ctx or SimpleNamespace(author=None)
    interaction.client = context_client(ctx)
    return ctx


def _admit_to(monkeypatch, controller):
    """Admits every click, straight to `controller`."""

    async def check(ctx, kind):
        async def enter():
            return controller

        return SimpleNamespace(enter=enter)

    monkeypatch.setattr(library_commands.admission, "check", check)


def _pick_replies(monkeypatch, missing):
    index = library_index({}, root=Path("/library").absolute())
    _admit_to(
        monkeypatch,
        _PickController({index.path(*m).as_uri() for m in missing}),
    )
    replies = []
    interaction = SimpleNamespace(
        response=SimpleNamespace(is_done=lambda: True, send_message=None),
        followup=SimpleNamespace(
            send=lambda content, ephemeral: _collect(replies, content)
        ),
    )
    _click_context(interaction)
    triples = [("A", "B", "x.mp3"), ("A", "B", "y.mp3")]
    run(library_commands.queue_songs(interaction, index, triples, "browse"))
    return replies


async def _collect(replies, content):
    replies.append(content)


def test_a_library_pick_names_the_skipped_files_by_filename(monkeypatch):
    expected = EnqueueOutcome(
        OutcomeKind.LIBRARY_PICK, count=1, skipped=("y.mp3",)
    )

    assert _pick_replies(monkeypatch, [("A", "B", "y.mp3")]) == [
        render(expected, announce_songs=False).text
    ]


def _silent_pick(monkeypatch, interaction):
    _admit_to(monkeypatch, LibraryController("c"))
    monkeypatch.setattr(library_commands, "render", lambda *a, **k: None)
    _click_context(interaction)
    run(
        library_commands.queue_songs(
            interaction, INDEX, [("A", "B", "x.mp3")], "browse"
        )
    )


def test_a_library_pick_is_admitted_on_the_clicks_own_context(monkeypatch):
    from musicbot import admission

    seen = []

    async def check(ctx, kind):
        seen.append(ctx)

        async def enter():
            return LibraryController("c")

        return SimpleNamespace(enter=enter)

    monkeypatch.setattr(admission, "check", check)
    monkeypatch.setattr(library_commands, "render", lambda *a, **k: None)
    click = ClickInteraction()
    clicks_ctx = _click_context(click)
    run(
        library_commands.queue_songs(
            click, INDEX, [("A", "B", "x.mp3")], "browse"
        )
    )
    assert seen == [clicks_ctx]


def test_the_library_command_module_does_not_build_a_uri():
    # the source text, not attribute_names(): that helper misses an
    # attribute of a call, as in index.path(...).as_uri()
    source = Path(library_commands.__file__).read_text(encoding="utf-8")
    assert "as_uri" not in source


def _indexes_under_two_roots(tmp_path):
    """The same library built under `old`, then under `new`."""
    artists = {"A": {"B": [library_song("t")]}}
    return (
        library_index(artists, root=tmp_path / "old"),
        library_index(artists, root=tmp_path / "new", generation=1),
    )


def _queued_uris(monkeypatch, pick):
    """The URIs the controller is handed when `pick(click)` picks."""
    controller = LibraryController("c")
    _admit_to(monkeypatch, controller)
    click = ClickInteraction()
    _click_context(click)
    run(pick(click))
    (tracks,) = controller.queued
    return [track.uri for track in tracks]


def test_a_browse_pick_names_the_file_under_the_views_own_root(
    monkeypatch, tmp_path
):
    held, newer = _indexes_under_two_roots(tmp_path)
    monkeypatch.setattr(library_commands.library, "current", lambda: newer)

    async def pick(click):
        view = make_view(held)
        view.session.descend("A")
        view.session.descend("B")
        await view.descend(click, "t.flac", "t")

    assert _queued_uris(monkeypatch, pick) == [
        (tmp_path / "old" / "A" / "B" / "t.flac").as_uri()
    ]


def test_a_search_pick_names_the_file_under_the_views_own_root(
    monkeypatch, tmp_path
):
    held, newer = _indexes_under_two_roots(tmp_path)
    monkeypatch.setattr(library_commands.library, "current", lambda: newer)
    result = SearchResult("song", "A", "B", "t.flac", "t", 1.0)

    async def pick(click):
        view = LibrarySearchView(make_ctx(), held, "t", [result])
        await view.queue_result(click, result)

    assert _queued_uris(monkeypatch, pick) == [
        (tmp_path / "old" / "A" / "B" / "t.flac").as_uri()
    ]


def test_a_library_pick_with_no_reply_deletes_its_placeholder(monkeypatch):
    click = ClickInteraction()
    _silent_pick(monkeypatch, click)
    assert (click.deleted, click.original_edits) == (1, [])


def test_a_library_pick_with_no_reply_and_no_placeholder_sends_nothing(
    monkeypatch,
):
    click = ClickInteraction()
    run(click.response.defer())
    _silent_pick(monkeypatch, click)
    # the fake followup has no `send`, so any reply would raise
    assert (click.deleted, click.original_edits) == (0, [])


def test_a_library_pick_that_loads_everything_reports_the_count(monkeypatch):
    expected = EnqueueOutcome(OutcomeKind.LIBRARY_PICK, count=2)

    assert _pick_replies(monkeypatch, []) == [
        render(expected, announce_songs=False).text
    ]


def test_enrichment_is_resolved_on_the_views_index_not_the_current_one(
    monkeypatch,
):
    other = library_index({"Elsewhere": {"Album": [library_song("Song")]}})
    monkeypatch.setattr(library_commands.library, "current", lambda: other)

    async def scenario():
        view = make_view()
        seen = []
        stub_enrichment(monkeypatch, default=COVER, indexes=seen)
        await view.descend(EditingInteraction(), "Radiohead")
        return seen

    seen = run(scenario())

    assert len(seen) == 1 and seen[0] is INDEX


def test_open_returns_the_frame_the_items_were_built_from():
    ctx = make_ctx()

    view, frame = LibraryBrowseView.open(ctx, INDEX)

    assert frame == view.session.frame()
    select = next(c for c in view.children if isinstance(c, LibrarySelect))
    assert [o.label for o in select.options] == frame.labels
    assert not hasattr(view, "first_frame")


def test_queue_level_click_queues_the_level_with_its_source(monkeypatch):
    queued = []

    async def queue_songs(interaction, index, triples, source):
        await interaction.response.defer()
        queued.append((source, sorted(f for _, _, f in triples)))

    monkeypatch.setattr(library_commands, "queue_songs", queue_songs)

    async def scenario():
        view = make_view()
        stub_enrichment(monkeypatch)
        clicks = Clicks(view)
        await finish(
            clicks.click(
                LibrarySelect, clicks.interaction(), label="Radiohead"
            )
        )
        await finish(clicks.click(QueueLevelButton, clicks.interaction()))
        await finish(
            clicks.click(
                LibrarySelect, clicks.interaction(), label="OK Computer"
            )
        )
        await finish(clicks.click(QueueLevelButton, clicks.interaction()))

    run(scenario())

    assert queued == [
        (
            "browse: entire discography of Radiohead",
            ["Airbag.flac", "Lucky.flac", "Zoo.flac"],
        ),
        (
            "browse: entire album Radiohead - OK Computer",
            ["Airbag.flac", "Lucky.flac"],
        ),
    ]
