"""The extraction worker's own state: its event loop, which the loader
and both yt-dlp extractor plugins run every worker coroutine through, and
the one message link admitted for the load it is running.

Imports only the standard library, so the loader and the plugins can
import it at module level. Importing it creates no loop."""

import asyncio
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, Optional

_loop: Optional[asyncio.AbstractEventLoop] = None
_admitted_link: Optional[str] = None


def start() -> None:
    """Creates the worker's event loop. Raises `RuntimeError` when the
    context is already started."""
    global _loop
    if _loop is not None:
        raise RuntimeError("the worker context is already started")
    _loop = asyncio.new_event_loop()


def run(coro: Coroutine, *, timeout: Optional[float] = None) -> Any:
    """Runs `coro` to completion on the worker's loop: returns its
    result or raises what it raised. Outlasting `timeout` seconds raises
    `TimeoutError`; `None` sets no limit. Raises `RuntimeError` when the
    context is not started."""
    if _loop is None:
        # never awaited otherwise, which Python warns about
        coro.close()
        raise RuntimeError(
            "the worker context is not started: start() has not been"
            " called or close() already ran"
        )
    return _loop.run_until_complete(asyncio.wait_for(coro, timeout))


def close() -> None:
    """Closes the worker's loop. Does nothing when not started."""
    global _loop
    if _loop is None:
        return
    _loop.close()
    _loop = None


@contextmanager
def admitting(link: Optional[str]) -> Iterator[None]:
    """Holds `link` (a message link, or `None`) as the admitted link for
    the block, and clears it on leaving, also when the block raises."""
    global _admitted_link
    _admitted_link = link
    try:
        yield
    finally:
        _admitted_link = None


def admitted_link() -> Optional[str]:
    """The link held by `admitting`, `None` outside its block."""
    return _admitted_link
