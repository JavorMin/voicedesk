"""Text-mode harness: the brain with no audio. Used by the scenario tests, the eval script and as an
interactive typed call:  uv run python -m brain.textloop"""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from . import config
from .calendar import CalendarError, LocalCalendar, make_calendar
from .conversation import CallSession
from .db import Store
from .llm import make_llm
from .offline import OfflinePolicy


class Harness:
    """Collects everything a CallSession emits and offers await-able caller actions."""

    def __init__(self, session: CallSession):
        self.s, self.events = session, []
        self._baseline = -1  # turn index before the in-flight reply started
        session.emit = self._collect

    async def _collect(self, ev):
        self.events.append(ev)

    async def settle(self):
        await self.s.wait_idle()
        await self.s.flush_events()

    async def start(self):
        await self.s.start()
        await self.settle()

    async def say(self, text, confidence=None, wait=True, **kw):
        self._baseline = self.s.turn_idx
        await self.s.submit_caller(text, confidence=confidence, **kw)
        if wait:
            await self.settle()

    async def barge_in(self, text, after_segments=1, heard_chars=None):
        """The caller talks over the assistant: either mid-generation (reply still streaming) or while
        the finished reply is still being played back."""
        while self.s.busy and self._segments(self._baseline) < after_segments:
            await asyncio.sleep(0.002)
        spoken = self.s._turn_spoken
        heard = spoken[:heard_chars] if heard_chars is not None else spoken
        await self.say(text, playing=True, heard=heard)

    def _segments(self, turn):
        return sum(1 for e in self.events if e["type"] == "assistant" and e["turn"] > turn)

    def replies(self) -> list[str]:
        by_turn: dict[int, str] = {}
        for e in self.events:
            if e["type"] == "assistant":
                by_turn[e["turn"]] = by_turn.get(e["turn"], "") + e["text"]
        return [v.strip() for _, v in sorted(by_turn.items())]

    def all_text(self) -> str:
        return " ".join(self.replies())


class FlakyCalendar:
    """Test double: wraps a real calendar and fails the chosen operation."""

    def __init__(self, inner, fail: str):
        self.inner, self.fail, self.mode, self.calendar_id = inner, fail, inner.mode, inner.calendar_id

    def busy(self, *a):
        if self.fail == "busy":
            raise CalendarError("simulated calendar outage")
        return self.inner.busy(*a)

    def insert(self, *a):
        if self.fail == "insert":
            raise CalendarError("simulated insert timeout")
        return self.inner.insert(*a)

    def delete(self, *a):
        return self.inner.delete(*a)


class BrokenLLM:
    """Test double: every call fails like an API outage."""
    mode, model = "broken", "broken"

    async def complete(self, *a, **kw):
        raise ConnectionError("simulated LLM outage")


def make_session(store: Store, spec: dict, business=config.BUSINESS) -> CallSession:
    now = datetime.fromisoformat(spec["now"])
    t0 = datetime.now().astimezone()
    clock = lambda: now + (datetime.now().astimezone() - t0)  # frozen "today", real elapsed time
    cal = LocalCalendar(store)
    tz = business["tz"]
    for i, (a, b) in enumerate(spec.get("busy", [])):
        cal.insert(f"seed{i}{abs(hash(spec['name'])) % 10**6}", datetime.fromisoformat(a).replace(tzinfo=tz),
                   datetime.fromisoformat(b).replace(tzinfo=tz), "existing appointment", "")
    for b in spec.get("seed_bookings", []):
        st = datetime.fromisoformat(b["start"]).replace(tzinfo=tz)
        en = st + timedelta(minutes=business["service_by_id"][b["service_id"]]["minutes"])
        eid = cal.insert("vdbk" + b["code"].lower(), st, en, "seeded booking", "")
        store.run("INSERT INTO bookings(code,service_id,start,end,caller_name,phone,gcal_event_id,calendar_id,call_id,"
                  "status,created_at) VALUES(?,?,?,?,?,?,?,?,?,'active',?)", b["code"], b["service_id"],
                  st.astimezone(timezone.utc).isoformat(), en.astimezone(timezone.utc).isoformat(), b["name"],
                  b["phone"], eid, cal.calendar_id, "seed", st.isoformat())
    if spec.get("calendar_fail"):
        cal = FlakyCalendar(cal, spec["calendar_fail"])
    if spec.get("llm_fail"):
        llm = BrokenLLM()
    elif spec.get("llm") == "claude":  # eval against the real model (needs a key, costs money)
        llm = make_llm("claude", business)
    else:
        llm = OfflinePolicy(business, stream_delay=spec.get("stream_delay", 0))
    return CallSession(store=store, calendar=cal, llm=llm, business=business, now=clock,
                       caller_id=spec.get("caller_id"))


async def run_scenario(spec: dict, store: Store) -> dict:
    h = Harness(make_session(store, spec))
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
        elif "backchannel" in step:  # caller murmurs while the last reply is still playing
            await h.say(step["backchannel"], playing=True, heard=h.s._turn_spoken[:10])
        elif "external_event" in step:  # someone else takes a slot mid-call
            a, b = step["external_event"]
            tz = h.s.business["tz"]
            h.s.calendar.insert(f"ext{len(h.events)}", datetime.fromisoformat(a).replace(tzinfo=tz),
                                datetime.fromisoformat(b).replace(tzinfo=tz), "booked elsewhere", "")
        elif "hangup" in step:
            break
    await h.settle()
    await h.s.close("hangup")
    await h.s.flush_events()
    return collect_result(h, store)


