from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from brain.calendar import compute_slots, day_bounds, spoken_slot

TZ = ZoneInfo("Europe/Sofia")
UTC = timezone.utc
EARLY = datetime(2000, 1, 1, tzinfo=UTC)


def local(s):
    return datetime.fromisoformat(s).replace(tzinfo=TZ)


def starts(slots):
    return [s.astimezone(TZ).strftime("%H:%M") for s, _ in slots]


def test_hours_grid_and_length():
    slots = compute_slots(date(2026, 12, 17), (time(9), time(11)), [], 60, tz=TZ, grid=30, buffer=0, earliest=EARLY)
    assert starts(slots) == ["09:00", "09:30", "10:00"]  # last one ends exactly at closing


def test_closed_day_has_no_slots():
    assert compute_slots(date(2026, 12, 20), None, [], 30, tz=TZ, grid=15, buffer=0, earliest=EARLY) == []


def test_busy_interval_and_buffer_are_excluded():
    busy = [(local("2026-12-17T10:00"), local("2026-12-17T11:00"))]
    slots = compute_slots(date(2026, 12, 17), (time(9), time(13)), busy, 30, tz=TZ, grid=15, buffer=10, earliest=EARLY)
    got = starts(slots)
    assert "09:15" in got and "09:30" not in got   # 09:30-10:00 ends inside the 10 min buffer
    assert "11:00" not in got and "11:15" in got   # buffer after the busy block
    assert not any("10:00" <= t < "11:00" for t in got)


def test_minimum_notice():
    earliest = local("2026-12-17T11:00")
    slots = compute_slots(date(2026, 12, 17), (time(9), time(13)), [], 60, tz=TZ, grid=60, buffer=0, earliest=earliest)
    assert starts(slots) == ["11:00", "12:00"]


def test_dst_spring_forward_day_has_one_hour_less():
    # Europe/Sofia: 2026-03-29 03:00 -> 04:00. Open 00:00-06:00 local = 5 real hours.
    normal = compute_slots(date(2026, 3, 22), (time(0), time(6)), [], 60, tz=TZ, grid=60, buffer=0, earliest=EARLY)
    dst = compute_slots(date(2026, 3, 29), (time(0), time(6)), [], 60, tz=TZ, grid=60, buffer=0, earliest=EARLY)
    assert len(normal) == 6 and len(dst) == 5
    assert "03:00" not in starts(dst)  # that wall time does not exist
    for s, e in dst:
        assert e - s == timedelta(hours=1)  # every slot is a real hour long


def test_dst_fall_back_day_has_one_hour_more():
    # 2026-10-25 04:00 -> 03:00. Open 00:00-06:00 local = 7 real hours.
    dst = compute_slots(date(2026, 10, 25), (time(0), time(6)), [], 60, tz=TZ, grid=60, buffer=0, earliest=EARLY)
    assert len(dst) == 7
    lo, hi = day_bounds(date(2026, 10, 25), TZ)
    assert hi - lo == timedelta(hours=25)


def test_spoken_form():
    assert spoken_slot(local("2026-12-17T14:30"), TZ) == "Thursday the 17th at 2:30 PM"
    assert spoken_slot(local("2026-12-01T09:00"), TZ) == "Tuesday the 1st at 9 AM"
    assert spoken_slot(local("2026-12-12T12:00"), TZ) == "Saturday the 12th at 12 PM"
