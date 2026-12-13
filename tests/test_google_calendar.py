"""The REAL Google Calendar adapter with a stubbed HTTP layer (no credentials, no network)."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httplib2
import pytest
from googleapiclient.discovery import build

from brain.calendar import CalendarError, GoogleCalendar
from brain.tools import ToolContext, run_tool
from brain.config import BUSINESS
from tests.conftest import MONDAY_9AM

TZ = ZoneInfo("Europe/Sofia")
CAL = "demo-calendar@group.calendar.google.com"


class RecordingHttp:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []

    def request(self, uri, method="GET", body=None, headers=None, **kw):
        self.requests.append({"uri": uri, "method": method, "body": json.loads(body) if body else None})
        status, content = self.responses.pop(0)
        return httplib2.Response({"status": status}), json.dumps(content).encode()


def gcal(responses):
    http = RecordingHttp(responses)
    return GoogleCalendar(CAL, TZ, service=build("calendar", "v3", http=http, static_discovery=True)), http


def test_freebusy_request_and_parse():
    cal, http = gcal([(200, {"kind": "calendar#freeBusy", "calendars": {CAL: {"busy": [
        {"start": "2026-12-17T08:00:00Z", "end": "2026-12-17T09:00:00Z"}]}}})])
    lo, hi = datetime(2026, 12, 16, 22, tzinfo=ZoneInfo("UTC")), datetime(2026, 12, 17, 22, tzinfo=ZoneInfo("UTC"))
    busy = cal.busy(lo, hi)
    assert busy == [(datetime.fromisoformat("2026-12-17T08:00:00+00:00"), datetime.fromisoformat("2026-12-17T09:00:00+00:00"))]
    req = http.requests[0]
    assert req["method"] == "POST" and req["uri"].split("?")[0].endswith("/calendar/v3/freeBusy")
    assert req["body"] == {"timeMin": "2026-12-16T22:00:00+00:00", "timeMax": "2026-12-17T22:00:00+00:00", "items": [{"id": CAL}]}


def test_freebusy_calendar_error_raises():
    cal, _ = gcal([(200, {"calendars": {CAL: {"errors": [{"domain": "global", "reason": "notFound"}]}}})])
    with pytest.raises(CalendarError):
        cal.busy(MONDAY_9AM, MONDAY_9AM)
    cal, _ = gcal([(403, {"error": {"code": 403, "message": "forbidden"}})])
    with pytest.raises(CalendarError):
        cal.busy(MONDAY_9AM, MONDAY_9AM)


def test_insert_body_and_idempotent_409():
    cal, http = gcal([(200, {"id": "vdbkabc234"}), (409, {"error": {"code": 409, "message": "The requested identifier already exists."}})])
    st, en = datetime(2026, 12, 17, 10, tzinfo=TZ), datetime(2026, 12, 17, 10, 45, tzinfo=TZ)
    assert cal.insert("vdbkabc234", st, en, "Product Demo - Jane", "Caller: Jane\nPhone: 0888") == "vdbkabc234"
    req = http.requests[0]
    assert req["uri"].split("?")[0].endswith(f"/calendars/{CAL.replace('@', '%40')}/events")
    assert req["body"] == {"id": "vdbkabc234", "summary": "Product Demo - Jane", "description": "Caller: Jane\nPhone: 0888",
                           "start": {"dateTime": "2026-12-17T10:00:00+02:00", "timeZone": "Europe/Sofia"},
                           "end": {"dateTime": "2026-12-17T10:45:00+02:00", "timeZone": "Europe/Sofia"}}
    assert "attendees" not in req["body"]  # service accounts cannot invite without domain-wide delegation
    assert cal.insert("vdbkabc234", st, en, "x", "y") == "vdbkabc234"  # retry after success -> 409 -> fine


def test_insert_server_error_raises_and_booking_is_rolled_back(store):
    cal, _ = gcal([(200, {"calendars": {CAL: {"busy": []}}}), (500, {"error": {"code": 500}}), (500, {"error": {"code": 500}})])
    ctx = ToolContext(store=store, calendar=cal, business=BUSINESS, call_id="g1", now=lambda: MONDAY_9AM,
                      last_caller_text="yes")
    res, err = run_tool(ctx, "book_appointment", {"service_id": "demo", "start": "2026-12-17T10:00:00+02:00",
                                                  "caller_name": "Jane", "phone": "0888123456", "confirmed": True})
    assert err and res["status"] == "error"
    assert store.all("SELECT * FROM bookings") == []


def test_booking_through_tools_uses_google_calendar(store):
    cal, http = gcal([(200, {"calendars": {CAL: {"busy": []}}}), (200, {"id": "x"})])
    ctx = ToolContext(store=store, calendar=cal, business=BUSINESS, call_id="g2", now=lambda: MONDAY_9AM,
                      last_caller_text="yes please")
    res, err = run_tool(ctx, "book_appointment", {"service_id": "demo", "start": "2026-12-17T10:00:00+02:00",
                                                  "caller_name": "Jane", "phone": "0888123456", "confirmed": True})
    assert not err and res["status"] == "booked"
    assert http.requests[1]["body"]["id"] == "vdbk" + res["code"].lower()
    assert store.one("SELECT calendar_id FROM bookings")["calendar_id"] == CAL


def test_delete():
    cal, http = gcal([(204, {})])
    cal.delete("vdbkabc234")
    assert http.requests[0]["method"] == "DELETE" and http.requests[0]["uri"].split("?")[0].endswith("/events/vdbkabc234")


def test_constructs_from_a_service_account_file(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    info = {"type": "service_account", "project_id": "placeholder", "private_key_id": "0", "private_key": key,
            "client_email": "voicedesk@placeholder.iam.gserviceaccount.com", "client_id": "0",
            "token_uri": "https://oauth2.googleapis.com/token"}
    f = tmp_path / "sa.json"
    f.write_text(json.dumps(info))
    cal = GoogleCalendar(CAL, TZ, credentials_file=str(f))  # no network until a request is executed
    assert cal.svc.freebusy and cal.svc.events
