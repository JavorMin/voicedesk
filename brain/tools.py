"""Tool functions + JSON schemas: the contract between the LLM (or the offline policy) and the app.
Framework-free. Every input is validated here; every result has a machine part and a `speak` hint."""
import logging
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable

from .calendar import (CalendarError, WEEKDAY_KEYS, WEEKDAY_NAMES, compute_slots, day_bounds,
                       opening_hours, spoken_digits, spoken_slot, spoken_time, with_article)
from .db import Store, now_iso, utc_iso


def tool_schemas(business: dict) -> list[dict]:
    """Deterministic list (same bytes every call) so the prompt cache prefix stays stable."""
    ids = [s["id"] for s in business["services"]]
    obj = lambda props, req: {"type": "object", "properties": props, "required": req,
                              "additionalProperties": False}
    tools = [
        ("get_business_info", "Opening hours, address, services and policies. Call this before answering "
         "any question about hours, location, services or policies.", obj({}, [])),
        ("check_availability", "Free appointment slots for one service on one day. Call this before "
         "mentioning ANY time as available; never state availability from memory.",
         obj({"service_id": {"type": "string", "enum": ids},
              "date": {"type": "string", "format": "date", "description": "YYYY-MM-DD in the business timezone"},
              "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "any"]},
              "preferred_time": {"type": "string", "description": "HH:MM 24h, if the caller asked for a time"}},
             ["service_id", "date"])),
        ("book_appointment", "Book a slot returned by check_availability. Only call after reading the "
         "details back and the caller explicitly said yes in their latest turn.",
         obj({"service_id": {"type": "string", "enum": ids},
              "start": {"type": "string", "format": "date-time", "description": "slot start, ISO 8601 with offset"},
              "caller_name": {"type": "string"}, "phone": {"type": "string"},
              "confirmed": {"type": "boolean", "description": "true only after an explicit spoken yes"}},
             ["service_id", "start", "caller_name", "phone", "confirmed"])),
        ("find_booking", "Look up active bookings by confirmation code or phone number.",
         obj({"code": {"type": "string"}, "phone": {"type": "string"}}, [])),
        ("cancel_booking", "Cancel a booking by confirmation code. Only after the caller explicitly said yes "
         "to cancelling it in their latest turn.", obj({"code": {"type": "string"}}, ["code"])),
        ("take_message", "Leave a message for the team (out-of-scope requests, or when something failed).",
         obj({"text": {"type": "string"}, "callback_phone": {"type": "string"}}, ["text"])),
        ("end_call", "Hang up after your final sentence. Say goodbye in the same turn, before calling this.",
         obj({"reason": {"type": "string", "enum": ["completed", "caller_request", "abuse", "out_of_scope"]}},
             ["reason"])),
    ]
    return [{"name": n, "description": d, "input_schema": s, "strict": True} for n, d, s in tools]


YES = re.compile(r"\b(yes|yeah|yep|yup|correct|that'?s (right|correct)|sure|please do|go ahead|book it|"
                 r"confirm(ed)?|absolutely|definitely|sounds good|perfect|do it|cancel it)\b", re.I)
NO = re.compile(r"\b(no|nope|not|don'?t|do not|wait|hold on|actually|wrong|incorrect|instead|change)\b", re.I)


def is_explicit_yes(text: str) -> bool:
    return bool(YES.search(text or "")) and not NO.search(text or "")


def is_no(text: str) -> bool:
    return bool(NO.search(text or ""))


CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUV23456789"  # no I/L/O/0/1; lowercase stays inside base32hex a-v


def new_code() -> str:
    """6 chars, always mixing letters and digits so a code is never mistaken for a word ("Friday")."""
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if any(c.isdigit() for c in code) and any(c.isalpha() for c in code):
            return code


def event_id_for(code: str) -> str:
    """Google event ids must be base32hex (a-v, 0-9), 5-1024 chars. Derived from the code, so a
    retried insert reuses the id and cannot create a second event."""
    return "vdbk" + code.lower()


def phone_digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


