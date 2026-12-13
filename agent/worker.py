"""Cascaded voice pipeline on LiveKit Agents 1.9: Deepgram STT -> voicedesk brain -> ElevenLabs TTS,
Silero VAD + LiveKit semantic turn detector, framework barge-in. One CallSession per call, so tools,
the booking guard and logging are exactly the ones the text tests exercise.

STATUS: written against the installed livekit-agents 1.9.2 and import/construct-checked by
tests/test_worker.py. NOT RUN LIVE (needs LIVEKIT_*, DEEPGRAM_API_KEY, ELEVEN_API_KEY).
Run:  uv run python -m agent.worker download-files   (once: turn-detector model)
      uv run python -m agent.worker dev"""
import asyncio
import logging
import os

from livekit.agents import Agent, AgentServer, AgentSession, JobContext, JobProcess, cli, inference, llm
from livekit.plugins import deepgram, elevenlabs, silero

from brain import config
from brain.calendar import make_calendar
from brain.conversation import CallSession
from brain.db import Store
from brain.llm import make_llm

log = logging.getLogger("voicedesk.worker")


class BrainPlaceholderLLM(llm.LLM):
    """AgentSession skips replies when it has no LLM object; ReceptionistAgent.llm_node replaces the LLM
    stage with the voicedesk brain, so this is never asked to generate."""

    def chat(self, **kwargs):
        raise NotImplementedError("voicedesk: llm_node is overridden; the brain generates replies")


class ReceptionistAgent(Agent):
    def __init__(self, call: CallSession):
        super().__init__(instructions="Replies are produced by the voicedesk brain (brain/conversation.py).")
        self.call = call

    async def llm_node(self, chat_ctx: llm.ChatContext, tools, model_settings):
        """Replace the framework LLM stage: hand the caller's final transcript to the brain and stream
        its sentences to TTS. If the framework cancels this node (barge-in), stream_turn interrupts the turn."""
        user = next((m for m in reversed(chat_ctx.messages()) if m.role == "user"), None)
        text = (user.text_content or "") if user else ""
        conf = user.transcript_confidence if user else None
        async for sentence in self.call.stream_turn(text, conf):
            yield sentence


def build_session(silence_seconds: float, vad=None) -> AgentSession:
    return AgentSession(
        stt=deepgram.STT(model="nova-3", language="en-US", interim_results=True, smart_format=True),
        llm=BrainPlaceholderLLM(),
        tts=elevenlabs.TTS(model="eleven_flash_v2_5", voice_id=os.getenv("ELEVEN_VOICE_ID", elevenlabs.tts.DEFAULT_VOICE_ID)),
        vad=vad or silero.VAD.load(),
        turn_handling={
            "turn_detection": inference.TurnDetector(),            # semantic end-of-turn, not a silence timer
            "endpointing": {"min_delay": 0.6, "max_delay": 3.0},   # long max so dictated numbers are not cut
            "interruption": {"min_duration": 0.5, "min_words": 2},  # back-channels ("mm-hm") do not interrupt
        },
        user_away_timeout=silence_seconds,
    )


def wire(session: AgentSession, call: CallSession, shutdown) -> None:
    """Connect framework events to the brain."""

    async def emit(event: dict):
        if event["type"] == "assistant":      # lines outside an llm_node turn (greeting, silence prompts)
            session.say(event["text"])
        elif event["type"] == "end":
            shutdown()
    call.emit = emit

    @session.on("conversation_item_added")
    def _item(ev):
        item = ev.item
        if getattr(item, "role", None) != "assistant":
            return
        if item.interrupted:                  # the framework committed only what was actually played
            call.interrupt(heard=item.text_content or "")
        e2e = (item.metrics or {}).get("e2e_latency")
        if e2e is not None:                   # caller stopped speaking -> first assistant audio
            call.record_playback(call.turn_idx, e2e * 1000)

    @session.on("user_state_changed")
    def _user_state(ev):
        if ev.new_state == "away":
            # back to "listening", or LiveKit never re-arms the away timer and the 2nd silence prompt never comes
            session.reset_away_timer()
            asyncio.ensure_future(call.submit_silence())

    @session.on("error")
    def _error(ev):
        """STT/TTS outage after the plugin's own retries: plain apology (if we can still speak), then end.
        ponytail: no second provider; wrap the plugin in stt.FallbackAdapter / tts.FallbackAdapter to add one."""
        err = ev.error
        if getattr(err, "recoverable", True):
            return
        log.error("voice pipeline error (%s): %s", getattr(err, "type", "?"), err)
        call.error_spoken = True  # logged outcome "error" unless a booking or message already exists
        if getattr(err, "type", "") == "stt_error":  # TTS still works
            session.say(call.lines["line_trouble"])
        shutdown()


server = AgentServer()


def prewarm(proc: JobProcess):
    proc.userdata["vad"] = silero.VAD.load()


server.setup_fnc = prewarm


@server.rtc_session()
async def entrypoint(ctx: JobContext):
    store = Store(config.DB_PATH)
    modes = config.modes()
    call = CallSession(store=store, calendar=make_calendar(store, config.BUSINESS, modes["calendar"]),
                       llm=make_llm(modes["llm"], config.BUSINESS), channel="web")
    session = build_session(config.BUSINESS["limits"]["silence_seconds"], ctx.proc.userdata.get("vad"))
    wire(session, call, lambda: session.shutdown(drain=True))  # sync; drains the goodbye first
    session.on("close", lambda _ev: asyncio.ensure_future(call.close("hangup")))
    await session.start(agent=ReceptionistAgent(call), room=ctx.room)
    await call.start()  # speaks the greeting through emit -> session.say


if __name__ == "__main__":
    cli.run_app(server)
