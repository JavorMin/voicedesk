"""HTTP + WebSocket interface, as the UI uses it (in-process ASGI client, no real port)."""
import re
from datetime import datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient

from api.main import create_app, percentile
from brain.calendar import LocalCalendar
from brain.config import BUSINESS
from brain.db import Store, utc_iso
from brain.offline import OfflinePolicy
from tests.conftest import MONDAY_9AM, ROOT


@pytest.fixture
def app_store(tmp_path):
    store = Store(tmp_path / "api.db")
    app = create_app(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS), now=lambda: MONDAY_9AM)
    return TestClient(app), store


def until(ws, kind, log):
    while True:
        ev = ws.receive_json()
        log.append(ev)
        if ev["type"] == kind:
            return ev


def turn(ws, payload, log):
    ws.send_json(payload)
    return until(ws, "turn_end", log)


def said(log):
    return "".join(e["text"] for e in log if e["type"] == "assistant")


def book_by_ws(client, name, log, interrupt=False):
    with client.websocket_connect("/ws/call") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "call" and hello["mode"]["llm"] == "offline" and hello["mode"]["offline"] is True
        until(ws, "turn_end", log)  # greeting
        turn(ws, {"type": "caller", "text": "Book a product demo on Thursday afternoon", "t_eot_ms": 420}, log)
        if interrupt:  # caller talks over the offer while it is still playing in the browser
            ws.send_json({"type": "partial", "text": "sorry, wait", "heard": "One moment, let me check"})
            assert until(ws, "stop_audio", log)
            ws.send_json({"type": "playback", "turn": 2, "first_audio_ms": 850})
        for text in ("the first one", f"my name is {name}", "0888 123 456"):
            turn(ws, {"type": "caller", "text": text}, log)
        turn(ws, {"type": "caller", "text": "yes"}, log)
        ws.send_json({"type": "hangup"})
        return hello["call_id"]


def test_full_call_over_websocket_with_interruption_and_conflict(app_store):
    client, store = app_store
    assert client.get("/health").json()["status"] == "ok"
    cfg = client.get("/api/config").json()
    assert cfg["mode"]["offline"] is True and cfg["today"] == "2026-12-14"

    log1 = []
    cid1 = book_by_ws(client, "Jane Placeholder", log1, interrupt=True)
    text1 = said(log1)
    assert text1.startswith("Hello, you've reached Acme Supplies")
    tools1 = [e for e in log1 if e["type"] == "tool"]
    assert tools1[0]["name"] == "check_availability" and tools1[0]["result"]["slots"]
    booked = [e for e in tools1 if e["name"] == "book_appointment"][0]["result"]
    assert booked["status"] == "booked" and "confirmation code" in text1

    # the booking is in the calendar the UI shows
    cal = client.get("/api/calendar", params={"day": "2026-12-17"}).json()
    assert cal["mode"]["calendar"] == "local" and cal["hours"] == ["09:00", "18:00"]
    assert any(e["booked_by_receptionist"] and booked["code"] in e["label"] for e in cal["events"])
    bk = client.get("/api/bookings").json()
    assert bk["mode"]["calendar"] == "local" and [b["code"] for b in bk["bookings"]] == [booked["code"]]
    assert bk["bookings"][0]["start_local"] == "2026-12-17T12:00:00+02:00"

    # second caller wants the same slot: offered fresh slots, so it is not offered; force it via time
    log2 = []
    with client.websocket_connect("/ws/call") as ws:
        ws.receive_json()
        until(ws, "turn_end", log2)
        turn(ws, {"type": "caller", "text": "Book a product demo on Thursday afternoon"}, log2)
        offered = [e for e in log2 if e["type"] == "tool"][0]["result"]["slots"]
        assert "2026-12-17T12:00:00+02:00" not in [s["start"] for s in offered]  # A3: only genuinely free slots
        for text in ("the first one", "my name is Sam Example", "0877 555 0101"):
            turn(ws, {"type": "caller", "text": text}, log2)
        # meanwhile someone else books the offered slot (between offer and confirmation)
        first = datetime.fromisoformat(offered[0]["start"])
        store.run("INSERT INTO local_events(id, calendar_id, start, end, summary) VALUES('other','local',?,?,'x')",
                  utc_iso(first), utc_iso(first + timedelta(hours=1)))
        turn(ws, {"type": "caller", "text": "yes"}, log2)
        ws.send_json({"type": "hangup"})
    assert "just been taken" in said(log2)
    assert len(client.get("/api/bookings").json()["bookings"]) == 1

    # call log
    calls = client.get("/api/calls").json()["calls"]
    assert {c["id"] for c in calls} >= {cid1} and calls[0]["llm_mode"] == "offline"
    detail = client.get(f"/api/calls/{cid1}").json()
    assert detail["call"]["outcome"] == "booked"
    assert any(t["interrupted"] for t in detail["turns"] if t["role"] == "assistant")
    assert any(t["t_tts_first_audio_ms"] == 850 for t in detail["turns"])
    assert any(t["t_eot_ms"] == 420 for t in detail["turns"])
    assert [t["name"] for t in detail["tool_calls"]][:1] == ["check_availability"]
    stats = client.get("/api/stats").json()
    assert stats["outcomes"]["booked"] == 1 and stats["latency_ms"]["llm_first_token"]["n"] > 0
    assert client.get("/api/calls/nope").status_code == 404
    for path in ("/health", "/api/config", "/api/calls", f"/api/calls/{cid1}", "/api/bookings", "/api/messages",
                 "/api/stats", "/api/calendar"):  # every response says which parts are stand-ins
        assert client.get(path).json()["mode"]["offline"] is True, path
    assert client.get("/api/calendar", params={"day": "bad"}).status_code == 422


