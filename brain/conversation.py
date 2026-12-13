"""Conversation core: one CallSession per call. Transport-independent (WebSocket demo transport,
LiveKit worker, text harness and tests all drive this same class).

History is append-only (Claude Opus 5.5 binds thinking blocks to the exact conversation prefix, so
earlier turns are never edited). What the caller actually heard after a barge-in is recorded as a
mid-conversation system note on their next turn instead of rewriting the assistant message."""
import asyncio
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import AsyncIterator, Awaitable, Callable

from .config import BUSINESS
from .db import Store, now_iso
from .prompt import PROMPT_VERSION, call_context, system_prompt
from .tools import ToolContext, run_tool, tool_schemas

log = logging.getLogger("voicedesk.core")

CALL_CONNECTED = "(call connected)"
INAUDIBLE = "(inaudible)"
NO_RESPONSE = "(no response)"
HEARD_RE = re.compile(r'They heard only: "(.*)"', re.S)
SENTENCE = re.compile(r"[.!?]+[\"')]*\s+")
MAX_ROUNDS = 6


def interrupt_note(heard: str) -> str:
    return f'The caller interrupted your previous reply while it was being spoken. They heard only: "{heard}"'


def is_backchannel(text: str, business: dict = BUSINESS) -> bool:
    """True if caller speech over the assistant should NOT interrupt it ("mm-hm", "okay", one word)."""
    words = re.findall(r"[a-z0-9'-]+", (text or "").lower())
    bc = {w.lower() for w in business["barge_in"]["backchannels"]}
    phrase = " ".join(words)
    return len(words) < business["barge_in"]["min_words"] or phrase in bc or all(w in bc for w in words)


async def _noop(_event):
    return None


