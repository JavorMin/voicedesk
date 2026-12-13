"""Eval: replays every scripted call in tests/scenarios through the conversation core and reports the
plan's metrics. Writes data/eval_results.json.

    uv run python scripts/eval.py            # mode follows .env (offline stand-in without a key)
    VOICEDESK_LLM=claude uv run python scripts/eval.py   # same scenarios against real Claude (costs money)

Latency here is SERVER-SIDE only (no STT/TTS/network). With the offline stand-in the LLM numbers are
the stand-in's, not Claude's: they prove the plumbing, not production latency."""
import asyncio
import json
import math
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from brain import config  # noqa: E402
from brain.db import Store  # noqa: E402
from brain.textloop import check_expectations, load_scenarios, run_scenario  # noqa: E402

# USD per million tokens for config.MODEL (claude-opus-5-5): input, output, cache read, 5-min cache write
PRICE = {"input_tokens": 4.00, "output_tokens": 20.00, "cache_read_input_tokens": 0.20, "cache_creation_input_tokens": 5.00}
BOOKING_KEYS = ("bookings", "booked start", "booked service", "booked name")


def pct(values, p):
    v = sorted(x for x in values if x is not None)
    return round(v[max(0, math.ceil(p / 100 * len(v)) - 1)], 1) if v else None


def main() -> int:
    mode = config.llm_mode()
    specs = load_scenarios()
    rows, llm_ms, tool_ms, costs = [], [], [], []
    with tempfile.TemporaryDirectory() as tmp:
        for spec in specs:
            store = Store(Path(tmp) / f"{spec['file']}.db")
            if mode != "offline":
                spec = {**spec, "llm": "claude"}
            t0 = time.perf_counter()
            r = asyncio.run(run_scenario(spec, store))
            wall = time.perf_counter() - t0
            fails = check_expectations(spec, r, wording=mode == "offline")
            wrong = bool(r["bookings"]) and any(f.startswith(BOOKING_KEYS) for f in fails)
            caller_turns = sum(t["role"] == "caller" for t in r["turns"])
            llm_ms += [t["t_llm_first_token_ms"] for t in r["turns"] if t["role"] == "assistant"]
            tool_ms += [t["ms"] for t in store.all("SELECT ms FROM tool_calls")]
            usage = json.loads(store.one("SELECT usage_json FROM calls WHERE id=?", r["call_id"])["usage_json"] or "{}")
            cost = sum(usage.get(k, 0) * v / 1e6 for k, v in PRICE.items())
            costs.append(cost)
            rows.append({"scenario": spec["file"], "passed": not fails, "failures": fails, "outcome": r["outcome"],
                         "bookings": len(r["bookings"]), "wrongly_booked": wrong, "caller_turns": caller_turns,
                         "wall_s": round(wall, 2), "usage": usage, "cost_usd": round(cost, 4),
                         "transcript": [f"{t['role']}{' [interrupted]' if t['interrupted'] else ''}: {t['text']}" for t in r["turns"]]})
    booked = [x for x in rows if x["outcome"] == "booked"]
    summary = {
        "llm_mode": mode, "model": config.MODEL if mode == "claude" else "offline-policy (stand-in)",
        "scenarios": len(rows),
        "task_success_rate": round(sum(x["passed"] for x in rows) / len(rows), 3),
        "wrongly_booked_rate": round(sum(x["wrongly_booked"] for x in rows) / max(1, sum(x["bookings"] > 0 for x in rows)), 3),
        "wrongly_booked_calls": sum(x["wrongly_booked"] for x in rows),
        "turns_per_booking": round(sum(x["caller_turns"] for x in booked) / len(booked), 1) if booked else None,
        "latency_ms_server_side": {"llm_first_token": {"p50": pct(llm_ms, 50), "p95": pct(llm_ms, 95), "n": len([x for x in llm_ms if x is not None])},
                                   "tool": {"p50": pct(tool_ms, 50), "p95": pct(tool_ms, 95), "n": len(tool_ms)}},
        "cost_per_call_usd": round(sum(costs) / len(costs), 4),
        "note": ("offline stand-in: LLM latency and cost are not Claude's (cost 0); STT/TTS/network latency not measured"
                 if mode == "offline" else "server-side only; STT/TTS/network latency not measured"),
    }
    out = config.ROOT / "data" / "eval_results.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "scenarios": rows}, indent=2), encoding="utf-8")

    for x in rows:
        print(f"{'PASS' if x['passed'] else 'FAIL'}  {x['scenario']:<45} {x['outcome'] or '-':<10} {'; '.join(x['failures'])}")
    print()
    for k, v in summary.items():
        print(f"{k}: {v}")
    print(f"\nwritten: {out}")
    return 0 if summary["task_success_rate"] == 1 and summary["wrongly_booked_calls"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