def test_silence_and_garbage_messages_over_websocket(app_store):
    client, store = app_store
    log = []
    with client.websocket_connect("/ws/call") as ws:
        ws.receive_json()
        until(ws, "turn_end", log)
        ws.send_text("not json")
        ws.send_json(["not", "an", "object"])
        ws.send_json({"type": "caller", "text": 123})  # wrong type -> treated as empty -> reprompt
        until(ws, "turn_end", log)
        ws.send_json({"type": "silence"})
        until(ws, "turn_end", log)
        ws.send_json({"type": "silence"})
        end = until(ws, "end", log)
    assert "didn't catch that" in said(log) and "Are you still there?" in said(log)
    assert end["outcome"] == "abandoned"


def test_concurrent_call_limit(app_store):
    client, _ = app_store
    with client.websocket_connect("/ws/call") as a, client.websocket_connect("/ws/call") as b:
        a.receive_json(); b.receive_json()
        with client.websocket_connect("/ws/call") as c:
            ev = c.receive_json()
            assert ev["type"] == "error" and "busy" in ev["message"]


def test_token_endpoint_browser_mode_and_livekit_mode(app_store, monkeypatch, tmp_path):
    client, _ = app_store
    r = client.post("/api/token").json()
    assert r["mode"] == "browser"
    for k, v in {"LIVEKIT_URL": "wss://placeholder.livekit.cloud", "LIVEKIT_API_KEY": "APIplaceholder",
                 "LIVEKIT_API_SECRET": "s" * 40, "DEEPGRAM_API_KEY": "x", "ELEVEN_API_KEY": "y"}.items():
        monkeypatch.setenv(k, v)
    store = Store(tmp_path / "lk.db")
    lk = TestClient(create_app(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS)))
    r = lk.post("/api/token").json()
    assert r["mode"] == "livekit" and r["url"] == "wss://placeholder.livekit.cloud"
    claims = jwt.decode(r["token"], "s" * 40, algorithms=["HS256"], options={"verify_aud": False})
    assert claims["video"]["roomJoin"] is True and claims["video"]["room"] == r["room"]
    assert claims["iss"] == "APIplaceholder"


def test_percentile():
    assert percentile([], 50) is None
    assert percentile([5, 1, 3], 50) == 3 and percentile(list(range(1, 101)), 95) == 95


@pytest.mark.skipif(not (ROOT / "web" / "dist" / "index.html").exists(), reason="run `npm run build` in web/ first")
def test_built_ui_is_served_by_fastapi(tmp_path):
    store = Store(tmp_path / "ui.db")
    client = TestClient(create_app(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(BUSINESS)))
    html = client.get("/").text
    assert '<div id="root">' in html
    asset = re.search(r'src="(/assets/[^"]+\.js)"', html).group(1)
    js = client.get(asset)
    assert js.status_code == 200 and "/ws/call" in js.text and "OFFLINE MODE" in js.text
    assert client.get("/health").json()["status"] == "ok"  # API routes still win over the static mount


def test_daily_call_cap(tmp_path):
    import copy
    biz = copy.deepcopy(BUSINESS)
    biz["limits"]["max_calls_per_day"] = 1
    store = Store(tmp_path / "cap.db")
    client = TestClient(create_app(store=store, calendar=LocalCalendar(store), llm=OfflinePolicy(biz), business=biz,
                                   now=lambda: MONDAY_9AM))
    with client.websocket_connect("/ws/call") as ws:
        assert ws.receive_json()["type"] == "call"
        ws.send_json({"type": "hangup"})
        until(ws, "end", [])
    with client.websocket_connect("/ws/call") as ws:
        ev = ws.receive_json()
        assert ev["type"] == "error" and "daily" in ev["message"]
