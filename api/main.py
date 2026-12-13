"""FastAPI app: call log / admin API, LiveKit token endpoint, the browser demo call transport
(WebSocket), and the built React UI.   uv run uvicorn api.main:app --port 8102"""
import json
import logging
import math
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from brain import config
from brain.calendar import day_bounds, make_calendar, opening_hours
from brain.conversation import CallSession
from brain.db import Store, utc_iso
from brain.llm import make_llm

log = logging.getLogger("voicedesk.api")
WEB_DIST = config.ROOT / "web" / "dist"


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no data."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    return round(v[max(0, math.ceil(p / 100 * len(v)) - 1)], 1)


def create_app(store: Store | None = None, calendar=None, llm=None,
               now: Callable[[], datetime] | None = None, business: dict = config.BUSINESS) -> FastAPI:
    store = store or Store(config.DB_PATH)
    modes = config.modes()
    calendar = calendar or make_calendar(store, business, modes["calendar"])
    llm = llm or make_llm(modes["llm"], business)
    modes = {**modes, "llm": llm.mode, "calendar": calendar.mode}
    modes["offline"] = modes["llm"] != "claude" or modes["calendar"] != "google" or modes["voice"] != "livekit"
    now = now or (lambda: datetime.now(timezone.utc))
    tz = business["tz"]
    app = FastAPI(title="voicedesk", version="0.1.0")
    app.state.active_calls = 0

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": modes}

    @app.get("/api/config")
    def get_config():
        b = business
        return {"mode": modes, "business": b["business"]["name"], "timezone": b["business"]["timezone"],
                "today": now().astimezone(tz).date().isoformat(), "silence_seconds": b["limits"]["silence_seconds"],
                "barge_in": b["barge_in"], "services": [{"id": s["id"], "name": s["name"], "minutes": s["minutes"]}
                                                        for s in b["services"]]}

    @app.post("/api/token")
    def token():
        """Short-lived LiveKit token for the cascaded voice pipeline (needs LiveKit + STT + TTS keys)."""
        if modes["voice"] != "livekit":
            return {"mode": "browser", "detail": "LiveKit/STT/TTS keys are not configured; use the browser "
                                                 "demo transport at /ws/call (offline mode)."}
        from livekit import api as lk
        room = f"voicedesk-{uuid.uuid4().hex[:8]}"
        jwt = (lk.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
               .with_identity(f"caller-{uuid.uuid4().hex[:6]}").with_name("Caller")
               .with_grants(lk.VideoGrants(room_join=True, room=room)).with_ttl(timedelta(minutes=10)).to_jwt())
        return {"mode": "livekit", "url": os.environ["LIVEKIT_URL"], "room": room, "token": jwt}

    @app.get("/api/calls")
    def calls(limit: int = 100):
        rows = store.all("SELECT * FROM calls ORDER BY started_at DESC LIMIT ?", min(max(limit, 1), 500))
        for r in rows:
            t = store.all("SELECT t_llm_first_token_ms, t_tts_first_audio_ms FROM turns WHERE call_id=? AND role='assistant'", r["id"])
            r["turns"] = store.one("SELECT COUNT(*) n FROM turns WHERE call_id=?", r["id"])["n"]
            r["llm_first_token_p50_ms"] = percentile([x["t_llm_first_token_ms"] for x in t], 50)
            r["first_audio_p50_ms"] = percentile([x["t_tts_first_audio_ms"] for x in t], 50)
            r["duration_s"] = (round((datetime.fromisoformat(r["ended_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds(), 1)
                               if r["ended_at"] else None)
        return {"mode": modes, "calls": rows}

    @app.get("/api/calls/{call_id}")
    def call_detail(call_id: str):
        call = store.one("SELECT * FROM calls WHERE id=?", call_id)
        if not call:
            raise HTTPException(404, "call not found")
        tools = store.all("SELECT * FROM tool_calls WHERE call_id=? ORDER BY id", call_id)
        for t in tools:
            t["args"], t["result"] = json.loads(t.pop("args_json")), json.loads(t.pop("result_json"))
        return {"mode": modes, "call": call, "turns": store.all("SELECT * FROM turns WHERE call_id=? ORDER BY idx", call_id),
                "tool_calls": tools,
                "bookings": store.all("SELECT * FROM bookings WHERE call_id=?", call_id)}

    def booking_view(r):
        st = datetime.fromisoformat(r["start"]).astimezone(tz)
        svc = business["service_by_id"].get(r["service_id"], {"name": r["service_id"]})
        return {**r, "start_local": st.isoformat(), "end_local": datetime.fromisoformat(r["end"]).astimezone(tz).isoformat(),
                "service_name": svc["name"]}

    @app.get("/api/bookings")
    def bookings(include_past: bool = False, include_cancelled: bool = False):
        sql = "SELECT * FROM bookings WHERE 1=1"
        args = []
        if not include_past:
            sql += " AND start >= ?"
            args.append(utc_iso(now() - timedelta(hours=1)))
        if not include_cancelled:
            sql += " AND status='active'"
        return {"mode": modes, "bookings": [booking_view(r) for r in store.all(sql + " ORDER BY start", *args)]}

    @app.get("/api/messages")
    def messages():
        return {"mode": modes, "messages": store.all("SELECT * FROM messages_left ORDER BY id DESC")}

    @app.get("/api/calendar")
    def calendar_day(day: str | None = None):
        """One day of the calendar the receptionist books into, so the UI can show bookings landing."""
        try:
            d = date.fromisoformat(day) if day else now().astimezone(tz).date()
        except ValueError:
            raise HTTPException(422, "day must be YYYY-MM-DD")
        lo, hi = day_bounds(d, tz)
        by_event = {r["gcal_event_id"]: r for r in store.all("SELECT * FROM bookings WHERE status='active' AND gcal_event_id IS NOT NULL")}
        try:
            events = calendar.events(lo, hi)
        except Exception as e:
            return {"mode": modes, "day": d.isoformat(), "error": f"calendar unavailable: {type(e).__name__}", "events": []}
        out = []
        for ev in events:
            b = by_event.get(ev["id"])
            out.append({"start_local": datetime.fromisoformat(ev["start"]).astimezone(tz).isoformat(),
                        "end_local": datetime.fromisoformat(ev["end"]).astimezone(tz).isoformat(),
                        "label": f"Booked: {booking_view(b)['service_name']} - {b['caller_name']} ({b['code']})" if b else ev["summary"],
                        "booked_by_receptionist": bool(b)})
        hours = opening_hours(business, d)
        return {"mode": modes, "day": d.isoformat(),
                "hours": [hours[0].strftime("%H:%M"), hours[1].strftime("%H:%M")] if hours else None, "events": out}

    @app.get("/api/stats")
    def stats():
        turns = store.all("SELECT t_eot_ms, t_llm_first_token_ms, t_tts_first_audio_ms FROM turns WHERE role IN ('assistant','caller')")
        col = lambda k: [t[k] for t in turns if t[k] is not None]
        tools = store.all("SELECT name, ms FROM tool_calls")
        names = sorted({t["name"] for t in tools})
        outcomes = {r["outcome"] or "in_progress": r["n"] for r in store.all("SELECT outcome, COUNT(*) n FROM calls GROUP BY outcome")}
        stage = lambda vals: {"n": len(vals), "p50": percentile(vals, 50), "p95": percentile(vals, 95)}
        return {"mode": modes, "calls": sum(outcomes.values()), "outcomes": outcomes,
                "latency_ms": {"end_of_turn": stage(col("t_eot_ms")), "llm_first_token": stage(col("t_llm_first_token_ms")),
                               "caller_stop_to_first_audio": stage(col("t_tts_first_audio_ms"))},
                "tool_ms": {n: stage([t["ms"] for t in tools if t["name"] == n]) for n in names}}

    @app.websocket("/ws/call")
    async def ws_call(ws: WebSocket):
        """Browser demo transport: the browser does speech (Web Speech API) or typed text; this socket
        carries caller utterances in and assistant sentences out, driving the same CallSession."""
        await ws.accept()
        limits = business["limits"]
        # real clock, like calls.started_at (the injectable `now` is the booking clock used by tests)
        today = datetime.now(timezone.utc).astimezone(tz).date()
        today_start = utc_iso(datetime.combine(today, datetime.min.time(), tzinfo=tz))
        if app.state.active_calls >= limits["max_concurrent_calls"]:
            await ws.send_json({"type": "error", "message": "All lines are busy. Please try again shortly."})
            return await ws.close(code=1013)
        if store.one("SELECT COUNT(*) n FROM calls WHERE started_at >= ?", today_start)["n"] >= limits["max_calls_per_day"]:
            await ws.send_json({"type": "error", "message": "The daily demo call limit has been reached."})
            return await ws.close(code=1013)
        app.state.active_calls += 1
        async def emit(event):
            await ws.send_json(event)
            if event["type"] == "end":
                await ws.close()  # the call is over: free the line even if the client lingers

        session = CallSession(store=store, calendar=calendar, llm=llm, business=business, channel="web",
                              now=now, emit=emit)
        try:
            await ws.send_json({"type": "call", "call_id": session.id, "mode": modes,
                                "barge_in": business["barge_in"], "silence_seconds": limits["silence_seconds"]})
            await session.start()
            while not session.closed:
                try:
                    msg = await ws.receive_json()
                except (ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                text = msg["text"] if isinstance(msg.get("text"), str) else ""
                if kind == "caller":
                    conf = msg.get("confidence")
                    await session.submit_caller(text[:1000], confidence=conf if isinstance(conf, (int, float)) else None,
                                                heard=msg.get("heard") if isinstance(msg.get("heard"), str) else None,
                                                playing=bool(msg.get("playing")),
                                                t_eot_ms=msg.get("t_eot_ms") if isinstance(msg.get("t_eot_ms"), (int, float)) else None)
                elif kind == "partial":
                    await session.submit_partial(text[:1000], heard=msg.get("heard") if isinstance(msg.get("heard"), str) else None)
                elif kind == "silence":
                    await session.submit_silence()
                elif kind == "playback" and isinstance(msg.get("turn"), int) and isinstance(msg.get("first_audio_ms"), (int, float)):
                    session.record_playback(msg["turn"], msg["first_audio_ms"])
                elif kind == "hangup":
                    break
        except (WebSocketDisconnect, RuntimeError):  # client left, or we closed after the call ended
            pass
        finally:
            app.state.active_calls -= 1
            await session.close("hangup")

    if WEB_DIST.exists():
        app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
    return app


app = create_app()