# ponytail: one process-wide booking lock (not per slot). Overlapping slots with different
# starts must also serialize, so a global lock is simpler AND more correct; throughput is irrelevant here.
BOOKING_LOCK = threading.Lock()


@dataclass
class ToolContext:
    store: Store
    calendar: object
    business: dict
    call_id: str
    now: Callable[[], datetime]
    last_caller_text: str = ""
    ended: bool = False
    end_reason: str | None = None
    booked: list = field(default_factory=list)
    messages: int = 0
    info_given: bool = False


class ToolInputError(ValueError):
    pass


def _service(ctx, sid):
    s = ctx.business["service_by_id"].get(sid)
    if not s:
        raise ToolInputError(f"unknown service_id {sid!r}")
    return s


def _free_slots(ctx: ToolContext, service: dict, day: date):
    b, tz = ctx.business, ctx.business["tz"]
    lo, hi = day_bounds(day, tz)
    busy = ctx.calendar.busy(lo, hi)  # may raise CalendarError
    earliest = ctx.now() + timedelta(minutes=b["booking"]["min_notice_minutes"])
    return compute_slots(day, opening_hours(b, day), busy, service["minutes"], tz=tz,
                         grid=b["booking"]["slot_grid_minutes"], buffer=b["booking"]["buffer_minutes"],
                         earliest=earliest)


def pick_offer(slots, n: int, spacing: int, preferred: datetime | None = None):
    """At most n slots: nearest to a requested time, else earliest first and spread out for the ear."""
    if preferred is not None:
        return sorted(sorted(slots, key=lambda se: abs((se[0] - preferred).total_seconds()))[:n])
    out = []
    for s, e in slots:
        if not out or s >= out[-1][0] + timedelta(minutes=spacing):
            out.append((s, e))
    return out[:n]


def _slot_json(ctx, s, e):
    tz = ctx.business["tz"]
    return {"start": s.astimezone(tz).isoformat(), "end": e.astimezone(tz).isoformat(), "speak": spoken_slot(s, tz)}


def get_business_info(ctx: ToolContext) -> dict:
    b = ctx.business
    hours = {}
    for key, name in zip(WEEKDAY_KEYS, WEEKDAY_NAMES):
        h = b["hours"].get(key)
        hours[name] = "closed" if not h else (
            f"{spoken_time(datetime.fromisoformat('2000-01-01T' + h[0]))} to "
            f"{spoken_time(datetime.fromisoformat('2000-01-01T' + h[1]))}")
    runs = []  # consecutive weekdays with the same hours: "Monday to Friday 9 AM to 6 PM"
    for d, h in hours.items():
        if runs and runs[-1][2] == h:
            runs[-1][1] = d
        else:
            runs.append([d, d, h])
    open_days = [f"{a if a == z else f'{a} to {z}'} {h}" for a, z, h in runs if h != "closed"]
    ctx.info_given = True
    return {"name": b["business"]["name"], "address": b["business"]["address"], "hours_by_weekday": hours,
            "services": [{"id": s["id"], "name": s["name"], "minutes": s["minutes"]} for s in b["services"]],
            "policies": b["business"]["policies"],
            "speak": f"We're open {', '.join(open_days)}, and closed otherwise. "
                     f"We're at {b['business']['address']}."}


