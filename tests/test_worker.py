"""LiveKit worker: constructed with placeholder keys (never connects), and the llm_node bridge into the brain.
The live pipeline (audio in a LiveKit room) is NOT exercised here: it needs real LiveKit/Deepgram/ElevenLabs keys."""
import asyncio

import pytest

from brain.calendar import LocalCalendar
from brain.config import BUSINESS
from brain.conversation import CallSession
from brain.offline import OfflinePolicy
from tests.conftest import MONDAY_9AM


@pytest.fixture
def keys(monkeypatch):
    for k, v in {"LIVEKIT_URL": "wss://placeholder.livekit.cloud", "LIVEKIT_API_KEY": "APIplaceholder",
                 "LIVEKIT_API_SECRET": "s" * 40, "DEEPGRAM_API_KEY": "placeholder", "ELEVEN_API_KEY": "placeholder"}.items():
        monkeypatch.setenv(k, v)


def test_session_constructs_with_the_planned_plugins(keys):
    from agent import worker

    async def go():
        s = worker.build_session(8.0)
        return s
    s = asyncio.run(go())
    assert type(s.stt).__module__.startswith("livekit.plugins.deepgram")
    assert type(s.tts).__module__.startswith("livekit.plugins.elevenlabs")
    assert type(s.vad).__module__.startswith("livekit.plugins.silero")
    assert isinstance(s.llm, worker.BrainPlaceholderLLM)


def test_llm_node_streams_the_brain_reply(store):
    from livekit.agents import llm
    from agent.worker import ReceptionistAgent

    async def go():
        call = CallSession(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS),
                           now=lambda: MONDAY_9AM)
        said = []

        async def emit(e):
            if e["type"] == "assistant":
                said.append(e["text"])
        call.emit = emit
        await call.start()
        agent = ReceptionistAgent(call)
        ctx = llm.ChatContext.empty()
        ctx.add_message(role="assistant", content="Hello")
        ctx.add_message(role="user", content="what are your opening hours")
        out = [s async for s in agent.llm_node(ctx, [], None)]
        await call.flush_events()
        return said, out
    said, out = asyncio.run(go())
    assert said and said[0].startswith("Hello, you've reached Acme")  # greeting goes out via emit -> session.say
    assert "Monday to Friday 9 AM to 6 PM, Saturday 10 AM to 2 PM" in " ".join(out)


def test_framework_interruption_event_reaches_the_core(store):
    from types import SimpleNamespace
    from agent.worker import wire

    class FakeSession:
        def __init__(self):
            self.handlers, self.said = {}, []

        def on(self, name, fn=None):
            if fn is None:
                return lambda f: self.handlers.setdefault(name, f)
            self.handlers[name] = fn

        def say(self, text):
            self.said.append(text)

    async def go():
        call = CallSession(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS),
                           now=lambda: MONDAY_9AM)
        fs = SimpleNamespace(stopped=False)
        sess = FakeSession()
        wire(sess, call, lambda: setattr(fs, "stopped", True))
        await call.start()
        await call.flush_events()
        item = SimpleNamespace(role="assistant", interrupted=True, text_content="Hello, you've",
                               metrics={"e2e_latency": 0.9})
        sess.handlers["conversation_item_added"](SimpleNamespace(item=item))
        await call.close("hangup")
        await call.flush_events()
        return call, sess, fs
    call, sess, fs = asyncio.run(go())
    assert sess.said[0].startswith("Hello, you've reached Acme")
    row = store.one("SELECT text, interrupted, t_tts_first_audio_ms FROM turns WHERE role='assistant'")
    assert row == {"text": "Hello, you've", "interrupted": 1, "t_tts_first_audio_ms": 900.0}
    assert fs.stopped


def test_stt_outage_apologises_and_ends_the_call(store):
    from types import SimpleNamespace
    from agent.worker import wire

    class FakeSession:
        def __init__(self):
            self.handlers, self.said = {}, []

        def on(self, name, fn=None):
            if fn is None:
                return lambda f: self.handlers.setdefault(name, f)
            self.handlers[name] = fn

        def say(self, text):
            self.said.append(text)

    async def go():
        call = CallSession(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS), now=lambda: MONDAY_9AM)
        sess, stopped = FakeSession(), []
        wire(sess, call, lambda: stopped.append(True))
        sess.handlers["error"](SimpleNamespace(error=SimpleNamespace(type="stt_error", recoverable=True)))
        assert not stopped  # recoverable: the framework retries
        sess.handlers["error"](SimpleNamespace(error=SimpleNamespace(type="stt_error", recoverable=False)))
        await call.close("hangup")
        return call, sess, stopped
    call, sess, stopped = asyncio.run(go())
    assert stopped and "trouble hearing you" in sess.said[-1]
    assert call.outcome == "error"


def test_two_silences_through_the_framework_events_end_the_call(store):
    from types import SimpleNamespace
    from agent.worker import wire

    class FakeSession:
        def __init__(self):
            self.handlers, self.said, self.resets = {}, [], 0

        def on(self, name, fn=None):
            if fn is None:
                return lambda f: self.handlers.setdefault(name, f)
            self.handlers[name] = fn

        def say(self, text):
            self.said.append(text)

        def reset_away_timer(self):
            self.resets += 1

    async def go():
        call = CallSession(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS), now=lambda: MONDAY_9AM)
        sess, stopped = FakeSession(), []
        wire(sess, call, lambda: stopped.append(True))
        await call.start()
        for _ in range(2):
            sess.handlers["user_state_changed"](SimpleNamespace(new_state="away"))
            await asyncio.sleep(0.05)
            await call.wait_idle()
        await call.flush_events()
        return call, sess, stopped
    call, sess, stopped = asyncio.run(go())
    assert sess.resets == 2
    assert "Are you still there?" in sess.said and any("end the call" in s for s in sess.said)
    assert stopped and call.outcome == "abandoned"
