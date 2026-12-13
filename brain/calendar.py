"""Slot logic (pure functions) + two calendar backends behind one interface:
LocalCalendar (SQLite, offline stand-in) and GoogleCalendar (service account).
Nothing here imports the voice framework."""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .db import Store, utc_iso

UTC = timezone.utc
WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


class CalendarError(Exception):
    """The calendar backend failed (network, auth, quota, ...)."""


def opening_hours(business: dict, day: date) -> tuple[time, time] | None:
    h = business["hours"].get(WEEKDAY_KEYS[day.weekday()])
    return (time.fromisoformat(h[0]), time.fromisoformat(h[1])) if h else None


def day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """[local midnight, next local midnight) as UTC instants (23 or 25 h long on DST days)."""
    start = datetime.combine(day, time(0), tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


def compute_slots(day: date, hours: tuple[time, time] | None, busy: list[tuple[datetime, datetime]],
                  minutes: int, *, tz: ZoneInfo, grid: int, buffer: int,
                  earliest: datetime) -> list[tuple[datetime, datetime]]:
    """Open slots = business hours - busy (widened by buffer) - anything before `earliest`,
    cut into `minutes`-long slots on a `grid`-minute grid. All arithmetic on absolute (UTC)
    instants, so DST days get the right number of real hours."""
    if hours is None:
        return []
    t = datetime.combine(day, hours[0], tzinfo=tz).astimezone(UTC)
    close = datetime.combine(day, hours[1], tzinfo=tz).astimezone(UTC)
    dur, step, buf = timedelta(minutes=minutes), timedelta(minutes=grid), timedelta(minutes=buffer)
    blocked = [(s - buf, e + buf) for s, e in busy]
    out = []
    while t + dur <= close:
        end = t + dur
        if t >= earliest and not any(s < end and t < e for s, e in blocked):
            out.append((t, end))
        t += step
    return out


# --- spoken forms ----------------------------------------------------------
def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def spoken_time(dt: datetime) -> str:
    h12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{h12} {ampm}" if dt.minute == 0 else f"{h12}:{dt.minute:02d} {ampm}"


def spoken_day(d: date) -> str:
    return f"{WEEKDAY_NAMES[d.weekday()]} the {ordinal(d.day)}"


def spoken_slot(start: datetime, tz: ZoneInfo) -> str:
    local = start.astimezone(tz)
    return f"{spoken_day(local.date())} at {spoken_time(local)}"


def with_article(noun: str) -> str:
    return f"{'an' if noun[:1].lower() in tuple('aeiou') else 'a'} {noun}"


def spoken_digits(s: str) -> str:
    return ", ".join(ch for ch in s if ch.isalnum())


# --- backends --------------------------------------------------------------
class LocalCalendar:
    """Offline stand-in for Google Calendar: same three methods, events in SQLite."""
    mode = "local"

    def __init__(self, store: Store, calendar_id: str = "local"):
        self.store, self.calendar_id = store, calendar_id

    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        rows = self.store.all(
            "SELECT start, end FROM local_events WHERE calendar_id=? AND status='confirmed'"
            " AND start < ? AND end > ? ORDER BY start", self.calendar_id, utc_iso(end), utc_iso(start))
        return [(datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])) for r in rows]

    def insert(self, event_id: str, start: datetime, end: datetime, summary: str, description: str) -> str:
        # Same id twice = the retry of one insert, so it is idempotent (Google answers 409 there).
        self.store.run("INSERT OR IGNORE INTO local_events(id, calendar_id, start, end, summary, description)"
                       " VALUES(?,?,?,?,?,?)", event_id, self.calendar_id, utc_iso(start), utc_iso(end),
                       summary, description)
        return event_id

    def delete(self, event_id: str) -> None:
        self.store.run("UPDATE local_events SET status='cancelled' WHERE calendar_id=? AND id=?",
                       self.calendar_id, event_id)

    def events(self, start: datetime, end: datetime) -> list[dict]:
        return self.store.all(
            "SELECT id, start, end, summary FROM local_events WHERE calendar_id=? AND status='confirmed'"
            " AND start < ? AND end > ? ORDER BY start", self.calendar_id, utc_iso(end), utc_iso(start))


class GoogleCalendar:
    """Google Calendar API v3 with a service account. Pass `service` to inject a stub in tests."""
    mode = "google"
    SCOPES = ["https://www.googleapis.com/auth/calendar"]

    def __init__(self, calendar_id: str, tz: ZoneInfo, credentials_file: str | None = None, service=None):
        self.calendar_id, self.tz = calendar_id, tz
        if service is None:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build
            creds = service_account.Credentials.from_service_account_file(credentials_file, scopes=self.SCOPES)
            service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self.svc = service

    def _call(self, request):
        from googleapiclient.errors import HttpError
        try:
            return request.execute(num_retries=1)
        except HttpError as e:
            raise CalendarError(f"google calendar HTTP {e.resp.status}") from e
        except Exception as e:  # network errors, timeouts, auth refresh failures
            raise CalendarError(f"google calendar: {type(e).__name__}") from e

    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        body = {"timeMin": utc_iso(start), "timeMax": utc_iso(end), "items": [{"id": self.calendar_id}]}
        r = self._call(self.svc.freebusy().query(body=body))
        cal = r.get("calendars", {}).get(self.calendar_id, {})
        if cal.get("errors"):
            raise CalendarError(f"freebusy errors: {cal['errors']}")
        parse = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
        return [(parse(b["start"]), parse(b["end"])) for b in cal.get("busy", [])]

    def insert(self, event_id: str, start: datetime, end: datetime, summary: str, description: str) -> str:
        from googleapiclient.errors import HttpError
        tzname = self.tz.key
        body = {"id": event_id, "summary": summary, "description": description,
                "start": {"dateTime": start.astimezone(self.tz).isoformat(), "timeZone": tzname},
                "end": {"dateTime": end.astimezone(self.tz).isoformat(), "timeZone": tzname}}
        try:
            self.svc.events().insert(calendarId=self.calendar_id, body=body).execute(num_retries=1)
        except HttpError as e:
            if e.resp.status != 409:  # 409 = this id already exists = an earlier attempt succeeded
                raise CalendarError(f"google calendar HTTP {e.resp.status}") from e
        except Exception as e:
            raise CalendarError(f"google calendar: {type(e).__name__}") from e
        return event_id

    def delete(self, event_id: str) -> None:
        self._call(self.svc.events().delete(calendarId=self.calendar_id, eventId=event_id))

    def events(self, start: datetime, end: datetime) -> list[dict]:
        return [{"id": None, "start": utc_iso(s), "end": utc_iso(e), "summary": "busy"}
                for s, e in self.busy(start, end)]


def make_calendar(store: Store, business: dict, mode: str):
    import os
    if mode == "google":
        return GoogleCalendar(os.environ["GCAL_CALENDAR_ID"], business["tz"],
                              credentials_file=os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
    return LocalCalendar(store)
