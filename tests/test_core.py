"""Conversation-core behaviour: interruption/cancellation, back-channels, error recovery, adapters."""
import asyncio
from datetime import datetime

from brain.calendar import LocalCalendar
from brain.config import BUSINESS
from brain.conversation import CallSession, is_backchannel
from brain.offline import OfflinePolicy
from brain.textloop import Harness
from tests.conftest import MONDAY_9AM
from tests.helpers import ScriptedLLM, validate_history


def session(store, llm=None, **kw):
    llm = llm or OfflinePolicy(BUSINESS, stream_delay=0.05)
    return CallSession(store=store, calendar=LocalCalendar(store), llm=llm, now=lambda: MONDAY_9AM, **kw)


def text_of(msg):
    c = msg["content"]
    return c if isinstance(c, str) else " ".join(b.get("text", "") for b in c)


def test_barge_in_mid_generation_cancels_the_reply_and_records_what_was_heard(store):
    async def go():
        h = Harness(session(store))
        await h.start()
        await h.say("Book a product demo on Thursday afternoon", wait=False)
        await h.barge_in("actually, make it Friday", after_segments=2)
        return h
    h = asyncio.run(go())
    hist = h.s.history
    partial = [m for m in hist if m["role"] == "assistant" and "I have Thursday" in text_of(m)]
    assert partial and "Which time works" not in text_of(partial[0])  # 2nd sentence was never generated
    i = hist.index(partial[0])
    assert text_of(hist[i + 1]) == "actually, make it Friday"
    assert hist[i + 2]["role"] == "system" and "They heard only" in hist[i + 2]["content"]
    row = store.one("SELECT * FROM turns WHERE interrupted=1")
    assert row["role"] == "assistant" and "Which time works" not in row["text"]
    assert "Friday the 18th" in h.replies()[-1]
    assert validate_history(hist) == []


def test_barge_in_during_playback_is_append_only(store):
    async def go():
        h = Harness(session(store, llm=OfflinePolicy(BUSINESS)))
        await h.start()
        await h.say("Book a product demo on Thursday afternoon")
        before = [dict(m) for m in h.s.history]
        await h.say("the earliest please", playing=True, heard="One moment, let me")
        return h, before
    h, before = asyncio.run(go())
    assert h.s.history[: len(before)] == before  # nothing earlier was edited (preserved thinking)
    notes = [m["content"] for m in h.s.history if m["role"] == "system" and "heard only" in m["content"]]
    assert notes == ['The caller interrupted your previous reply while it was being spoken. They heard only: "One moment, let me"']
    row = store.one("SELECT text, interrupted FROM turns WHERE interrupted=1")
    assert row["text"] == "One moment, let me"


def test_backchannels_do_not_interrupt(store):
    assert is_backchannel("mm-hm") and is_backchannel("okay") and is_backchannel("yeah okay")
    assert is_backchannel("Friday")  # one word: wait for more (min_words = 2)
    assert not is_backchannel("no wait") and not is_backchannel("actually Friday")

    async def go():
        s = session(store, llm=OfflinePolicy(BUSINESS))
        events = []

        async def emit(e):
            events.append(e)
        s.emit = emit
        await s.start()
        n = s.turn_idx
        assert await s.submit_caller("mm-hm", playing=True, heard="Hello") is None
        assert await s.submit_partial("uh-huh", heard="Hello") is False
        assert s.turn_idx == n
        assert await s.submit_partial("no wait", heard="Hello") is True
        await s.flush_events()
        return events
    events = asyncio.run(go())
    assert {"type": "stop_audio"} in events


def test_refusal_discards_partial_output_and_falls_back_to_a_message(store):
    llm = ScriptedLLM([([{"type": "text", "text": "Partial that must not be kept."}], "refusal")])

    async def go():
        h = Harness(session(store, llm=llm, caller_id="0888111222"))
        await h.start()
        await h.say("something")
        await h.say("please have someone call me")
        return h
    h = asyncio.run(go())
    assert not any("must not be kept" in text_of(m) for m in h.s.history if m["role"] == "assistant")
    assert "technical problem" in h.all_text() and "passed your message on" in h.all_text()
    assert store.one("SELECT callback_phone FROM messages_left")["callback_phone"] == "0888111222"
    assert h.s.outcome == "message"


