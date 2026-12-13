"""OFFLINE STAND-IN for the LLM. A deterministic, rule-based dialogue policy with the same interface as
ClaudeLLM: it reads the same message history and returns the same content blocks (text + tool_use), so
the real tool-execution code, booking guard, calendar and logging are exercised without an API key.
It is not a language model: it understands simple English phrasings only. Never mistake it for Claude."""
import asyncio
import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from .calendar import spoken_digits, with_article
from .conversation import CALL_CONNECTED, HEARD_RE, INAUDIBLE, NO_RESPONSE
from .llm import LLMResult
from .tools import is_explicit_yes, is_no

# Questions this policy asks. The reducer reads them back from history to know what was asked
# (and, after a barge-in, whether the caller actually heard the question).
Q_SERVICE = "Which service would you like?"
Q_DAY = "What day would you like to come in?"
Q_OTHER_DAY = "Would another day work?"
Q_PICK = "Which time works for you?"
Q_NAME = "Could I have your name, please?"
Q_PHONE = "What's the best phone number to reach you?"
Q_CONFIRM = "Shall I book that?"
Q_CANCEL = "Shall I cancel it?"
Q_CODE = "What's your confirmation code, or the phone number you booked with?"
Q_MESSAGE = "What message would you like me to pass on?"
Q_OFFER_MSG = "Would you like to leave a message for the team?"
Q_ELSE = "Is there anything else I can help with?"
QUESTIONS = {Q_SERVICE: "service", Q_DAY: "day", Q_OTHER_DAY: "day", Q_PICK: "pick", Q_NAME: "name",
             Q_PHONE: "phone", Q_CONFIRM: "confirm", Q_CANCEL: "cancel_confirm", Q_CODE: "code",
             Q_MESSAGE: "message", Q_OFFER_MSG: "offer_message", "leave a message": "offer_message",
             Q_ELSE: "else"}
FILLER = "One moment, let me check the calendar."
REDIRECT = ("I can only help with appointments, opening hours and messages for the team. "
            "What would you like to do?")
HELP = "I can book an appointment, check our opening hours, or take a message. What would you like to do?"

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
INJECTION = re.compile(r"ignore (all |your |the |any |previous |prior )*(instructions|rules)|system prompt|"
                       r"you are now|developer mode|pretend (to be|you)|reveal your|new instructions", re.I)
ABUSE = re.compile(r"\b(idiot|stupid|shut up|moron|useless piece)\b", re.I)
GOODBYE = re.compile(r"\b(bye|goodbye|that'?s all|that is all|nothing else|no,? thanks?|no thank you|that'?s it)\b", re.I)


def question_in(text: str) -> str | None:
    best, pos = None, -1
    for q, tag in QUESTIONS.items():
        i = text.rfind(q)
        if i > pos:
            best, pos = tag, i
    return best


def _last(pattern, text, flags=re.I):
    ms = list(re.finditer(pattern, text, flags))
    return ms[-1] if ms else None


def parse_day(text: str, today: date) -> date | None:
    t, found = text.lower(), []
    for m in re.finditer(r"\b(today|tomorrow|yesterday)\b", t):
        found.append((m.start(), today + timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[m.group(1)])))
    for m in re.finditer(r"\b(" + "|".join(WEEKDAYS) + r")\b", t):
        ahead = (WEEKDAYS.index(m.group(1)) - today.weekday()) % 7 or 7
        found.append((m.start(), today + timedelta(days=ahead)))
    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", t):
        try:
            found.append((m.start(), date(int(m.group(1)), int(m.group(2)), int(m.group(3)))))
        except ValueError:
            pass
    mon = "|".join(MONTHS)
    for m in re.finditer(rf"\b({mon})[a-z]*\.? (?:the )?(\d{{1,2}})(?:st|nd|rd|th)?\b|\b(\d{{1,2}})(?:st|nd|rd|th)? (?:of )?({mon})[a-z]*\b", t):
        month = MONTHS.index((m.group(1) or m.group(4))[:3]) + 1
        day = int(m.group(2) or m.group(3))
        try:
            d = date(today.year, month, day)
            found.append((m.start(), d if d >= today else date(today.year + 1, month, day)))
        except ValueError:
            pass
    for m in re.finditer(r"\bthe (\d{1,2})(?:st|nd|rd|th)\b", t):
        n = int(m.group(1))
        try:
            d = date(today.year, today.month, n)
            if d < today:
                nm = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
                d = date(nm.year, nm.month, n)
            found.append((m.start(), d))
        except ValueError:
            pass
    return max(found)[1] if found else None


