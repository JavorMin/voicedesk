"""Settings: env (.env) + the business placeholder file. One place for the model id."""
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

MODEL = os.getenv("VOICEDESK_MODEL", "claude-opus-5-5")  # the one model config value
EFFORT = os.getenv("VOICEDESK_EFFORT", "low")
DB_PATH = Path(os.getenv("VOICEDESK_DB", ROOT / "data" / "voicedesk.sqlite3"))
BUSINESS_FILE = Path(os.getenv("VOICEDESK_BUSINESS", ROOT / "business.yaml"))


def load_business(path: Path = BUSINESS_FILE) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    data["tz"] = ZoneInfo(data["business"]["timezone"])  # needs tzdata on Windows
    data["service_by_id"] = {s["id"]: s for s in data["services"]}
    return data


BUSINESS = load_business()


def llm_mode() -> str:
    """'claude' when Anthropic credentials are configured, else the offline stand-in.
    VOICEDESK_LLM=claude forces the real path (e.g. after `ant auth login`, which sets no env var)."""
    forced = os.getenv("VOICEDESK_LLM")
    if forced in ("claude", "offline"):
        return forced
    return "claude" if (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")) else "offline"


def calendar_mode() -> str:
    forced = os.getenv("VOICEDESK_CALENDAR")
    if forced in ("google", "local"):
        return forced
    creds = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    return "google" if creds and Path(creds).exists() and os.getenv("GCAL_CALENDAR_ID") else "local"


def voice_mode() -> str:
    """'livekit' = cascaded Deepgram -> brain -> ElevenLabs over LiveKit; 'browser' = Web Speech demo transport."""
    keys = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "DEEPGRAM_API_KEY", "ELEVEN_API_KEY")
    return "livekit" if all(os.getenv(k) for k in keys) else "browser"


def modes() -> dict:
    m = {"llm": llm_mode(), "calendar": calendar_mode(), "voice": voice_mode()}
    m["offline"] = m["llm"] == "offline" or m["calendar"] == "local" or m["voice"] == "browser"
    return m
