"""Importing musicbot changes no process-global state; the loader's
process-wide setup happens only through its explicit init()/shutdown().

The checks read their values from five probes, each run in fresh
interpreters of its own, so modules a previous test imported - and state a
previous test set up - cannot hide what a bare import does.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from config.config import ENV_ALIASES, Config

from helpers import REPO_ROOT

IMPORT_PROBE = """
import asyncio
import atexit
import json
import multiprocessing
import multiprocessing.context
import sys

# logging, multiprocessing.util, certifi (through yt_dlp) and sqlalchemy
# (its weakref.finalize registers weakref's exit handler) each register
# an exit handler of their own when imported; take them first so what
# is left to count is what musicbot registers
import logging
import multiprocessing.util
import sqlalchemy
import yt_dlp

stdout, stderr = sys.stdout, sys.stderr
baseline_callbacks = atexit._ncallbacks()

loops_constructed = 0
construct_loop = asyncio.BaseEventLoop.__init__


def count_and_construct_loop(self, *args, **kwargs):
    global loops_constructed
    loops_constructed += 1
    construct_loop(self, *args, **kwargs)


asyncio.BaseEventLoop.__init__ = count_and_construct_loop

import musicbot
import musicbot.loader
import musicbot.audiocontroller
from musicbot import library, linkutils, loader
from config import config

index = library.current()

print(json.dumps({
    "stdout_untouched": sys.stdout is stdout,
    "stderr_untouched": sys.stderr is stderr,
    "atexit_callbacks": atexit._ncallbacks() - baseline_callbacks,
    "pools_built": bool(loader._pools),
    "sessions": len(linkutils._sessions),
    "loops_constructed": loops_constructed,
    "children": len(multiprocessing.active_children()),
    "spawn_process_is_stdlib": (
        multiprocessing.get_context("spawn").Process
        is multiprocessing.context.SpawnProcess
    ),
    "bot_loaded": "musicbot.bot" in sys.modules,
    "env_path": config._env_path,
    "library_index": {
        "truthy": bool(index),
        "root_is_none": index.root is None,
        "generation": index.generation,
    },
}))
"""

LIFECYCLE_PROBE = """
import asyncio
import json
import multiprocessing
import os
import time
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from config import config
from musicbot import loader
from musicbot.song import Song
from musicbot.urltext import SiteTypes

LOAD, PRELOAD = loader.Lane.LOAD, loader.Lane.PRELOAD


async def answer():
    return True


def worker_state_is_set():
    from musicbot import loader, worker_context

    runs_coroutines = worker_context.run(answer(), timeout=5)
    return runs_coroutines and loader._downloader is not None


def worker_stdio_is_wrapped():
    import sys

    from musicbot import stdio

    return {
        "stdout": isinstance(sys.stdout, stdio.OutputWrapper),
        "stderr": isinstance(sys.stderr, stdio.OutputWrapper),
    }


def env_path():
    return config._env_path


async def _observe_call(call):
    try:
        await call()
    except Exception as e:
        raised = type(e).__name__
        is_runtime_error = isinstance(e, RuntimeError)
    else:
        raised, is_runtime_error = None, False
    return {
        "raised": raised,
        "is_runtime_error": is_runtime_error,
        "default_executor_unused": (
            asyncio.get_running_loop()._default_executor is None
        ),
    }


def calls_without_worker():
    return {
        "load_song": asyncio.run(
            _observe_call(
                lambda: loader.load_song("https://example.com/a.mp3")
            )
        ),
        "search_youtube": asyncio.run(
            _observe_call(lambda: loader.search_youtube("a song"))
        ),
    }


# The lane scenarios hold a lane with a picklable blocker that waits on
# a flag file. Each has its own files, so releasing one scenario's
# blocker cannot release another's.


def block(flag, started):
    Path(started).write_text("x")
    deadline = time.monotonic() + 90
    while not os.path.exists(flag) and time.monotonic() < deadline:
        time.sleep(0.02)
    return "released"


