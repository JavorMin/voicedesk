"""LLM adapter: one `complete()` step of the tool loop. The conversation core owns the loop.
ClaudeLLM is the real one; brain/offline.py has the deterministic stand-in with the same interface."""
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from . import config

FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class LLMResult:
    content: list[dict]           # API-shaped content blocks (dicts), appended to history as-is
    stop_reason: str
    usage: dict = field(default_factory=dict)
    model: str = ""


def strip_before_fallback(blocks: list[dict]) -> list[dict]:
    """Echo rule after a mid-output server-side fallback: drop thinking / redacted_thinking / tool_use
    blocks that appear before the LAST `fallback` block; keep text, the fallback block and everything after."""
    idx = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=-1)
    if idx < 0:
        return blocks
    drop = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(blocks) if i >= idx or b.get("type") not in drop]


class ClaudeLLM:
    """Streams one assistant message from Claude. Text deltas go to `on_text` as they arrive so TTS can
    start on the first sentence. Opus 5.5: thinking is always on (no `thinking` param), effort set
    explicitly, no sampling params, tool_choice left at auto, server-side refusal fallback opted in."""
    mode = "claude"

    def __init__(self, client=None, model: str = config.MODEL, effort: str = config.EFFORT,
                 max_tokens: int = 16000):
        if client is None:
            import anthropic
            client = anthropic.AsyncAnthropic(max_retries=1, timeout=30.0)
        self.client, self.model, self.effort, self.max_tokens = client, model, effort, max_tokens

    async def complete(self, system: str, tools: list[dict], messages: list[dict],
                       on_text: Callable[[str], Awaitable[None]]) -> LLMResult:
        async with self.client.beta.messages.stream(
            model=self.model,
            max_tokens=self.max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=tools,
            messages=messages,
            output_config={"effort": self.effort},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        ) as stream:
            async for event in stream:
                if event.type == "text" and event.text:
                    await on_text(event.text)
            msg = await stream.get_final_message()
        blocks = strip_before_fallback([b.to_dict() for b in msg.content])
        usage = msg.usage.to_dict() if msg.usage else {}
        return LLMResult(blocks, msg.stop_reason or "end_turn", usage, msg.model)


def make_llm(mode: str, business: dict):
    if mode == "claude":
        return ClaudeLLM()
    from .offline import OfflinePolicy
    return OfflinePolicy(business)