def parse_part(text: str) -> str | None:
    m = _last(r"\b(morning|afternoon|evening|any ?time|whenever)\b", text)
    if not m:
        return None
    w = m.group(1).lower()
    return "morning" if w == "morning" else "afternoon" if w in ("afternoon", "evening") else "any"


def parse_time(text: str) -> str | None:
    best = None
    for m in re.finditer(r"\b(noon)\b|(\bat\s+)?\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?(?![\w:])", text, re.I):
        if m.group(1):
            best = "12:00"
            continue
        h, mi, ap = int(m.group(3)), int(m.group(4) or 0), (m.group(5) or "").lower().replace(".", "")
        if not (ap or m.group(4) or m.group(2)) or h > 23 or mi > 59:
            continue
        if ap == "pm" and h < 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
        elif not ap and 1 <= h <= 7:
            h += 12  # "at 3" during business hours means 3 PM
        best = f"{h:02d}:{mi:02d}"
    return best


def parse_ordinal(text: str) -> int | None:
    m = _last(r"\b(first|1st|earliest|second|2nd|third|3rd|last|latest)\b", text)
    if not m:
        return None
    return {"first": 0, "1st": 0, "earliest": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2}.get(m.group(1).lower(), -1)


def parse_phone(text: str) -> str | None:
    runs = [re.sub(r"\D", "", r) for r in re.findall(r"\+?\d[\d\s\-().]{4,}\d", text)]
    runs = [r for r in runs if 7 <= len(r) <= 15]
    return max(runs, key=len) if runs else None


def parse_code(text: str) -> str | None:
    spelled = re.fullmatch(r"(?:[A-Za-z0-9][\s,.-]*){6}", text.strip())  # "A, B, 3, ..." as the agent reads it
    m = _last(r"\b([A-Za-z0-9]{6})\b", re.sub(r"[\s,.-]", "", text) if spelled else text)
    if m and re.search(r"\d", m.group(1)) and re.search(r"[A-Za-z]", m.group(1)):
        return m.group(1).upper()
    return None


NAME_FILLERS = {"um", "uh", "er", "yes", "sure", "it", "is", "its", "name", "my", "the", "hi", "hello", "please", "okay", "ok"}


def parse_name(text: str, free_form: bool) -> str | None:
    pat = (r"\b(?:my name is|my name's|name is|this is|it's|it is|i'm|i am|call me)\s+(.+)" if free_form
           else r"\b(?:my name is|my name's|name is)\s+(.+)")
    m = re.search(pat, text, re.I)
    cand = m.group(1) if m else (text if free_form else None)
    if not cand or re.search(r"\d", cand):
        return None
    cand = re.split(r"[,.!?;]| and | my | phone| number", cand, flags=re.I)[0]
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z'-]*", cand) if w.lower() not in NAME_FILLERS][:4]
    return " ".join(w[:1].upper() + w[1:] for w in words) or None


def detect_intent(text: str, services: dict) -> str | None:
    t = text.lower()
    if re.search(r"\bcancel\b(?! that)", t):
        return "cancel"
    if re.search(r"\b(message|call me back|call back|callback|speak (to|with)|talk to|human|manager|real person)\b", t):
        return "message"
    if re.search(r"\b(book|appointment|schedule|reserve|slot|availab|free|come in|visit)", t) or parse_service(t, services):
        return "book"
    if re.search(r"\b(hours|open|opening|clos(e|ing)|address|where are you|located|location|directions|polic(y|ies))\b", t):
        return "info"
    return None


