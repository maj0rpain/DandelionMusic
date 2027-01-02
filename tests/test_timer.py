"""The inactivity Timer.

Timer.cancel() is called from inside the timer's own callback -
timeout_handler() -> udisconnect() -> timer.cancel() - so "cancel" has
to mean "drop the pending timeout" without killing the coroutine doing
the asking.
"""

import asyncio

import pytest

from config import config
from musicbot.audiocontroller import Timer
from helpers import run


@pytest.fixture(autouse=True)
def instant_timeout(monkeypatch):
    monkeypatch.setattr(config, "VC_TIMEOUT", 0)


def test_callback_runs_to_completion_when_it_cancels_its_own_timer():
    """The regression this exists for: cancelling from inside the
    callback used to raise CancelledError at the callback's next
    await, so udisconnect() tore down its state and then never
    reached voice_client.disconnect() - the bot stayed in the voice
    channel after every inactivity timeout."""
    steps = []

    async def callback():
        steps.append("start")
        timer.cancel()
        # udisconnect() awaits several times after cancelling: the
        # disconnect announcement, then the disconnect itself
        await asyncio.sleep(0)
        steps.append("after await")
        await asyncio.sleep(0)
        steps.append("disconnected")

    timer = Timer(callback)

    async def main():
        await timer.start()
        await asyncio.shield(timer._task)

    run(main())
    assert steps == ["start", "after await", "disconnected"]


def test_a_cancelled_timer_never_fires_and_can_be_started_again():
    """A timer cancelled before it fires must not run its callback.
    The second start() firing once shows the yields were enough for a
    live timer, so the cancelled one had its chance to fire too."""
    fired = []

    async def callback():
        fired.append(True)

    async def main():
        timer = Timer(callback)
        await timer.start()
        timer.cancel()
        await timer.start()
        # a live timer needs two yields: its task starting, then its
        # zero-length sleep; the rest are spare
        for _ in range(5):
            await asyncio.sleep(0)

    run(main())
    assert fired == [True]


def test_cancel_is_safe_with_no_pending_task():
    async def callback():
        pass

    async def main():
        Timer(callback).cancel()

    run(main())
