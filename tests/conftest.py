import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VOICEDESK_LLM", "offline")       # tests never call paid services
os.environ.setdefault("VOICEDESK_CALENDAR", "local")
os.environ["VOICEDESK_DB"] = str(Path(__import__("tempfile").mkdtemp()) / "import-time.sqlite3")  # never touch data/

from brain.config import BUSINESS  # noqa: E402
from brain.calendar import LocalCalendar  # noqa: E402
from brain.db import Store  # noqa: E402
from brain.tools import ToolContext  # noqa: E402

MONDAY_9AM = datetime.fromisoformat("2026-12-14T09:00:00+02:00")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.sqlite3")


@pytest.fixture
def ctx(store):
    return ToolContext(store=store, calendar=LocalCalendar(store), business=BUSINESS, call_id="c1",
                       now=lambda: MONDAY_9AM)