def test_slow_tool_gets_a_filler_line(store):
    class SlowCal(LocalCalendar):
        def busy(self, *a):
            import time
            time.sleep(0.3)
            return super().busy(*a)
    llm = ScriptedLLM([
        ([{"type": "tool_use", "id": "t1", "name": "check_availability",
           "input": {"service_id": "demo", "date": "2026-12-17"}}], "tool_use"),
        ([{"type": "text", "text": "I have 9 AM."}], "end_turn")])

    async def go():
        s = CallSession(store=store, calendar=SlowCal(store), llm=llm, now=lambda: MONDAY_9AM, filler_after=0.05)
        h = Harness(s)
        await h.start()
        await h.say("demo thursday")
        return h
    h = asyncio.run(go())
    assert h.replies()[-1] == "One moment, please. I have 9 AM."
    # parallel-safe shape: the tool_result went back in one user message
    assert llm.seen[1][-1]["content"][0]["type"] == "tool_result"


def test_failed_tool_returns_is_error_and_the_turn_continues(store):
    llm = ScriptedLLM([
        ([{"type": "text", "text": "Checking."},
          {"type": "tool_use", "id": "t1", "name": "check_availability", "input": {"service_id": "x", "date": "bad"}},
          {"type": "tool_use", "id": "t2", "name": "get_business_info", "input": {}}], "tool_use"),
        ([{"type": "text", "text": "Sorry about that."}], "end_turn")])

    async def go():
        h = Harness(session(store, llm=llm))
        await h.start()
        await h.say("hi")
        return h
    h = asyncio.run(go())
    results = llm.seen[1][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]  # both results in ONE user message
    assert results[0]["is_error"] is True and "is_error" not in results[1]
    assert h.replies()[-1] == "Checking. Sorry about that."
    assert store.one("SELECT error FROM tool_calls WHERE name='check_availability'")["error"]


def test_book_guard_holds_even_if_the_model_misbehaves(store):
    """The model 'decides' to book without a yes: the code guard refuses."""
    llm = ScriptedLLM([
        ([{"type": "tool_use", "id": "t1", "name": "book_appointment",
           "input": {"service_id": "demo", "start": "2026-12-17T10:00:00+02:00", "caller_name": "X Y",
                     "phone": "0888123456", "confirmed": True}}], "tool_use"),
        ([{"type": "text", "text": "Shall I book it?"}], "end_turn")])

    async def go():
        h = Harness(session(store, llm=llm))
        await h.start()
        await h.say("book me in for thursday at ten, name X Y, 0888123456")
        return h
    asyncio.run(go())
    assert store.all("SELECT * FROM bookings") == []
    assert '"not_confirmed"' in store.one("SELECT result_json FROM tool_calls")["result_json"]


def test_stream_turn_adapter_yields_sentences_and_interrupts_on_cancel(store):
    async def go():
        s = session(store)
        await s.start()
        out = []
        gen = s.stream_turn("Book a product demo on Thursday afternoon")
        async for seg in gen:
            out.append(seg)
            if len(out) == 2:
                break
        await gen.aclose()  # the pipeline cancelled the node (barge-in)
        await s.wait_idle()
        return s, out
    s, out = asyncio.run(go())
    assert out[0].startswith("One moment") and "I have Thursday" in out[1]
    assert s._pending_heard and "Which time" not in s._pending_heard


def test_max_call_length_ends_the_call(store):
    import copy
    biz = copy.deepcopy(BUSINESS)
    biz["limits"]["max_call_seconds"] = 0

    async def go():
        s = CallSession(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(biz), business=biz,
                        now=lambda: MONDAY_9AM)
        h = Harness(s)
        await h.start()
        await h.say("book a demo")
        return h
    h = asyncio.run(go())
    assert h.s.ended and "time limit" in h.replies()[-1]


def test_call_row_and_outcome_are_logged(store):
    async def go():
        h = Harness(session(store, llm=OfflinePolicy(BUSINESS)))
        await h.start()
        await h.say("what are your opening hours")
        await h.say("no thanks, bye")
        return h
    h = asyncio.run(go())
    call = store.one("SELECT * FROM calls WHERE id=?", h.s.id)
    assert call["outcome"] == "info_only" and call["ended_at"] and call["prompt_version"]
    assert call["llm_mode"] == "offline" and call["calendar_mode"] == "local"
    roles = [t["role"] for t in store.all("SELECT role FROM turns WHERE call_id=? ORDER BY idx", h.s.id)]
    assert roles[:3] == ["assistant", "caller", "assistant"]
    assert store.one("SELECT ms FROM tool_calls WHERE name='get_business_info'")["ms"] >= 0
