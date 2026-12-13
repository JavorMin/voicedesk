import re
import threading
from datetime import datetime

from brain.calendar import CalendarError
from brain.tools import (BOOKING_LOCK, event_id_for, is_explicit_yes, new_code, run_tool, tool_schemas)
from brain.config import BUSINESS


def avail(ctx, **kw):
    return run_tool(ctx, "check_availability", {"service_id": "demo", "date": "2026-12-17", **kw})


def book(ctx, start, yes="yes please", **kw):
    ctx.last_caller_text = yes
    args = {"service_id": "demo", "start": start, "caller_name": "Jane Placeholder", "phone": "0888 123 456",
            "confirmed": True, **kw}
    return run_tool(ctx, "book_appointment", args)


def test_schemas_are_strict_and_closed():
    for t in tool_schemas(BUSINESS):
        assert t["strict"] is True
        assert t["input_schema"]["additionalProperties"] is False
        assert set(t["input_schema"]["required"]) <= set(t["input_schema"]["properties"])
    assert tool_schemas(BUSINESS) == tool_schemas(BUSINESS)  # deterministic -> cacheable prefix


def test_availability_max_three_earliest_first(ctx):
    res, err = avail(ctx)
    assert not err and len(res["slots"]) == 3
    assert [s["start"][11:16] for s in res["slots"]] == ["09:00", "10:00", "11:00"]
    assert res["slots"][0]["speak"] == "Thursday the 17th at 9 AM"
    assert res["slots"][0]["start"].endswith("+02:00")  # ISO 8601 with offset


def test_availability_part_of_day_and_preferred_time(ctx):
    res, _ = avail(ctx, part_of_day="afternoon")
    assert all(s["start"][11:13] >= "12" for s in res["slots"])
    res, _ = avail(ctx, preferred_time="15:30")
    assert "15:30" in [s["start"][11:16] for s in res["slots"]]


def test_availability_rejects_past_closed_horizon_and_bad_input(ctx):
    assert avail(ctx, date="2026-12-01")[0]["none_reason"] == "past_date"
    assert avail(ctx, date="2026-12-20")[0]["none_reason"] == "closed"
    assert avail(ctx, date="2027-02-01")[0]["none_reason"] == "beyond_horizon"
    assert avail(ctx, date="17/12/2026")[1] is True
    assert run_tool(ctx, "check_availability", {"service_id": "nope", "date": "2026-12-17"})[1] is True
    assert run_tool(ctx, "check_availability", {"date": "2026-12-17"})[1] is True  # missing arg


def test_booking_requires_explicit_yes_in_code(ctx):
    start = "2026-12-17T10:00:00+02:00"
    for not_yes in ("maybe", "no", "yes... actually wait", ""):
        res, _ = book(ctx, start, yes=not_yes)
        assert res["status"] == "not_confirmed", not_yes
    res, _ = book(ctx, start, confirmed=False)
    assert res["status"] == "not_confirmed"
    assert ctx.store.all("SELECT * FROM bookings") == []


def test_booking_writes_db_and_calendar_with_idempotent_id(ctx):
    res, err = book(ctx, "2026-12-17T10:00:00+02:00")
    assert not err and res["status"] == "booked" and re.fullmatch(r"[A-Z0-9]{6}", res["code"])
    row = ctx.store.one("SELECT * FROM bookings")
    assert row["gcal_event_id"] == event_id_for(res["code"])
    assert re.fullmatch(r"[a-v0-9]{5,1024}", row["gcal_event_id"])  # Google's base32hex id rule
    ev = ctx.store.one("SELECT * FROM local_events")
    assert ev["id"] == row["gcal_event_id"] and "0888123456" in ev["description"]
    again, _ = book(ctx, "2026-12-17T10:00:00+02:00")  # retried in the same call -> same booking
    assert again["code"] == res["code"]
    assert len(ctx.store.all("SELECT * FROM bookings")) == 1
    ctx.calendar.insert(row["gcal_event_id"], datetime.fromisoformat(row["start"]),
                        datetime.fromisoformat(row["end"]), "dup", "")  # retried insert: no 2nd event
    assert len(ctx.store.all("SELECT * FROM local_events")) == 1


def test_overlapping_slot_is_taken_with_alternatives(ctx):
    book(ctx, "2026-12-17T10:00:00+02:00")
    ctx.call_id = "c2"
    res, _ = book(ctx, "2026-12-17T10:30:00+02:00")  # overlaps 10:00-10:45 (+ buffer)
    assert res["status"] == "slot_taken" and res["alternatives"]


def test_spoken_confirmation_uses_the_right_article(ctx):
    res, _ = book(ctx, "2026-12-17T10:00:00+02:00", service_id="fitting")
    assert "an equipment fitting" in res["speak"]