def ping():
    return os.getpid()


def scenario_files(name):
    return Path.cwd() / f"{name}.flag", Path.cwd() / f"{name}.started"


async def hold(lane, flag, started):
    task = asyncio.ensure_future(
        loader._run_sync(lane, block, str(flag), str(started))
    )
    while not started.exists():
        if task.done():
            task.result()  # raises: the blocker never started
        await asyncio.sleep(0.02)
    return task


async def kill(lane):
    try:
        loader._pools[lane].submit(os._exit, 1).result()
    except BrokenProcessPool:
        return True
    return False


def other(lane):
    return PRELOAD if lane == LOAD else LOAD


async def preload_while_load_held():
    flag, started = scenario_files("load_held")
    try:
        blocker = await hold(LOAD, flag, started)
        song = Song(SiteTypes.YT_DLP, "https://example.invalid/a")
        result = await asyncio.wait_for(loader.preload(song), 60)
        probe_pid = await asyncio.wait_for(loader._run_sync(PRELOAD, ping), 60)
        still_blocked = not blocker.done()
    finally:
        flag.write_text("go")
    return {
        "preload": result.value,
        "probe_ran": isinstance(probe_pid, int),
        "still_blocked": still_blocked,
        "released": await asyncio.wait_for(blocker, 60),
    }


async def kill_while_other_held(killed):
    held = other(killed)
    flag, started = scenario_files(f"{killed}_killed")
    try:
        blocker = await hold(held, flag, started)
        broke = await kill(killed)
        killed_next = await asyncio.wait_for(
            loader._run_sync(killed, ping), 60
        )
        other_blocked = not blocker.done()
    finally:
        flag.write_text("go")
    return {
        "broke": broke,
        "killed_next_ok": isinstance(killed_next, int),
        "in_flight_untouched": other_blocked,
        "in_flight_result": await asyncio.wait_for(blocker, 60),
        "other_next_ok": isinstance(
            await asyncio.wait_for(loader._run_sync(held, ping), 60), int
        ),
    }