def check_availability(ctx: ToolContext, service_id: str, date: str, part_of_day: str = "any",
                       preferred_time: str | None = None) -> dict:
    service = _service(ctx, service_id)
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ToolInputError("date must be YYYY-MM-DD")
    if part_of_day not in ("morning", "afternoon", "any"):
        raise ToolInputError("part_of_day must be morning, afternoon or any")
    pref = None
    if preferred_time:
        try:
            pref = datetime.strptime(preferred_time, "%H:%M").time()
        except ValueError:
            raise ToolInputError("preferred_time must be HH:MM")
    b, tz = ctx.business, ctx.business["tz"]
    today = ctx.now().astimezone(tz).date()
    base = {"service_id": service_id, "date": date, "slots": []}
    if day < today:
        return {**base, "none_reason": "past_date", "speak": "That date is in the past."}
    if day > today + timedelta(days=b["booking"]["horizon_days"]):
        return {**base, "none_reason": "beyond_horizon",
                "speak": f"I can only book up to {b['booking']['horizon_days']} days ahead."}
    if opening_hours(b, day) is None:
        return {**base, "none_reason": "closed", "speak": f"We're closed on {WEEKDAY_NAMES[day.weekday()]}s."}
    slots = _free_slots(ctx, service, day)
    if part_of_day != "any":
        slots = [(s, e) for s, e in slots if (s.astimezone(tz).hour < 12) == (part_of_day == "morning")]
    n, spacing = b["booking"]["max_slots_offered"], b["booking"]["offer_spacing_minutes"]
    preferred = datetime.combine(day, pref, tzinfo=tz) if pref else None
    offered = pick_offer(slots, n, spacing, preferred)
    if not offered:
        return {**base, "none_reason": "fully_booked", "speak": "There's nothing free then."}
    return {**base, "slots": [_slot_json(ctx, s, e) for s, e in offered],
            "more_available": len(slots) - len(offered)}


def book_appointment(ctx: ToolContext, service_id: str, start: str, caller_name: str, phone: str,
                     confirmed: bool) -> dict:
    if confirmed is not True or not is_explicit_yes(ctx.last_caller_text):
        # Guard in code, not only in the prompt: the caller's latest turn must be an explicit yes.
        return {"status": "not_confirmed", "speak": "I need a clear yes from you before I book it."}
    service = _service(ctx, service_id)
    try:
        st = datetime.fromisoformat(start)
    except (TypeError, ValueError):
        raise ToolInputError("start must be ISO 8601")
    if st.tzinfo is None:
        raise ToolInputError("start must include a UTC offset")
    name = " ".join((caller_name or "").split())
    if not (1 <= len(name) <= 80):
        raise ToolInputError("caller_name is required (max 80 chars)")
    digits = phone_digits(phone)
    if not (6 <= len(digits) <= 15):
        raise ToolInputError("phone must have 6 to 15 digits")
    tz, cal_id = ctx.business["tz"], ctx.calendar.calendar_id
    end = st + timedelta(minutes=service["minutes"])

    # Idempotency: the same booking requested twice in one call returns the first result.
    prior = ctx.store.one("SELECT code FROM bookings WHERE call_id=? AND service_id=? AND start=? AND status='active'",
                          ctx.call_id, service_id, utc_iso(st))
    if prior:
        return _booked(ctx, prior["code"], service, st)

    with BOOKING_LOCK:
        day = st.astimezone(tz).date()
        free = _free_slots(ctx, service, day)  # re-query free/busy right before inserting
        if (st, end) not in free:
            bk = ctx.business["booking"]
            # nearest to the lost slot: a caller who wanted the afternoon must not be offered 9 AM
            alts = [_slot_json(ctx, s, e)
                    for s, e in pick_offer(free, bk["max_slots_offered"], bk["offer_spacing_minutes"], preferred=st)]
            return {"status": "slot_taken", "alternatives": alts,
                    "speak": "Sorry, that time has just been taken."}
        code = new_code()
        try:
            ctx.store.run("INSERT INTO bookings(code,service_id,start,end,caller_name,phone,calendar_id,call_id,"
                          "status,created_at) VALUES(?,?,?,?,?,?,?,?,'active',?)", code, service_id, utc_iso(st),
                          utc_iso(end), name, digits, cal_id, ctx.call_id, now_iso())
        except sqlite3.IntegrityError:  # backstop: another active booking already starts here
            return {"status": "slot_taken", "alternatives": [], "speak": "Sorry, that time has just been taken."}
        try:
            event_id = ctx.calendar.insert(
                event_id_for(code), st, end, f"{service['name'].title()} - {name}",
                f"Booked by the AI receptionist.\nCaller: {name}\nPhone: {digits}\nCode: {code}")
        except CalendarError:
            ctx.store.run("DELETE FROM bookings WHERE code=?", code)  # nothing booked unless the event exists
            raise
        ctx.store.run("UPDATE bookings SET gcal_event_id=? WHERE code=?", event_id, code)
    ctx.booked.append(code)
    return _booked(ctx, code, service, st)