def test_taken_afternoon_slot_offers_nearby_times(ctx):
    book(ctx, "2026-12-17T15:00:00+02:00")
    ctx.call_id = "c2"
    res, _ = book(ctx, "2026-12-17T15:00:00+02:00")
    assert res["status"] == "slot_taken" and len(res["alternatives"]) == 3
    assert all("13" <= s["start"][11:13] <= "17" for s in res["alternatives"])  # not 9 AM


def test_booking_outside_hours_or_off_grid_is_rejected(ctx):
    assert book(ctx, "2026-12-17T20:00:00+02:00")[0]["status"] == "slot_taken"
    assert book(ctx, "2026-12-17T10:07:00+02:00")[0]["status"] == "slot_taken"
    assert book(ctx, "2026-12-17T10:00:00")[1] is True  # no offset -> invalid input
    assert book(ctx, "2026-12-17T10:00:00+02:00", phone="12")[1] is True


def test_two_callers_race_for_one_slot(ctx, store):
    from brain.tools import ToolContext
    results = []
    barrier = threading.Barrier(2)

    def caller(cid):
        c = ToolContext(store=store, calendar=ctx.calendar, business=BUSINESS, call_id=cid, now=ctx.now,
                        last_caller_text="yes")
        barrier.wait()
        results.append(run_tool(c, "book_appointment", {"service_id": "fitting", "start": "2026-12-18T11:00:00+02:00",
                                                        "caller_name": f"Caller {cid}", "phone": "0888000000",
                                                        "confirmed": True})[0]["status"])

    threads = [threading.Thread(target=caller, args=(f"race{i}",)) for i in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["booked", "slot_taken"]
    assert len(store.all("SELECT * FROM bookings WHERE status='active'")) == 1
    assert not BOOKING_LOCK.locked()


def test_db_unique_index_is_a_backstop(ctx, store):
    import sqlite3
    import pytest
    store.run("INSERT INTO bookings(code,service_id,start,end,calendar_id,status) VALUES('AAAAA2','demo','x','y','local','active')")
    with pytest.raises(sqlite3.IntegrityError):
        store.run("INSERT INTO bookings(code,service_id,start,end,calendar_id,status) VALUES('AAAAA3','demo','x','y','local','active')")
    store.run("UPDATE bookings SET status='cancelled' WHERE code='AAAAA2'")  # cancelled frees the slot
    store.run("INSERT INTO bookings(code,service_id,start,end,calendar_id,status) VALUES('AAAAA3','demo','x','y','local','active')")


def test_calendar_failure_on_insert_leaves_nothing_booked(ctx):
    class Failing:
        mode, calendar_id = "local", "local"
        busy = ctx.calendar.busy

        def insert(self, *a):
            raise CalendarError("timeout")
    ctx.calendar = Failing()
    res, err = book(ctx, "2026-12-17T10:00:00+02:00")
    assert err and res["status"] == "error"
    assert ctx.store.all("SELECT * FROM bookings") == []


def test_cancel_frees_the_slot_and_needs_yes(ctx):
    code = book(ctx, "2026-12-17T10:00:00+02:00")[0]["code"]
    ctx.last_caller_text = "hmm"
    assert run_tool(ctx, "cancel_booking", {"code": code})[0]["status"] == "not_confirmed"
    ctx.last_caller_text = "yes cancel it"
    assert run_tool(ctx, "cancel_booking", {"code": code})[0]["status"] == "cancelled"
    assert ctx.store.one("SELECT status FROM local_events")["status"] == "cancelled"
    ctx.call_id = "c9"
    assert book(ctx, "2026-12-17T10:00:00+02:00")[0]["status"] == "booked"


def test_find_booking_and_take_message(ctx):
    code = book(ctx, "2026-12-17T10:00:00+02:00")[0]["code"]
    assert run_tool(ctx, "find_booking", {"code": code.lower()})[0]["bookings"][0]["code"] == code
    assert run_tool(ctx, "find_booking", {"phone": "0888-123-456"})[0]["bookings"]
    assert run_tool(ctx, "find_booking", {})[1] is True
    assert run_tool(ctx, "take_message", {"text": "call me", "callback_phone": "+359 888"})[0]["status"] == "saved"
    assert run_tool(ctx, "take_message", {"text": "  "})[1] is True
    assert run_tool(ctx, "no_such_tool", {})[1] is True


def test_yes_detection():
    for y in ("yes", "Yes please", "yeah go ahead", "that's right", "correct", "sure, book it"):
        assert is_explicit_yes(y), y
    for n in ("no", "not yet", "yes, actually wait", "okay what about Friday", "hmm", ""):
        assert not is_explicit_yes(n), n
    codes = {new_code() for _ in range(500)}
    assert len(codes) == 500
    assert all(any(c.isdigit() for c in x) and any(c.isalpha() for c in x) for x in codes)


def test_every_generated_code_is_recognised_when_read_back():
    from brain.offline import parse_code
    for _ in range(300):
        code = new_code()
        assert parse_code(", ".join(code)) == code and parse_code(f"my code is {code.lower()}") == code
