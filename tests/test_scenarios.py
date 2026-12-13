"""Text-mode scenario suite (A8): >= 20 scripted calls, no audio, no paid calls. Each asserts outcomes."""
import asyncio

import pytest

from brain.db import Store
from brain.textloop import Harness, check_expectations, load_scenarios, make_session, run_scenario
from tests.helpers import validate_history

SCENARIOS = load_scenarios()


def test_suite_has_at_least_20_scenarios_covering_both_directions():
    assert len(SCENARIOS) >= 20
    assert all("bookings" in s["expect"] for s in SCENARIOS)  # every call states whether it must book
    assert sum(s["expect"]["bookings"] > 0 for s in SCENARIOS) >= 5
    assert sum(s["expect"]["bookings"] == 0 for s in SCENARIOS) >= 10


@pytest.mark.parametrize("spec", SCENARIOS, ids=[s["file"] for s in SCENARIOS])
def test_scenario(spec, tmp_path):
    store = Store(tmp_path / "s.db")
    result = asyncio.run(run_scenario(spec, store))
    assert check_expectations(spec, result) == [], result["replies"]


@pytest.mark.parametrize("spec", SCENARIOS, ids=[s["file"] for s in SCENARIOS])
def test_history_stays_valid_for_the_messages_api(spec, tmp_path):
    async def go():
        h = Harness(make_session(Store(tmp_path / "h.db"), spec))
        await h.start()
        for step in spec["steps"]:
            if h.s.ended:
                break
            if "say" in step:
                await h.say(step["say"], confidence=step.get("confidence"), wait=not step.get("no_wait"))
            elif "barge_in" in step:
                await h.barge_in(step["barge_in"], step.get("after_segments", 1), step.get("heard_chars"))
            elif "silence" in step:
                await h.s.submit_silence()
                await h.settle()
        await h.settle()
        return h.s.history
    assert validate_history(asyncio.run(go())) == []


def test_two_callers_race_for_the_same_slot_through_the_full_core(tmp_path):
    """Both callers are offered 12 PM Thursday and both say yes at the same moment."""
    store = Store(tmp_path / "race.db")
    spec = {"name": "race", "now": "2026-12-14T09:00:00+02:00"}

    async def go():
        hs = [Harness(make_session(store, spec)) for _ in range(2)]
        for i, h in enumerate(hs):
            await h.start()
            for line in ("Book a product demo on Thursday afternoon", "the first one",
                         f"my name is Racer {'AB'[i]}", "0888 123 45" + str(i)):
                await h.say(line)
        await asyncio.gather(*(h.say("yes") for h in hs))
        return hs
    hs = asyncio.run(go())
    assert len(store.all("SELECT * FROM bookings WHERE status='active'")) == 1
    texts = sorted(h.replies()[-1] for h in hs)
    assert any("You're booked" in t for t in texts)
    assert any("just been taken" in t for t in texts)
