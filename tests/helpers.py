import copy

from brain.llm import LLMResult


class ScriptedLLM:
    """Test double: returns pre-written assistant messages in order and records what it was sent."""
    mode, model = "scripted", "scripted"

    def __init__(self, steps):
        self.steps, self.seen = list(steps), []

    async def complete(self, system, tools, messages, on_text):
        self.seen.append(copy.deepcopy(messages))
        content, stop = self.steps.pop(0)
        for b in content:
            if b["type"] == "text":
                await on_text(b["text"])
        return LLMResult(content, stop)


def validate_history(history: list[dict]) -> list[str]:
    """Claude Messages API shape rules the core must never break."""
    bad = []
    if not history or history[0]["role"] != "user":
        bad.append("first message must be user")
    blocks = lambda c: [{"type": "text", "text": c}] if isinstance(c, str) else c
    for i, m in enumerate(history):
        if m["role"] == "system":
            if i == 0 or history[i - 1]["role"] != "user":
                bad.append(f"system message at {i} does not follow a user message")
            if i + 1 < len(history) and history[i + 1]["role"] != "assistant":
                bad.append(f"system message at {i} is followed by {history[i + 1]['role']}")
        if m["role"] == "assistant":
            ids = [b["id"] for b in blocks(m["content"]) if b["type"] == "tool_use"]
            if ids:
                nxt = history[i + 1] if i + 1 < len(history) else None
                got = [b["tool_use_id"] for b in blocks(nxt["content"]) if b["type"] == "tool_result"] if nxt and nxt["role"] == "user" else []
                if sorted(got) != sorted(ids):
                    bad.append(f"tool_use at {i} not answered by the next user message")
                first_types = [b["type"] for b in blocks(nxt["content"])][: len(ids)] if nxt else []
                if any(t != "tool_result" for t in first_types):
                    bad.append(f"tool_result blocks must come first at {i + 1}")
    return bad
