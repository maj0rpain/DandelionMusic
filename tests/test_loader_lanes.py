"""The two extraction lanes are independent, on the real workers.

The scenarios run one after another in the lifecycle probe (see the
conftest's `lifecycle` fixture), on the lanes of its real loader.init(),
each holding a lane with a picklable blocker that waits on a flag file.
"""

import pytest

from musicbot import loader


def _completed(scenario: dict) -> dict:
    assert scenario["raised"] is None, scenario["raised"]
    return scenario


@pytest.fixture(scope="module")
def independence(lifecycle):
    return _completed(lifecycle["load_held"])


@pytest.fixture(
    scope="module",
    params=list(loader.Lane),
)
def crash(request, lifecycle):
    return _completed(lifecycle[f"{request.param}_killed"])


def test_a_preload_completes_while_the_load_lane_is_held(independence):
    assert independence["preload"] in ("extracted", "failed")
    assert independence["probe_ran"] is True


def test_the_held_load_lane_call_finishes_once_the_flag_exists(independence):
    assert (independence["still_blocked"], independence["released"]) == (
        True,
        "released",
    )


def test_a_killed_lane_breaks_and_its_next_call_succeeds_after_rebuild(crash):
    assert (crash["broke"], crash["killed_next_ok"]) == (True, True)


def test_the_other_lane_keeps_its_in_flight_call_and_next_call(crash):
    assert (
        crash["in_flight_untouched"],
        crash["in_flight_result"],
        crash["other_next_ok"],
    ) == (True, "released", True)