def observe_scenario(scenario):
    # recorded, not raised: the lifecycle reads and the other scenarios
    # still report their own results
    try:
        return {"raised": None, **asyncio.run(scenario)}
    except Exception as e:
        return {"raised": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    before_init = calls_without_worker()
    loader.shutdown()  # safe without a prior init()
    loader.init()
    stdio_after_init = worker_stdio_is_wrapped()
    worker_ready = all(
        loader._pools[lane].submit(worker_state_is_set).result()
        for lane in loader.Lane
    )
    worker_stdios = [
        loader._pools[lane].submit(worker_stdio_is_wrapped).result()
        for lane in loader.Lane
    ]
    worker_stdio = (
        worker_stdios[0]
        if all(w == worker_stdios[0] for w in worker_stdios)
        else worker_stdios
    )
    worker_env_paths = {
        lane.value: loader._pools[lane].submit(env_path).result()
        for lane in loader.Lane
    }
    children_after_init = len(multiprocessing.active_children())
    loader.init()
    children_after_second_init = len(multiprocessing.active_children())
    run_sync_reaches_worker = asyncio.run(
        loader._run_sync(loader.Lane.PRELOAD, worker_state_is_set)
    )
    load_held = observe_scenario(preload_while_load_held())
    load_killed = observe_scenario(kill_while_other_held(LOAD))
    preload_killed = observe_scenario(kill_while_other_held(PRELOAD))
    loader.shutdown()
    children_after_shutdown = len(multiprocessing.active_children())
    after_shutdown = calls_without_worker()
    loader.shutdown()  # and a second time
    print(json.dumps({
        "before_init": before_init,
        "after_shutdown": after_shutdown,
        "run_sync_reaches_worker": run_sync_reaches_worker,
        "worker_ready": worker_ready,
        "stdio_after_init": stdio_after_init,
        "worker_stdio": worker_stdio,
        "children_after_init": children_after_init,
        "children_after_second_init": children_after_second_init,
        "children_after_shutdown": children_after_shutdown,
        "env_path": env_path(),
        "worker_env_paths": worker_env_paths,
        "load_held": load_held,
        "load_killed": load_killed,
        "preload_killed": preload_killed,
    }))
"""


ENTRYPOINT_PROBE = """
import json
import runpy
import sys
import warnings

from musicbot import dependencies, stdio
from musicbot.bot import MusicBot

dependency_probes = []
# a key other than raised left None: run was never reached
seen = {
    "raised": None,
    "wrapped_at_run": None,
    "dependency_probes_before_run": None,
}


def wrapped_streams():
    return {
        "stdout": isinstance(sys.stdout, stdio.OutputWrapper),
        "stderr": isinstance(sys.stderr, stdio.OutputWrapper),
    }


def record_dependency_probe():
    dependency_probes.append(wrapped_streams())


def run_without_connecting(self, *args, **kwargs):
    # by now discord.py would build its logging handler on sys.stderr
    seen["wrapped_at_run"] = wrapped_streams()
    seen["dependency_probes_before_run"] = list(dependency_probes)


# the network and the ffmpeg binary are the boundaries stubbed here
MusicBot.run = run_without_connecting
dependencies.check_dependencies = record_dependency_probe
# on 3.13 a loop-needing call with no current loop only warns; 3.14
# raises, so a warning here is the 3.14 crash
with warnings.catch_warnings():
    # only the no-loop warning: 3.14 deprecates other asyncio calls
    # discord.py makes while the bot is built
    warnings.filterwarnings(
        "error", "There is no current event loop", DeprecationWarning
    )
    try:
        runpy.run_module("musicbot", run_name="__main__")
    except Exception as e:
        seen["raised"] = f"{type(e).__name__}: {e}"
print(json.dumps(seen))
"""


ASSET_PROBE = """
import json
import sys

sys.argv[0] = {argv0!r}

import musicbot

already_imported = "musicbot.audiocontroller" in sys.modules

from musicbot.audiocontroller import asset

print(json.dumps({{
    "controller_already_imported": already_imported,
    "asset": asset("disconnect.mp3"),
}}))
"""


# Run first in every probe, before anything imports config: config.config
# does `from dotenv import find_dotenv`, so the stub must already be on
# dotenv when it does. At module level, so a spawn worker re-importing
# the probe file runs it too.
NO_DOTENV_PRELUDE = """\
import os
import dotenv

dotenv.find_dotenv = lambda *a, **kw: os.devnull
"""


def _run_in_fresh_interpreter(cwd: Path, script: str, as_file=False):
    # without the settings exported in the shell that runs pytest, and
    # with find_dotenv stubbed to os.devnull by NO_DOTENV_PRELUDE - a
    # probe run as a file, and each worker it spawns, would otherwise
    # find the developer's real .env by walking up from config/config.py
    leaked = {*Config.as_dict(), *ENV_ALIASES}
    env = {k: v for k, v in os.environ.items() if k not in leaked}
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")])
    )
    script = NO_DOTENV_PRELUDE + textwrap.dedent(script)
    if as_file:
        # spawn workers re-import the parent's main module, which -c
        # does not leave them to find
        probe = cwd / "probe.py"
        probe.write_text(script)
        command = [sys.executable, str(probe)]
    else:
        command = [sys.executable, "-c", script]
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _observed(result) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def import_result(tmp_path_factory):
    return _run_in_fresh_interpreter(
        tmp_path_factory.mktemp("import"), IMPORT_PROBE
    )


@pytest.fixture(scope="module")
def entrypoint(tmp_path_factory):
    return _observed(
        _run_in_fresh_interpreter(
            tmp_path_factory.mktemp("entrypoint"), ENTRYPOINT_PROBE
        )
    )


def test_importing_musicbot_exits_cleanly_with_empty_stderr(import_result):
    assert (import_result.returncode, import_result.stderr) == (0, "")


def test_importing_musicbot_does_not_load_the_bot(import_result):
    assert _observed(import_result)["bot_loaded"] is False


def test_importing_musicbot_leaves_stdout_and_stderr_alone(import_result):
    observed = _observed(import_result)
    assert (observed["stdout_untouched"], observed["stderr_untouched"]) == (
        True,
        True,
    )


def test_importing_musicbot_registers_no_exit_handlers(import_result):
    assert _observed(import_result)["atexit_callbacks"] == 0


def test_importing_musicbot_builds_no_process_pool(import_result):
    assert _observed(import_result)["pools_built"] is False


def test_importing_musicbot_opens_no_http_session(import_result):
    assert _observed(import_result)["sessions"] == 0


def test_the_current_library_index_is_empty_before_any_build(import_result):
    assert _observed(import_result)["library_index"] == {
        "truthy": False,
        "root_is_none": True,
        "generation": 0,
    }


def test_importing_musicbot_creates_no_event_loop(import_result):
    assert _observed(import_result)["loops_constructed"] == 0


def test_importing_musicbot_spawns_no_process(import_result):
    assert _observed(import_result)["children"] == 0


def test_importing_musicbot_leaves_the_spawn_process_class_alone(
    import_result,
):
    assert _observed(import_result)["spawn_process_is_stdlib"] is True


def test_entrypoint_wraps_stdout_and_stderr_before_running_the_bot(
    entrypoint,
):
    assert entrypoint["wrapped_at_run"] == {"stdout": True, "stderr": True}


def test_entrypoint_probes_dependencies_on_wrapped_streams_before_running(
    entrypoint,
):
    assert entrypoint["dependency_probes_before_run"] == [
        {"stdout": True, "stderr": True}
    ]


@pytest.mark.parametrize(
    "argv0",
    ["-m", str(REPO_ROOT / "musicbot" / "__main__.py")],
    ids=["-m", "__main__.py"],
)
def test_the_asset_path_is_the_repository_file_whatever_argv0_is(
    tmp_path, argv0
):
    observed = _observed(
        _run_in_fresh_interpreter(tmp_path, ASSET_PROBE.format(argv0=argv0))
    )
    assert observed["controller_already_imported"] is False
    disconnect_sound = REPO_ROOT / "assets" / "disconnect.mp3"
    assert disconnect_sound.is_file()
    assert Path(observed["asset"]) == disconnect_sound


def test_music_bot_can_be_built_with_no_current_event_loop(entrypoint):
    assert entrypoint["raised"] is None


def test_loader_lifecycle_init_readies_the_worker(lifecycle):
    assert lifecycle["worker_ready"] is True


def test_loader_lifecycle_init_leaves_stdout_and_stderr_unwrapped(lifecycle):
    assert lifecycle["stdio_after_init"] == {"stdout": False, "stderr": False}


def test_loader_lifecycle_worker_wraps_its_own_stdout_and_stderr(lifecycle):
    assert lifecycle["worker_stdio"] == {"stdout": True, "stderr": True}


def test_loader_lifecycle_second_init_spawns_no_second_worker(lifecycle):
    assert (
        lifecycle["children_after_init"],
        lifecycle["children_after_second_init"],
    ) == (2, 2)


def test_loader_lifecycle_shutdown_leaves_no_children(lifecycle):
    assert lifecycle["children_after_shutdown"] == 0


@pytest.mark.parametrize("when", ["before_init", "after_shutdown"])
@pytest.mark.parametrize("call", ["load_song", "search_youtube"])
def test_loader_lifecycle_call_outside_init_raises_loader_not_running(
    lifecycle, when, call
):
    observed = lifecycle[when][call]
    assert (observed["raised"], observed["is_runtime_error"]) == (
        "LoaderNotRunning",
        True,
    )


@pytest.mark.parametrize("when", ["before_init", "after_shutdown"])
@pytest.mark.parametrize("call", ["load_song", "search_youtube"])
def test_loader_lifecycle_call_outside_init_uses_no_thread_pool(
    lifecycle, when, call
):
    assert lifecycle[when][call]["default_executor_unused"] is True


def test_loader_lifecycle_run_sync_reaches_the_worker_after_init(lifecycle):
    assert lifecycle["run_sync_reaches_worker"] is True


# The worker's exit, run in the probe's own process. Its handler is
# registered first, so it runs last: after the worker's teardown, which
# itself runs after the Discord extractor's handler.
WORKER_EXIT_PROBE = """
import asyncio
import atexit
import json

seen = {"client_closed_on_a_running_loop": False}
sessions = []


async def answer():
    return True


def report():
    from musicbot import worker_context

    try:
        worker_context.run(answer(), timeout=5)
    except RuntimeError as e:
        seen["run_after_exit"] = str(e)
    else:
        seen["run_after_exit"] = "no error"
    seen["sessions_closed"] = [s.closed for s in sessions]
    print(json.dumps(seen), flush=True)


atexit.register(report)

from musicbot import linkutils, loader, worker_context
from musicbot.yt_dlp_plugins.extractor import discord


class FakeClient:
    def __init__(self, loop):
        pass

    async def static_login(self, token):
        pass

    async def get_message(self, channel_id, message_id):
        return {"author": {"username": "alice"}, "attachments": []}

    async def close(self):
        # resumes only on a loop that still runs callbacks
        await asyncio.sleep(0)
        seen["client_closed_on_a_running_loop"] = True


discord.HTTPClient = FakeClient
loader._init_worker()
sessions.extend(linkutils._sessions.values())
LINK = "https://discord.com/channels/1/22/333"
with worker_context.admitting(LINK):
    discord.DiscordAttachmentsIE()._real_extract(LINK)
"""

FAILING_SESSION_CLOSE = """
import aiohttp


async def fail_to_close(self):
    raise OSError("close failed")


aiohttp.ClientSession.close = fail_to_close
"""


@pytest.fixture(scope="module")
def worker_exit(tmp_path_factory):
    return _run_in_fresh_interpreter(
        tmp_path_factory.mktemp("worker_exit"), WORKER_EXIT_PROBE
    )


def test_worker_exit_is_clean(worker_exit):
    assert (worker_exit.returncode, worker_exit.stderr) == (0, "")


def test_worker_exit_closes_the_discord_client_while_the_loop_runs(
    worker_exit,
):
    assert _observed(worker_exit)["client_closed_on_a_running_loop"] is True


def test_worker_exit_leaves_no_http_session_open(worker_exit):
    assert _observed(worker_exit)["sessions_closed"] == [True]


def test_worker_exit_closes_the_worker_context(worker_exit):
    after = _observed(worker_exit)["run_after_exit"]
    assert "worker context is not started" in after


def test_worker_exit_closes_the_context_when_the_session_close_raises(
    tmp_path,
):
    observed = _observed(
        _run_in_fresh_interpreter(
            tmp_path, WORKER_EXIT_PROBE + FAILING_SESSION_CLOSE
        )
    )
    assert observed["sessions_closed"] == [False]
    assert "worker context is not started" in observed["run_after_exit"]


@pytest.mark.parametrize("as_file", [True, False], ids=["file", "-c"])
def test_probe_and_its_workers_resolve_no_dotenv(request, as_file):
    # each case asks only for its own probe's run
    if as_file:
        observed = request.getfixturevalue("lifecycle")
        assert observed["worker_env_paths"] == {
            "load": os.devnull,
            "preload": os.devnull,
        }
    else:
        observed = _observed(request.getfixturevalue("import_result"))
    assert observed["env_path"] == os.devnull