class CallSession:
    def __init__(self, *, store: Store, calendar, llm, business: dict = BUSINESS, channel: str = "web",
                 caller_id: str | None = None, now: Callable[[], datetime] | None = None,
                 emit: Callable[[dict], Awaitable[None]] | None = None, filler_after: float = 0.7):
        self.id = uuid.uuid4().hex[:12]
        self.store, self.calendar, self.llm, self.business = store, calendar, llm, business
        self.channel, self.caller_id = channel, caller_id
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.emit = emit or _noop
        self.filler_after = filler_after
        self.lines, self.limits = business["lines"], business["limits"]
        self.system, self.tools = system_prompt(business), tool_schemas(business)
        self.ctx = ToolContext(store=store, calendar=calendar, business=business, call_id=self.id, now=self.now)
        self.history: list[dict] = []
        self.usage: dict[str, int] = {}  # summed API token usage (ponytail: a request cut by barge-in is billed but not counted)
        self.turn_idx = -1
        self.started = time.monotonic()
        self._task: asyncio.Task | None = None
        self._phase: str | None = None         # "llm" | "tools" while a turn runs
        self._stop_after_tools = False
        self._buf = ""                          # text not yet cut into a sentence
        self._turn_spoken = ""                  # everything emitted in the current/last assistant turn
        self._msg_spoken = ""                   # emitted from the current LLM message
        self._assistant_row: int | None = None  # turns.id of the current/last assistant turn
        self._row_done = True
        self._heard_override: str | None = None
        self._pending_heard: str | None = None  # note for the caller's next turn
        self._first_token_ms: float | None = None
        self._turn_t0 = 0.0
        self._sink: Callable[[str], None] | None = None  # LiveKit routes text here instead of emit()
        self.unclear = self.silences = 0
        self.llm_failed = self.error_spoken = self.ended = self.closed = False
        self.outcome: str | None = None
        self._outbox: asyncio.Queue = asyncio.Queue()
        self._writer: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> str:
        self.store.run("INSERT INTO calls(id,channel,caller_id,started_at,prompt_version,model,llm_mode,calendar_mode)"
                       " VALUES(?,?,?,?,?,?,?,?)", self.id, self.channel, self.caller_id, now_iso(), PROMPT_VERSION,
                       getattr(self.llm, "model", "offline-policy"), self.llm.mode, self.calendar.mode)
        self.history = [{"role": "user", "content": CALL_CONNECTED},
                        {"role": "system", "content": call_context(self.now(), self.business, self.channel,
                                                                   self.caller_id)}]
        await self._say_line(self.lines["greeting"])
        return self.lines["greeting"]

    async def close(self, reason: str = "hangup") -> str:
        if self.closed:
            return self.outcome
        self.closed = self.ended = True
        t = self._task
        if t and t is not asyncio.current_task() and not t.done():
            self.interrupt()
            await asyncio.wait([t])
        c = self.ctx
        if c.booked:
            self.outcome = "booked"
        elif c.messages:
            self.outcome = "message"
        elif self.error_spoken:
            self.outcome = "error"
        elif c.info_given or c.end_reason == "completed":
            self.outcome = "info_only"
        else:
            self.outcome = "abandoned"
        self.store.run("UPDATE calls SET ended_at=?, outcome=?, usage_json=? WHERE id=?", now_iso(), self.outcome,
                       json.dumps(self.usage), self.id)
        await self._send({"type": "end", "outcome": self.outcome, "reason": c.end_reason or reason})
        await self.flush_events()
        return self.outcome

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    async def wait_idle(self):
        while self._task and not self._task.done():
            await asyncio.wait([self._task])

    # ------------------------------------------------------------------ inputs from a transport
    async def submit_caller(self, text: str, confidence: float | None = None, heard: str | None = None,
                            playing: bool = False, t_eot_ms: float | None = None) -> asyncio.Task | None:
        """A final caller utterance. `playing`/`heard`: the client was still playing assistant audio and
        this much of it had been heard. Back-channels during playback are ignored."""
        if self.ended:
            return None
        if playing and is_backchannel(text, self.business):
            return None
        if playing or self.busy:
            self.interrupt(heard)
            await self._send({"type": "stop_audio"})
        return await self._start(self._caller_turn(text, confidence, t_eot_ms))

    async def submit_partial(self, text: str, heard: str | None = None) -> bool:
        """Interim caller speech while assistant audio plays. Returns True if it is a barge-in."""
        if self.ended or is_backchannel(text, self.business):
            return False
        if self.interrupt(heard):
            await self._send({"type": "stop_audio"})
            return True
        return False

    async def submit_silence(self) -> asyncio.Task | None:
        if self.ended or self.busy:
            return None
        return await self._start(self._silence_turn())

    def interrupt(self, heard: str | None = None) -> bool:
        """Barge-in: stop the in-flight reply (generation is cancelled; a running tool finishes first so a
        booking is never half-done) and remember what the caller actually heard."""
        active = self.busy
        if not active and heard is None:
            return False
        if active:
            if self._phase == "tools":
                self._stop_after_tools = True
            else:
                self._task.cancel()
        spoken = self._turn_spoken
        heard = spoken if heard is None else heard
        if not spoken.strip():
            return active
        self._pending_heard = heard.strip()
        if self._row_done and self._assistant_row is not None:  # turn already finished: playback was cut
            self.store.run("UPDATE turns SET text=?, interrupted=1 WHERE id=?", heard.strip(), self._assistant_row)
        else:
            self._heard_override = heard.strip()
        return True

    def record_playback(self, turn: int, first_audio_ms: float) -> None:
        """Client-measured: caller stopped speaking -> first assistant audio started."""
        self.store.run("UPDATE turns SET t_tts_first_audio_ms=? WHERE call_id=? AND idx=? AND role='assistant'",
                       float(first_audio_ms), self.id, int(turn))

    async def stream_turn(self, text: str, confidence: float | None = None) -> AsyncIterator[str]:
        """Pull-style adapter for pipelines (LiveKit llm_node): yields sentences of the reply.
        If the consumer is cancelled (barge-in), the turn is interrupted."""
        q: asyncio.Queue = asyncio.Queue()
        self._sink = q.put_nowait
        task = await self.submit_caller(text, confidence)
        if task is None:
            self._sink = None
            return
        task.add_done_callback(lambda _t: q.put_nowait(None))
        try:
            while (seg := await q.get()) is not None:
                yield seg
        finally:
            self._sink = None
            if not task.done():
                self.interrupt()

    # ------------------------------------------------------------------ turns
    async def _start(self, coro) -> asyncio.Task:
        if self._task and not self._task.done():
            await asyncio.wait([self._task])  # let a cancelled turn finish its cleanup
        self._task = asyncio.create_task(self._guarded(coro))
        return self._task

    async def _guarded(self, coro):
        try:
            await coro
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("turn crashed")
            self.error_spoken = True
            await self._say_line(self.lines["fallback_error"])
            self.llm_failed = True

    def _over_time(self) -> bool:
        return time.monotonic() - self.started >= self.limits["max_call_seconds"]

    async def _caller_turn(self, text: str, confidence: float | None, t_eot_ms: float | None):
        text = " ".join((text or "").split())[:500].replace("[", "(").replace("]", ")")
        self.silences = 0
        self._log_turn("caller", text or INAUDIBLE, confidence=confidence, t_eot_ms=t_eot_ms)
        if self._over_time():
            return await self._finish_with(self.lines["time_limit"], "time_limit")
        if self.llm_failed:  # the model is unavailable: take the caller's words as a message, then end
            if not text:
                return await self._finish_with(self.lines["goodbye"], "error")
            self.ctx.last_caller_text = text
            self._append({"role": "user", "content": text})
            args = {"text": text, "callback_phone": self.caller_id}
            result, is_err = await asyncio.to_thread(run_tool, self.ctx, "take_message", args)
            self.store.add_tool_call(self.id, self.turn_idx, "take_message", args, result, 0,
                                     result.get("error") if is_err else None)
            return await self._finish_with(self.lines["message_saved_goodbye"], "error")
        low = self.limits["unintelligible_confidence"]
        if not text or (confidence is not None and confidence < low):
            self.unclear += 1
            self._append({"role": "user", "content": INAUDIBLE})
            line = ("repeat", "rephrase", "offer_message")[min(self.unclear, 3) - 1]
            return await self._say_line(self.lines[line])
        self.unclear = 0
        self.ctx.last_caller_text = text
        self._append({"role": "user", "content": text})
        notes = []
        if self._pending_heard is not None:
            notes.append(interrupt_note(self._pending_heard))
            self._pending_heard = None
        if confidence is not None and confidence < self.limits["low_confidence"]:
            notes.append(f"Speech recognition confidence for the caller's last turn is low ({confidence:.2f}). "
                         "If it contained a name or number, read it back and ask yes or no.")
        if notes:
            self.history.append({"role": "system", "content": "\n".join(notes)})
        await self._assistant_turn()

    async def _silence_turn(self):
        self.silences += 1
        self._log_turn("caller", NO_RESPONSE)
        self._append({"role": "user", "content": NO_RESPONSE})
        if self._over_time():
            return await self._finish_with(self.lines["time_limit"], "time_limit")
        if self.silences >= 2:
            return await self._finish_with(self.lines["silence_goodbye"], "silence")
        await self._say_line(self.lines["still_there"])

    async def _finish_with(self, line: str, reason: str):
        self.ctx.ended, self.ctx.end_reason = True, self.ctx.end_reason or reason
        await self._say_line(line)
        await self.close(reason)

    async def _assistant_turn(self):
        self._begin_assistant_turn()
        failed = False
        try:
            for _ in range(MAX_ROUNDS):
                self._phase, self._msg_spoken = "llm", ""
                try:
                    res = await self.llm.complete(self.system, self.tools, self.history, self._on_text)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("LLM call failed")
                    failed = True
                    break
                for k, v in res.usage.items():
                    if isinstance(v, int):
                        self.usage[k] = self.usage.get(k, 0) + v
                self._flush()
                uses = [b for b in res.content if b.get("type") == "tool_use"]
                if res.stop_reason == "refusal" or (res.stop_reason == "max_tokens" and uses):
                    failed = True  # partial output is discarded, never executed
                    break
                self._append({"role": "assistant", "content": res.content})
                if not uses:
                    break
                self._phase = "tools"
                results = await self._run_tools(uses)
                self._append({"role": "user", "content": results})
                if self.ctx.ended or self._stop_after_tools:
                    break
            else:
                failed = True
            if failed:
                self._flush()
                self.error_spoken = self.llm_failed = True
                self._emit_text(self.lines["fallback_error"])
                self._append({"role": "assistant", "content": [{"type": "text", "text": self.lines["fallback_error"]}]})
            if self.ctx.ended and not self._turn_spoken.strip():
                self._emit_text(self.lines["goodbye"])
        except asyncio.CancelledError:
            # Barge-in during generation: keep what had been emitted of this message (append-only).
            if self._msg_spoken.strip():
                self._append({"role": "assistant", "content": [{"type": "text", "text": self._msg_spoken}]})
            elif self.history and self.history[-1]["role"] == "system":
                self.history.pop()  # a system note may not be followed by the next user turn
            self._buf = ""
            self._end_assistant_turn(interrupted=True)
            raise
        finally:
            self._phase = None
        self._end_assistant_turn(interrupted=False)
        if self.ctx.ended:
            await self.close(self.ctx.end_reason or "completed")

    async def _run_tools(self, uses: list[dict]) -> list[dict]:
        results, spoke = [], bool(self._msg_spoken.strip())
        for b in uses:
            name, args = b.get("name"), b.get("input") or {}
            t0 = time.perf_counter()
            job = asyncio.ensure_future(asyncio.to_thread(run_tool, self.ctx, name, args))
            if not spoke and name != "end_call":
                done, _ = await asyncio.wait([job], timeout=self.filler_after)
                if not done:  # slow tool: say a filler so the line is not silent
                    self._emit_text(self.lines["filler"] + " ")
                    spoke = True
            result, is_err = await job
            ms = round((time.perf_counter() - t0) * 1000, 1)
            if not is_err and name in ("get_business_info", "check_availability", "find_booking"):
                self.ctx.info_given = True
            self.store.add_tool_call(self.id, self.turn_idx, name, args, result, ms,
                                     result.get("error") if is_err else None)
            await self._send({"type": "tool", "turn": self.turn_idx, "name": name, "args": args,
                              "result": result, "is_error": is_err, "ms": ms})
            block = {"type": "tool_result", "tool_use_id": b["id"], "content": json.dumps(result)}
            if is_err:
                block["is_error"] = True
            results.append(block)
        return results

    # ------------------------------------------------------------------ text out
    async def _on_text(self, delta: str):
        if self._first_token_ms is None:
            self._first_token_ms = round((time.perf_counter() - self._turn_t0) * 1000, 1)
        self._buf += delta
        while m := SENTENCE.search(self._buf):  # stream sentence by sentence so TTS starts early
            seg, self._buf = self._buf[: m.end()], self._buf[m.end():]
            self._emit_text(seg)
        await asyncio.sleep(0)

    def _flush(self):
        if self._buf:
            seg, self._buf = self._buf, ""
            self._emit_text(seg)

    def _emit_text(self, seg: str):
        if self._turn_spoken and not self._turn_spoken[-1].isspace() and not seg[:1].isspace():
            seg = " " + seg  # keep sentences from separate messages apart
        self._turn_spoken += seg
        self._msg_spoken += seg
        if self._sink:
            self._sink(seg)
        else:
            self._fire({"type": "assistant", "turn": self.turn_idx, "text": seg})

    async def _say_line(self, line: str):
        """A fixed line spoken as its own assistant turn (greeting, reprompts, goodbyes)."""
        self._begin_assistant_turn()
        self._emit_text(line)
        self._append({"role": "assistant", "content": [{"type": "text", "text": line}]})
        self._end_assistant_turn(interrupted=False)

    # ------------------------------------------------------------------ bookkeeping
    def _append(self, msg: dict):
        last = self.history[-1] if self.history else None
        if last and last["role"] == "user" == msg["role"]:
            as_blocks = lambda c: [{"type": "text", "text": c}] if isinstance(c, str) else list(c)
            last["content"] = as_blocks(last["content"]) + as_blocks(msg["content"])
        else:
            self.history.append(msg)

    def _log_turn(self, role: str, text: str, **kw) -> int:
        self.turn_idx += 1
        cols = {"call_id": self.id, "idx": self.turn_idx, "role": role, "text": text,
                "started_at": now_iso(), "ended_at": now_iso(), "stt_confidence": kw.get("confidence"),
                "t_eot_ms": kw.get("t_eot_ms")}
        self._fire({"type": "transcript", "turn": self.turn_idx, "role": role, "text": text})
        return self.store.run(f"INSERT INTO turns({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                              *cols.values())

    def _begin_assistant_turn(self):
        self._turn_spoken = self._msg_spoken = self._buf = ""
        self._first_token_ms, self._heard_override, self._stop_after_tools = None, None, False
        self._turn_t0 = time.perf_counter()
        self.turn_idx += 1
        self._assistant_row = self.store.run(
            "INSERT INTO turns(call_id,idx,role,text,started_at) VALUES(?,?,?,?,?)",
            self.id, self.turn_idx, "assistant", "", now_iso())
        self._row_done = False
        self._fire({"type": "state", "state": "thinking", "turn": self.turn_idx})

    def _end_assistant_turn(self, interrupted: bool):
        heard = self._heard_override
        text = heard if heard is not None else self._turn_spoken.strip()
        self.store.run("UPDATE turns SET text=?, ended_at=?, interrupted=?, t_llm_first_token_ms=? WHERE id=?",
                       text, now_iso(), int(interrupted or heard is not None), self._first_token_ms,
                       self._assistant_row)
        self._row_done = True
        self._fire({"type": "turn_end", "turn": self.turn_idx, "interrupted": interrupted})

    def _fire(self, event: dict):
        """Queue an event for the transport without blocking the turn; one writer keeps the order."""
        self._outbox.put_nowait(event)
        if self._writer is None or self._writer.done():
            self._writer = asyncio.get_running_loop().create_task(self._drain())

    async def _send(self, event: dict):
        self._fire(event)

    async def _drain(self):
        while not self._outbox.empty():
            event = self._outbox.get_nowait()
            try:
                await self.emit(event)
            except Exception:  # a closed socket must never break the conversation core
                log.debug("emit failed", exc_info=True)

    async def flush_events(self):
        while self._writer and not self._writer.done():
            await asyncio.wait([self._writer])
