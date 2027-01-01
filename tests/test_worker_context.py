"""The extraction worker's loop and admitted link, driven through the
worker context's public functions."""

import asyncio
import sys

import pytest

from musicbot import loader, worker_context
from musicbot.yt_dlp_plugins.extractor import discord, suno

from helpers import REPO_ROOT, imported_names, imported_roots
from message_link_fakes import LINK


async def _answer():
    return 42


def test_run_returns_the_coroutines_result(worker_loop):
    assert worker_context.run(_answer(), timeout=5) == 42


def test_run_raises_what_the_coroutine_raised(worker_loop):
    async def fail():
        raise KeyError("odd")

    with pytest.raises(KeyError, match="odd"):
        worker_context.run(fail(), timeout=5)


def test_a_coroutine_outlasting_its_timeout_raises_timeout_error(worker_loop):
    with pytest.raises(TimeoutError):
        worker_context.run(asyncio.Event().wait(), timeout=0.01)


def test_run_before_start_names_the_missing_start():
    with pytest.raises(RuntimeError, match="worker context is not started"):
        worker_context.run(_answer(), timeout=5)


def test_run_after_close_names_the_missing_start():
    worker_context.start()
    worker_context.close()
    with pytest.raises(RuntimeError, match="worker context is not started"):
        worker_context.run(_answer(), timeout=5)


def test_a_second_start_is_refused_and_keeps_the_first_loop(worker_loop):
    with pytest.raises(RuntimeError, match="already started"):
        worker_context.start()
    assert worker_context.run(_answer(), timeout=5) == 42


def test_close_does_nothing_when_not_started():
    worker_context.close()
    worker_context.close()


def test_run_works_again_after_a_close_and_a_start(worker_loop):
    worker_context.close()
    worker_context.start()
    assert worker_context.run(_answer(), timeout=5) == 42


def test_the_admitted_link_is_held_only_inside_the_block():
    before = worker_context.admitted_link()
    with worker_context.admitting(LINK):
        inside = worker_context.admitted_link()
    after = worker_context.admitted_link()
    assert (before, inside, after) == (None, LINK, None)


def test_the_admitted_link_is_cleared_when_the_block_raises():
    with pytest.raises(KeyError):
        with worker_context.admitting(LINK):
            raise KeyError("odd")
    assert worker_context.admitted_link() is None


def test_admitting_none_admits_nothing():
    with worker_context.admitting(None):
        assert worker_context.admitted_link() is None


def test_the_module_imports_only_the_standard_library():
    assert imported_roots(worker_context) <= sys.stdlib_module_names


@pytest.mark.parametrize("module", [loader, discord, suno])
def test_the_loader_and_both_plugins_import_it_at_module_level(module):
    names = imported_names(module, module_level_only=True)
    assert "musicbot.worker_context" in names


def _loader_imports(module):
    return {
        name
        for name in imported_names(module)
        if name.startswith("musicbot.loader")
    }


def test_the_plugins_take_no_loop_from_the_loader():
    assert _loader_imports(suno) == set()
    assert _loader_imports(discord) == {
        "musicbot.loader",
        "musicbot.loader.admits_link",
    }


def test_no_other_module_of_the_bot_drives_a_loop_by_hand():
    sources = [REPO_ROOT / "run.py", *(REPO_ROOT / "musicbot").rglob("*.py")]
    driving = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in sources
        if "run_until_complete" in path.read_text(encoding="utf-8")
    ]
    assert driving == ["musicbot/worker_context.py"]
