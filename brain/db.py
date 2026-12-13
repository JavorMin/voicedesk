"""SQLite store: calls, turns, tool calls, bookings, messages, and the local calendar's events.
All instants are stored as UTC ISO-8601 strings (same format, so string order = time order)."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, channel TEXT, caller_id TEXT, started_at TEXT, ended_at TEXT,
  outcome TEXT, prompt_version TEXT, model TEXT, llm_mode TEXT, calendar_mode TEXT, usage_json TEXT);
CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY, call_id TEXT, idx INTEGER, role TEXT, text TEXT,
  started_at TEXT, ended_at TEXT, interrupted INTEGER DEFAULT 0, stt_confidence REAL,
  t_eot_ms REAL, t_llm_first_token_ms REAL, t_tts_first_audio_ms REAL);
CREATE TABLE IF NOT EXISTS tool_calls(
  id INTEGER PRIMARY KEY, call_id TEXT, turn_idx INTEGER, name TEXT, args_json TEXT,
  result_json TEXT, ms REAL, error TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS bookings(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, service_id TEXT, start TEXT, end TEXT,
  caller_name TEXT, phone TEXT, gcal_event_id TEXT, calendar_id TEXT, call_id TEXT,
  status TEXT DEFAULT 'active', created_at TEXT);
-- one ACTIVE booking per start time per calendar (cancelled ones free the slot)
CREATE UNIQUE INDEX IF NOT EXISTS one_active_booking_per_start
  ON bookings(calendar_id, start) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS messages_left(
  id INTEGER PRIMARY KEY, call_id TEXT, text TEXT, callback_phone TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS local_events(
  id TEXT, calendar_id TEXT, start TEXT, end TEXT, summary TEXT, description TEXT,
  status TEXT DEFAULT 'confirmed', PRIMARY KEY (calendar_id, id));
"""


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self):
        # ponytail: one connection per operation; fine for SQLite at demo scale.
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def all(self, sql: str, *args) -> list[dict]:
        with self.conn() as c:
            return [dict(r) for r in c.execute(sql, args)]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def run(self, sql: str, *args) -> int:
        with self.conn() as c:
            return c.execute(sql, args).lastrowid

    # --- call log -------------------------------------------------------
    def add_tool_call(self, call_id, turn_idx, name, args, result, ms, error):
        self.run("INSERT INTO tool_calls(call_id,turn_idx,name,args_json,result_json,ms,error,created_at)"
                 " VALUES(?,?,?,?,?,?,?,?)", call_id, turn_idx, name, json.dumps(args),
                 json.dumps(result), ms, error, now_iso())