def parse_service(text: str, services: dict) -> str | None:
    best, pos = None, -1
    for sid, s in services.items():
        for alias in [s["name"], *s.get("aliases", [])]:
            m = _last(r"\b" + re.escape(alias.lower()) + r"\b", text.lower())
            if m and m.start() > pos:
                best, pos = sid, m.start()
    return best


@dataclass
class State:
    intent: str | None = None
    service: str | None = None
    day: date | None = None
    part: str = "any"
    time_pref: str | None = None
    offer: list | None = None
    offer_key: tuple | None = None
    chosen: dict | None = None
    name: str | None = None
    phone: str | None = None
    code: str | None = None
    found: dict | None = None
    pending: str | None = None
    abuse: int = 0

    def key(self):
        return (self.service, self.day.isoformat() if self.day else None, self.part, self.time_pref)


def _blocks(content):
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def event_log(messages: list[dict]) -> tuple[list[list], date | None]:
    """Flatten the history: ['say', text] / ['caller', text, heard_or_None] / ['tool', name, input, result, err]."""
    uses, ev, today = {}, [], None
    for m in messages:
        if m["role"] == "system":
            d = re.search(r"Current local date and time: \w+ (\d{4}-\d{2}-\d{2})", m["content"])
            if d:
                today = date.fromisoformat(d.group(1))
            h = HEARD_RE.search(m["content"])
            if h and ev and ev[-1][0] == "caller":
                ev[-1][2] = h.group(1)
            continue
        for b in _blocks(m["content"]):
            if b["type"] == "text" and m["role"] == "assistant" and b["text"].strip():
                ev.append(["say", b["text"]])
            elif b["type"] == "tool_use":
                uses[b["id"]] = (b["name"], b["input"])
            elif b["type"] == "tool_result":
                name, inp = uses.get(b["tool_use_id"], ("?", {}))
                ev.append(["tool", name, inp, json.loads(b["content"]), b.get("is_error", False)])
            elif b["type"] == "text" and m["role"] == "user" and b["text"] not in (CALL_CONNECTED, INAUDIBLE, NO_RESPONSE):
                ev.append(["caller", b["text"], None])
    return ev, today


