"""Drive complete calls against a RUNNING server over real HTTP + WebSocket, the way the UI does (typed mode).

    uv run uvicorn api.main:app --port 8102      # in another terminal
    uv run python scripts/smoke_call.py [http://127.0.0.1:8102]

Caller A asks for Thursday afternoon, talks over the offer (barge-in), and books the first slot.
Caller B was offered the same slot at the same moment and says yes after A: B must hear it is taken.
Exits non-zero on any failed check."""
import json
import sys
from contextlib import ExitStack
import urllib.request

from websockets.sync.client import connect

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8102"
WS = BASE.replace("http", "ws", 1) + "/ws/call"


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read())


class Caller:
    def __init__(self, name, stack):
        self.name, self.ws, self.log = name, stack.enter_context(connect(WS, proxy=None, open_timeout=10)), []
        hello = self.next()
        assert hello["type"] == "call", hello
        self.call_id, self.mode = hello["call_id"], hello["mode"]
        self.until("turn_end")  # greeting

    def next(self):
        ev = json.loads(self.ws.recv(timeout=15))
        self.log.append(ev)
        return ev

    def until(self, kind):
        while (ev := self.next())["type"] != kind:
            pass
        return ev

    def say(self, text, **kw):
        start = len(self.log)
        self.ws.send(json.dumps({"type": "caller", "text": text, **kw}))
        self.until("turn_end")
        new = self.log[start:]
        print(f"  {self.name} caller: {text}")
        print(f"  {self.name} agent : {' '.join(e['text'].strip() for e in new if e['type'] == 'assistant')}")
        return new

    def tools(self, name):
        return [e for e in self.log if e["type"] == "tool" and e["name"] == name]

    def hang_up(self):
        self.ws.send(json.dumps({"type": "hangup"}))
        end = self.until("end")
        self.ws.close()
        return end


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg)
    if not cond:
        check.failed = True


check.failed = False


def main():
    health = get("/health")
    print(f"server {BASE}: {health}")
    stack = ExitStack()
    a, b = Caller("A", stack), Caller("B", stack)
    print("greeting:", next(e["text"] for e in a.log if e["type"] == "assistant"))

    a.say("Book a product demo on Thursday afternoon")
    b.say("Book a product demo on Thursday afternoon")
    offered_a = a.tools("check_availability")[-1]["result"]["slots"]
    offered_b = b.tools("check_availability")[-1]["result"]["slots"]
    check(bool(offered_a) and offered_a[0]["start"] == offered_b[0]["start"], f"both callers offered {offered_a[0]['speak']}")

    # A talks over the offer while it is still "playing": the server must stop the audio
    a.ws.send(json.dumps({"type": "partial", "text": "sorry, wait a second", "heard": "One moment, let me"}))
    check(a.until("stop_audio") == {"type": "stop_audio"}, "barge-in during playback -> stop_audio")
    offer_turn = [e for e in a.log if e["type"] == "turn_end"][-1]["turn"]
    a.ws.send(json.dumps({"type": "playback", "turn": offer_turn, "first_audio_ms": 640}))
    for line in ("the first one", "my name is Jane Placeholder", "0888 123 456"):
        a.say(line)
    a.say("yes")
    booked = a.tools("book_appointment")[-1]["result"]
    check(booked.get("status") == "booked", f"A booked: {booked.get('speak', booked)}")

    for line in ("the first one", "my name is Sam Example", "0877 555 010"):
        b.say(line)
    b.say("yes")
    taken = b.tools("book_appointment")[-1]["result"]
    check(taken.get("status") == "slot_taken", f"B told the slot is taken, alternatives: {[s['speak'] for s in taken.get('alternatives', [])]}")
    b.say("the first one")  # B accepts the first alternative instead
    b.say("yes")
    b_booked = b.tools("book_appointment")[-1]["result"]
    check(b_booked.get("status") == "booked", f"B booked an alternative: {b_booked.get('speak', b_booked)}")

    end_a, end_b = a.hang_up(), b.hang_up()
    stack.close()
    check(end_a["outcome"] == "booked" and end_b["outcome"] == "booked", f"outcomes: A {end_a['outcome']}, B {end_b['outcome']}")

    day = offered_a[0]["start"][:10]
    cal = get(f"/api/calendar?day={day}")
    labels = [e["label"] for e in cal["events"]]
    check(any(booked["code"] in l for l in labels), f"A's booking {booked['code']} is in the {cal['mode']['calendar']} calendar on {day}")
    codes = [x["code"] for x in get("/api/bookings")["bookings"]]
    check(booked["code"] in codes and b_booked.get("code") in codes, "both bookings listed by /api/bookings")
    starts = [x["start_local"] for x in get("/api/bookings")["bookings"] if x["code"] in (booked["code"], b_booked.get("code"))]
    check(len(set(starts)) == 2, f"no double booking: {starts}")
    detail = get(f"/api/calls/{a.call_id}")
    check(any(t["interrupted"] for t in detail["turns"]), "A's call log marks the interrupted turn")
    check(any(t["t_tts_first_audio_ms"] == 640 for t in detail["turns"]), "client playback latency recorded")
    print(f"mode: {a.mode}")
    print("SMOKE CALL: " + ("FAILED" if check.failed else "PASSED"))
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