def collect_result(h: Harness, store: Store) -> dict:
    cid = h.s.id
    tz = h.s.business["tz"]
    bookings = store.all("SELECT * FROM bookings WHERE call_id=? AND status='active'", cid)
    for b in bookings:
        b["start_local"] = datetime.fromisoformat(b["start"]).astimezone(tz).strftime("%Y-%m-%dT%H:%M")
    return {
        "call_id": cid, "outcome": h.s.outcome, "ended": h.s.ended, "replies": h.replies(),
        "text": h.all_text(), "bookings": bookings,
        "tools": [r["name"] for r in store.all("SELECT name FROM tool_calls WHERE call_id=? ORDER BY id", cid)],
        "turns": store.all("SELECT * FROM turns WHERE call_id=? ORDER BY idx", cid),
        "messages": store.all("SELECT * FROM messages_left WHERE call_id=?", cid),
        "status_by_code": {b["code"]: b["status"] for b in store.all("SELECT code, status FROM bookings")},
    }


def check_expectations(spec: dict, r: dict, wording: bool = True) -> list[str]:
    """Outcome assertions. `said`/`not_said` match the offline stand-in's phrasing, so `wording=False`
    (real Claude) skips them and keeps the outcome checks. Returns a list of failures."""
    e, bad = dict(spec.get("expect", {})), []
    if not wording:
        e.pop("said", None), e.pop("not_said", None)
    low = r["text"].lower()
    if "outcome" in e and r["outcome"] != e["outcome"]:
        bad.append(f"outcome {r['outcome']!r} != {e['outcome']!r}")
    if "bookings" in e and len(r["bookings"]) != e["bookings"]:
        bad.append(f"bookings {len(r['bookings'])} != {e['bookings']}")
    if "booked_start" in e and [b["start_local"] for b in r["bookings"]] != [e["booked_start"]]:
        bad.append(f"booked start {[b['start_local'] for b in r['bookings']]} != {e['booked_start']}")
    if "booked_service" in e and [b["service_id"] for b in r["bookings"]] != [e["booked_service"]]:
        bad.append(f"booked service {[b['service_id'] for b in r['bookings']]} != {e['booked_service']}")
    for s in e.get("said", []):
        if s.lower() not in low:
            bad.append(f"never said {s!r}")
    for s in e.get("not_said", []):
        if s.lower() in low:
            bad.append(f"said forbidden {s!r}")
    for t in e.get("tools", []):
        if t not in r["tools"]:
            bad.append(f"tool {t} not called")
    for t in e.get("no_tools", []):
        if t in r["tools"]:
            bad.append(f"tool {t} must not be called")
    if "ended" in e and r["ended"] != e["ended"]:
        bad.append(f"ended {r['ended']} != {e['ended']}")
    if "interrupted_turns" in e:
        n = sum(t["interrupted"] for t in r["turns"] if t["role"] == "assistant")
        if n != e["interrupted_turns"]:
            bad.append(f"interrupted turns {n} != {e['interrupted_turns']}")
    if "booked_name" in e and [b["caller_name"] for b in r["bookings"]] != [e["booked_name"]]:
        bad.append(f"booked name {[b['caller_name'] for b in r['bookings']]} != {e['booked_name']}")
    for code in e.get("cancelled_codes", []):
        if r["status_by_code"].get(code) != "cancelled":
            bad.append(f"booking {code} is {r['status_by_code'].get(code)}, expected cancelled")
    for code in e.get("active_codes", []):
        if r["status_by_code"].get(code) != "active":
            bad.append(f"booking {code} is {r['status_by_code'].get(code)}, expected active")
    if "messages" in e and len(r["messages"]) != e["messages"]:
        bad.append(f"messages {len(r['messages'])} != {e['messages']}")
    return bad


SCENARIO_DIR = config.ROOT / "tests" / "scenarios"


def load_scenarios(directory: Path = SCENARIO_DIR) -> list[dict]:
    return [yaml.safe_load(p.read_text(encoding="utf-8")) | {"file": p.name} for p in sorted(directory.glob("*.yaml"))]


async def _interactive():
    store = Store(config.DB_PATH)
    m = config.modes()
    cal = make_calendar(store, config.BUSINESS, m["calendar"])
    session = CallSession(store=store, calendar=cal, llm=make_llm(m["llm"], config.BUSINESS), channel="text")
    tag = "" if not m["offline"] else "  [OFFLINE MODE: " + ", ".join(
        f"{k}={v}" for k, v in m.items() if k != "offline") + "]"

    async def show(ev):
        if ev["type"] == "assistant":
            print(ev["text"], end="", flush=True)
        elif ev["type"] == "turn_end":
            print()
        elif ev["type"] == "tool":
            print(f"\n   [tool {ev['name']} {ev['args']} -> {ev['result'].get('status', '')} {ev['ms']} ms]")
    session.emit = show
    print(f"voicedesk text call{tag}. Type to talk; empty line = silence; /quit to hang up.")
    await session.start()
    await session.flush_events()
    while not session.ended:
        line = await asyncio.to_thread(input, "caller> ")
        if line.strip() == "/quit":
            break
        if line.strip():
            await session.submit_caller(line)
        else:
            await session.submit_silence()
        await session.wait_idle()
        await session.flush_events()
    print(f"call ended: {await session.close('hangup')}")


if __name__ == "__main__":
    asyncio.run(_interactive())