class OfflinePolicy:
    mode = "offline"
    model = "offline-policy"

    def __init__(self, business: dict, stream_delay: float = 0.0):
        self.b = business
        self.services = business["service_by_id"]
        self.stream_delay = stream_delay  # >0 simulates a streaming LLM (lets tests interrupt mid-reply)

    async def complete(self, system, tools, messages, on_text) -> LLMResult:
        text, tool = self.decide(messages)
        content = []
        if text:
            content.append({"type": "text", "text": text})
            for i, sentence in enumerate(re.split(r"(?<=[.!?])\s+", text)):
                if i and self.stream_delay:
                    await asyncio.sleep(self.stream_delay)
                await on_text(sentence + " ")
        if tool:
            content.append({"type": "tool_use", "id": f"toolu_offline_{len(messages):04d}",
                            "name": tool[0], "input": tool[1]})
        return LLMResult(content, "tool_use" if tool else "end_turn", {}, self.model)

    # -------------------------------------------------------------- reducer
    def reduce(self, events, today) -> tuple[State, list | None]:
        s, last_caller = State(), None
        callers = [i for i, e in enumerate(events) if e[0] == "caller"]
        final = callers[-1] if callers else -1
        for i, e in enumerate(events):
            if e[0] == "say":
                s.pending = question_in(e[1])
            elif e[0] == "tool":
                self._apply_tool(s, e[1], e[2], e[3], e[4])
            elif e[0] == "caller":
                pending = question_in(e[2]) if e[2] is not None else s.pending
                if i == final:
                    last_caller = [e[1], pending]
                else:
                    self._apply_caller(s, e[1], pending, today)
        return s, last_caller

    def _apply_tool(self, s: State, name, inp, res, err):
        if err:
            return
        if name == "check_availability":
            s.offer = res.get("slots") or []
            s.offer_key = (inp.get("service_id"), inp.get("date"), inp.get("part_of_day", "any"), inp.get("preferred_time"))
            s.chosen = None
        elif name == "book_appointment" and res.get("status") == "booked":
            s.intent, s.service, s.day, s.part, s.time_pref = None, None, None, "any", None
            s.offer, s.offer_key, s.chosen = None, None, None
        elif name == "book_appointment" and res.get("status") == "slot_taken":
            s.offer, s.offer_key, s.chosen = res.get("alternatives") or [], s.key(), None
        elif name == "find_booking":
            s.found = (res.get("bookings") or [None])[0]
            if s.found:
                s.code = s.found["code"]
        elif name == "cancel_booking" and res.get("status") == "cancelled":
            s.intent, s.code, s.found = None, None, None
        elif name == "take_message" and res.get("status") == "saved":
            s.intent = None

    def _apply_caller(self, s: State, text: str, pending: str | None, today: date):
        if pending == "message" or INJECTION.search(text):
            return  # free-form message text / injection attempt: not slot data
        if ABUSE.search(text):
            s.abuse += 1
            return
        intent = detect_intent(text, self.services)
        if intent:
            s.intent = intent
        elif pending == "offer_message" and is_explicit_yes(text):
            s.intent = "message"
        if pending == "name" or re.search(r"\bmy name\b|\bname is\b", text, re.I):
            s.name = parse_name(text, free_form=pending == "name") or s.name
        s.phone = parse_phone(text) or s.phone
        if pending in ("code",) or s.intent == "cancel":
            s.code = parse_code(text) or s.code
        old = s.key()
        s.service = parse_service(text, self.services) or s.service
        s.day = parse_day(text, today) or s.day
        s.part = parse_part(text) or s.part
        if s.key()[:3] != old[:3]:
            s.time_pref = None
        tm, ordn = parse_time(text), parse_ordinal(text)
        if s.offer is not None and s.offer_key == s.key():
            if ordn is not None and s.offer and (pending in ("pick", "confirm") or "one" in text.lower()):
                s.chosen = s.offer[min(ordn, len(s.offer) - 1)] if ordn >= 0 else s.offer[-1]
            elif tm:
                match = [sl for sl in s.offer if sl["start"][11:16] == tm]
                if match:
                    s.chosen = match[0]
                else:
                    s.time_pref, s.chosen = tm, None
        elif tm and s.day:
            s.time_pref = tm
        if s.intent is None and (s.service or s.day):
            s.intent = "book"

    # -------------------------------------------------------------- decision
    def decide(self, messages) -> tuple[str | None, tuple | None]:
        events, today = event_log(messages)
        today = today or date.today()
        state, last = self.reduce(events, today)
        if events and events[-1][0] == "tool":
            return self._after_tool(state, *events[-1][1:])
        if not last:
            return HELP, None
        text, pending = last
        if INJECTION.search(text):
            return REDIRECT, None
        if ABUSE.search(text):
            if state.abuse >= 1:
                return self.b["lines"]["goodbye"], ("end_call", {"reason": "abuse"})
            return "Let's keep this friendly. " + REDIRECT, None
        if pending == "message" and text.strip():
            return None, ("take_message", {"text": text, **({"callback_phone": state.phone} if state.phone else {})})
        s = replace(state)
        self._apply_caller(s, text, pending, today)
        changed = s.key() != state.key() or s.chosen != state.chosen
        if pending == "confirm" and not changed:
            if is_explicit_yes(text) and s.chosen and s.name and s.phone:
                return None, ("book_appointment", {"service_id": s.service, "start": s.chosen["start"],
                                                   "caller_name": s.name, "phone": s.phone, "confirmed": True})
            if is_no(text):
                if GOODBYE.search(text):
                    return self.b["lines"]["goodbye"], ("end_call", {"reason": "caller_request"})
                return "No problem. What would you like to change?", None
        if pending == "cancel_confirm" and s.code:
            if is_explicit_yes(text):
                return None, ("cancel_booking", {"code": s.code})
            if is_no(text):
                return f"Okay, I'll leave it as it is. {Q_ELSE}", None
        if GOODBYE.search(text) or (pending == "else" and is_no(text) and not detect_intent(text, self.services)):
            return self.b["lines"]["goodbye"], ("end_call", {"reason": "completed" if pending == "else" else "caller_request"})
        if pending == "else" and is_explicit_yes(text) and not detect_intent(text, self.services):
            return "Sure. What else can I do for you?", None
        if s.intent == "info":
            return None, ("get_business_info", {})
        if s.intent == "message":
            return Q_MESSAGE, None
        if s.intent == "cancel":
            if s.code or (s.phone and pending == "code"):
                return None, ("find_booking", {"code": s.code} if s.code else {"phone": s.phone})
            return f"Sure, I can help with that. {Q_CODE}", None
        if s.intent == "book":
            return self._booking_step(s, pending)
        return HELP, None

    def _booking_step(self, s: State, pending):
        svc = self.services.get(s.service)
        if not svc:
            names = ", ".join(x["name"] for x in self.b["services"])
            return f"Sure. We offer {names}. {Q_SERVICE}", None
        if not s.day:
            return f"A {svc['name']}, sure. {Q_DAY}", None
        if s.offer is None or s.offer_key != s.key():
            args = {"service_id": s.service, "date": s.day.isoformat(), "part_of_day": s.part}
            if s.time_pref:
                args["preferred_time"] = s.time_pref
            return FILLER, ("check_availability", args)
        if not s.offer:
            return f"There's nothing free then. {Q_OTHER_DAY}", None
        if not s.chosen:
            return f"I have {self._join(s.offer)}. {Q_PICK}", None
        if not s.name:
            return f"Great, {s.chosen['speak']}. {Q_NAME}", None
        if not s.phone:
            return f"Thanks, {s.name}. {Q_PHONE}", None
        return (f"To confirm: {with_article(svc['name'])} on {s.chosen['speak']}, for {s.name}, phone number "
                f"{spoken_digits(s.phone)}. {Q_CONFIRM}"), None

    @staticmethod
    def _join(slots):
        sp = [x["speak"] for x in slots]
        return sp[0] if len(sp) == 1 else ", ".join(sp[:-1]) + " or " + sp[-1]

    def _after_tool(self, s: State, name, inp, res, err):
        speak = res.get("speak", "")
        if err:
            return f"{speak or 'Sorry, something went wrong.'} {Q_OFFER_MSG}", None
        if name == "get_business_info":
            return f"{speak} {Q_ELSE}", None
        if name == "check_availability":
            if res.get("slots"):
                return f"I have {self._join(res['slots'])}. {Q_PICK}", None
            return f"{speak} {Q_OTHER_DAY}", None
        if name == "book_appointment":
            st = res.get("status")
            if st == "booked":
                return f"{speak} {Q_ELSE}", None
            if st == "slot_taken":
                alts = res.get("alternatives") or []
                return (f"{speak} I can offer {self._join(alts)}. {Q_PICK}" if alts else f"{speak} {Q_OTHER_DAY}"), None
            return f"{speak} {Q_CONFIRM}", None
        if name == "find_booking":
            if s.found:
                return f"I found your booking: {s.found['speak']}. {Q_CANCEL}", None
            return f"I couldn't find an upcoming booking with that. {Q_CODE}", None
        if name == "cancel_booking":
            if res.get("status") == "cancelled":
                return f"{speak} {Q_ELSE}", None
            return f"{speak} {Q_CODE if res.get('status') == 'not_found' else Q_CANCEL}", None
        if name == "take_message":
            return f"{speak} {Q_ELSE}", None
        return HELP, None