def _booked(ctx, code, service, st):
    return {"status": "booked", "code": code, "start": st.astimezone(ctx.business["tz"]).isoformat(),
            "speak": f"You're booked for {with_article(service['name'])} on {spoken_slot(st, ctx.business['tz'])}. "
                     f"Your confirmation code is {spoken_digits(code)}."}


def _booking_json(ctx, r):
    st = datetime.fromisoformat(r["start"])
    svc = ctx.business["service_by_id"].get(r["service_id"], {"name": r["service_id"]})
    return {"code": r["code"], "service_id": r["service_id"], "start": st.astimezone(ctx.business["tz"]).isoformat(),
            "caller_name": r["caller_name"], "speak": f"{with_article(svc['name'])} on {spoken_slot(st, ctx.business['tz'])}"}


def find_booking(ctx: ToolContext, code: str | None = None, phone: str | None = None) -> dict:
    code = (code or "").strip().upper().replace(" ", "")
    digits = phone_digits(phone)
    if not code and not digits:
        raise ToolInputError("give a code or a phone number")
    rows = ctx.store.all("SELECT * FROM bookings WHERE status='active' AND start>=? AND (code=? OR phone=?) "
                         "ORDER BY start LIMIT 3", utc_iso(ctx.now()), code or None, digits or None)
    return {"bookings": [_booking_json(ctx, r) for r in rows]}


def cancel_booking(ctx: ToolContext, code: str) -> dict:
    code = (code or "").strip().upper().replace(" ", "")
    if not is_explicit_yes(ctx.last_caller_text):
        return {"status": "not_confirmed", "speak": "I need a clear yes from you before I cancel it."}
    r = ctx.store.one("SELECT * FROM bookings WHERE code=? AND status='active'", code)
    if not r:
        return {"status": "not_found", "speak": "I couldn't find an active booking with that code."}
    if r["gcal_event_id"]:
        ctx.calendar.delete(r["gcal_event_id"])  # may raise CalendarError -> booking stays active
    ctx.store.run("UPDATE bookings SET status='cancelled' WHERE code=?", code)
    return {"status": "cancelled", "speak": "Your booking is cancelled."}


def take_message(ctx: ToolContext, text: str, callback_phone: str | None = None) -> dict:
    text = (text or "").strip()
    if not text:
        raise ToolInputError("message text is empty")
    ctx.store.run("INSERT INTO messages_left(call_id,text,callback_phone,created_at) VALUES(?,?,?,?)",
                  ctx.call_id, text[:2000], phone_digits(callback_phone) or None, now_iso())
    ctx.messages += 1
    return {"status": "saved", "speak": "I've passed your message on, and someone will call you back."}


def end_call(ctx: ToolContext, reason: str) -> dict:
    ctx.ended, ctx.end_reason = True, reason
    return {"status": "ending"}


FUNCS = {f.__name__: f for f in (get_business_info, check_availability, book_appointment, find_booking,
                                 cancel_booking, take_message, end_call)}


def run_tool(ctx: ToolContext, name: str, args: dict) -> tuple[dict, bool]:
    """Returns (result, is_error). Never raises: a failed tool still yields a result for the model."""
    fn = FUNCS.get(name)
    if fn is None:
        return {"error": f"unknown tool {name}"}, True
    if not isinstance(args, dict):
        return {"error": "arguments must be an object"}, True
    try:
        return fn(ctx, **args), False
    except TypeError as e:  # missing / unexpected argument names
        return {"error": f"bad arguments: {e}"}, True
    except ToolInputError as e:
        return {"error": str(e)}, True
    except CalendarError as e:
        return {"status": "error", "error": str(e), "speak": "I can't reach our calendar right now."}, True
    except Exception as e:  # a bug or a database error must still produce a tool_result
        logging.getLogger("voicedesk.tools").exception("tool %s crashed", name)
        return {"status": "error", "error": f"internal error: {type(e).__name__}",
                "speak": "Something went wrong on our side."}, True
