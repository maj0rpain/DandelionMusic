"""`helpers.run_process` leaves no process behind, and it is the suite's
one way to start a process.

The guard scans the code of every test module (but ``helpers.py``) for a
call that starts a process another way. Probe texts are strings, which it
does not read: what a probe starts is in the probe's process group, which
the runner kills.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import finish_process, run_process, start_process

TESTS_DIR = Path(__file__).parent

STARTERS = {
    *(
        f"subprocess.{name}"
        for name in (
            "Popen",
            "run",
            "call",
            "check_call",
            "check_output",
            "getoutput",
            "getstatusoutput",
        )
    ),
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
    "concurrent.futures.ProcessPoolExecutor",
    "concurrent.futures.process.ProcessPoolExecutor",
    "multiprocessing.Pool",
    "multiprocessing.Process",
    "multiprocessing.get_context",
    "os.fork",
    "os.popen",
    "os.posix_spawn",
    "os.system",
}

# starts a worker, which inherits its stdout; both outlive the test
WORKER_HOLDING_SCRIPT = """
import subprocess
import sys
import time

subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print("worker started", flush=True)
time.sleep(120)
"""


def _started_processes(source) -> list[tuple[int, str]]:
    """The line and dotted name of each call that starts a process."""
    tree = ast.parse(source)
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                root = a.name.split(".")[0]
                names[a.asname or root] = a.name if a.asname else root
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                names[a.asname or a.name] = f"{node.module}.{a.name}"
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            root, dot, rest = ast.unparse(node.func).partition(".")
            called = names.get(root, "") + dot + rest
            if called in STARTERS:
                found.append((node.lineno, called))
    return sorted(found)


def test_a_finished_process_gives_its_code_and_output(tmp_path):
    script = "import sys; print('out'); sys.exit('err')"
    result = run_process(
        [sys.executable, "-c", script], cwd=tmp_path, timeout=60
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        "out\n",
        "err\n",
    )


@pytest.mark.skipif(
    not hasattr(os, "killpg"), reason="process groups are POSIX only"
)
def test_a_process_that_times_out_leaves_no_worker_behind(tmp_path):
    command = [sys.executable, "-c", WORKER_HOLDING_SCRIPT]
    with start_process(command, cwd=tmp_path) as process:
        assert process.stdout.readline() == "worker started\n"
        with pytest.raises(subprocess.TimeoutExpired):
            finish_process(process, timeout=0.1)
        # reads to the end of stdout, which comes only once the worker,
        # its other holder, is gone too
        process.communicate(timeout=30)


@pytest.mark.parametrize(
    "source, called",
    [
        ("import subprocess\nsubprocess.run(c)", "subprocess.run"),
        ("import subprocess as s\ns.Popen(c)", "subprocess.Popen"),
        ("from subprocess import run as r\nr(c)", "subprocess.run"),
        ("import os.path\nos.system(c)", "os.system"),
        (
            "from concurrent import futures\nfutures.ProcessPoolExecutor()",
            "concurrent.futures.ProcessPoolExecutor",
        ),
    ],
)
def test_a_process_start_is_found_under_any_import_form(source, called):
    assert _started_processes(source) == [(2, called)]


@pytest.mark.parametrize(
    "source",
    [
        "from helpers import run\nrun(c)",
        "import subprocess\nsetattr(subprocess, 'Popen', Fake)",
        "import subprocess\nsubprocess.CalledProcessError(1, 'x')",
        "PROBE = 'import subprocess; subprocess.run(c)'",
    ],
)
def test_what_starts_no_process_is_not_flagged(source):
    assert _started_processes(source) == []


def test_every_test_starts_its_processes_through_the_runner():
    found = [
        f"{path.relative_to(TESTS_DIR)}:{line}: {called}() - use"
        " helpers.run_process"
        for path in sorted(TESTS_DIR.rglob("*.py"))
        if path.name != "helpers.py"
        for line, called in _started_processes(
            path.read_text(encoding="utf-8")
        )
    ]
    assert found == []
