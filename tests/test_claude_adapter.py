"""The REAL Claude adapter, driven through the installed anthropic SDK with a stubbed HTTP transport
(no key, no network). Verifies the request shapes we send and that a full tool-calling turn works."""
import asyncio
import json

import anthropic
import httpx2

from brain.calendar import LocalCalendar
from brain.conversation import CallSession
from brain.llm import ClaudeLLM, strip_before_fallback
from brain.textloop import Harness
from tests.conftest import MONDAY_9AM


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def message(blocks, stop_reason):
    evs = [{"type": "message_start", "message": {
        "id": "msg_stub", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 50, "output_tokens": 1}}}]
    for i, b in enumerate(blocks):
        if b["type"] == "thinking":
            evs += [{"type": "content_block_start", "index": i, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                    {"type": "content_block_delta", "index": i, "delta": {"type": "signature_delta", "signature": b["signature"]}}]
        elif b["type"] == "text":
            evs.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
            for piece in b["pieces"]:
                evs.append({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": piece}})
        elif b["type"] == "tool_use":
            evs += [{"type": "content_block_start", "index": i, "content_block": {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}},
                    {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": json.dumps(b["input"])}}]
        evs.append({"type": "content_block_stop", "index": i})
    evs += [{"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": 20}},
            {"type": "message_stop"}]
    return sse(*evs)


class Stub:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append({"url": str(request.url), "headers": dict(request.headers),
                              "body": json.loads(request.content)})
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=self.responses.pop(0))


def client_for(stub):
    return anthropic.AsyncAnthropic(api_key="test-key-not-real", max_retries=0,
                                    http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(stub)))


def run_call(stub, store, lines):
    async def go():
        s = CallSession(store=store, calendar=LocalCalendar(store), llm=ClaudeLLM(client=client_for(stub)),
                        now=lambda: MONDAY_9AM)
        h = Harness(s)
        await h.start()
        for line in lines:
            await h.say(line)
        await h.s.close("hangup")
        return h
    return asyncio.run(go())


def test_tool_calling_turn_request_shapes(store):
    stub = Stub([
        message([{"type": "thinking", "signature": "sig-abc"},
                 {"type": "text", "pieces": ["One moment, ", "let me check. "]},
                 {"type": "tool_use", "id": "toolu_01", "name": "check_availability",
                  "input": {"service_id": "demo", "date": "2026-12-17", "part_of_day": "afternoon"}}], "tool_use"),
        message([{"type": "text", "pieces": ["I have Thursday the 17th at 12 PM. ", "Which time works?"]}], "end_turn"),
    ])
    h = run_call(stub, store, ["I'd like a product demo on Thursday afternoon"])
    assert h.replies()[-1] == "One moment, let me check. I have Thursday the 17th at 12 PM. Which time works?"

    r1, r2 = stub.requests
    assert r1["url"].endswith("/v1/messages")
    assert "server-side-fallback-2026-07-01" in r1["headers"]["anthropic-beta"]
    assert r1["headers"]["anthropic-version"]
    b = r1["body"]
    assert b["model"] == "claude-opus-5-5" and b["stream"] is True and b["max_tokens"] == 16000
    assert b["output_config"] == {"effort": "low"} and b["fallbacks"] == "default"
    for forbidden in ("temperature", "top_p", "top_k", "thinking", "tool_choice"):
        assert forbidden not in b  # Opus 5.5: always-on thinking, no sampling params, auto tool choice
    assert b["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Current local date" not in b["system"][0]["text"]  # volatile data stays out of the cached prefix
    assert all(t["strict"] is True and t["input_schema"]["additionalProperties"] is False for t in b["tools"])
    msgs = b["messages"]
    assert msgs[0] == {"role": "user", "content": "(call connected)"}
    assert msgs[1]["role"] == "system" and "Current local date and time: Monday 2026-12-14" in msgs[1]["content"]
    assert msgs[-1] == {"role": "user", "content": "I'd like a product demo on Thursday afternoon"}

    m2 = r2["body"]["messages"]
    asst, results = m2[-2], m2[-1]
    assert asst["role"] == "assistant"
    assert asst["content"][0]["type"] == "thinking" and asst["content"][0]["signature"] == "sig-abc"  # passed back unchanged
    assert asst["content"][2]["type"] == "tool_use" and asst["content"][2]["id"] == "toolu_01"
    assert results["role"] == "user" and results["content"][0]["tool_use_id"] == "toolu_01"
    payload = json.loads(results["content"][0]["content"])
    assert payload["slots"][0]["start"] == "2026-12-17T12:00:00+02:00"
    assert m2[: len(msgs)] == msgs  # append-only: the earlier prefix is byte-for-byte the same
    row = store.one("SELECT name, error FROM tool_calls")
    assert row == {"name": "check_availability", "error": None}
    usage = json.loads(store.one("SELECT usage_json FROM calls")["usage_json"])  # summed over both requests
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 40


def test_refusal_from_the_api_is_handled(store):
    stub = Stub([message([{"type": "text", "pieces": ["Partial"]}], "refusal")])
    h = run_call(stub, store, ["hello"])
    assert "technical problem" in h.replies()[-1]
    assert all("Partial" not in json.dumps(m) for m in h.s.history if m["role"] == "assistant")


def test_api_error_is_a_spoken_fallback_not_a_crash(store):
    def failing(request):
        return httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})
    async def go():
        s = CallSession(store=store, calendar=LocalCalendar(store), now=lambda: MONDAY_9AM,
                        llm=ClaudeLLM(client=anthropic.AsyncAnthropic(
                            api_key="x", max_retries=0,
                            http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(failing)))))
        h = Harness(s)
        await h.start()
        await h.say("hello")
        return h
    h = asyncio.run(go())
    assert "technical problem" in h.replies()[-1] and h.s.llm_failed


def test_fallback_echo_rule():
    blocks = [{"type": "thinking", "thinking": "", "signature": "a"}, {"type": "text", "text": "Hi"},
              {"type": "tool_use", "id": "x", "name": "n", "input": {}},
              {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
              {"type": "thinking", "thinking": "", "signature": "b"}, {"type": "text", "text": "there"}]
    assert [b["type"] for b in strip_before_fallback(blocks)] == ["text", "fallback", "thinking", "text"]
    assert strip_before_fallback(blocks[:2]) == blocks[:2]
