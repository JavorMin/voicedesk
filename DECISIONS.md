# Decisions

Built without any API keys or accounts. "The plan" in this file is the build specification that was written before the code.
Each open decision used the default from the plan. Anything that needs a key to measure is marked **not measured**.

## Open decisions (plan section 19)

| # | Decision | Taken | Note |
|---|---|---|---|
| D1 | Framework | **LiveKit Agents 1.9.2** (default) | Installs and imports on Windows / Python 3.12. Pipecat not evaluated (both quickstarts need keys). |
| D2 | Language | **English** | Deepgram `nova-3` `en-US`, ElevenLabs `eleven_flash_v2_5`, browser `en-US`. |
| D3 | Channel | **Browser only** | No phone number (Twilio skipped). |
| D4 | Persona | **Acme Supplies Ltd front desk** (the shared fictional company) | 4 services of different lengths: returns 15, consultation 30, product demo 45, fitting 60 min. All placeholder content in `business.yaml`. |
| D5 | Model | **`claude-opus-5-5`, effort `low`** | One config value (`VOICEDESK_MODEL`). Haiku comparison **not measured** (no key). |
| D6 | Timezone / hours | **Europe/Sofia, Mon-Fri 09:00-18:00, Sat 10:00-14:00** | |
| D7 | Public demo | **No** | Run-it-yourself instructions; no video in this build. |

## Pipeline and providers

* **Cascaded** STT -> LLM -> TTS, as planned. STT Deepgram `nova-3` (plugin default), TTS ElevenLabs
  `eleven_flash_v2_5` (flash class, in the plugin's model list). Latency **not measured**.
* **The LLM stage is the voicedesk core, plugged in through `Agent.llm_node`**, not the LiveKit
  Anthropic plugin. Tools, the confirmation guard, interruption bookkeeping and logging then live in
  one framework-free place (`brain/`), exercised by the text tests. AgentSession skips replies when it
  has no LLM object (checked in `livekit/agents/voice/agent_activity.py`), so a placeholder LLM is passed.
* **End of turn**: LiveKit `inference.TurnDetector` (semantic) + endpointing `min_delay 0.6 s`,
  `max_delay 3.0 s` (long, so dictated phone numbers are not cut). Interruption needs `min_duration
  0.5 s` and `min_words 2`. Not tuned by ear (no keys).
* **Browser demo transport added** (not in the plan): with no keys, the Call page uses the Web Speech
  API in the browser and a WebSocket (`/ws/call`) to the same core. The server decides barge-in: the
  page reports interim speech and how much of the reply was heard, and stops audio only on `stop_audio`.
* **STT/TTS outage**: no second provider configured. An unrecoverable STT error speaks a plain
  apology and ends the call; a TTS error ends it silently. (`FallbackAdapter` is the upgrade path.)

## Claude API usage (from the claude-api skill; signatures checked in the installed SDK 2.20.0)

* `client.beta.messages.stream` with `output_config={"effort": "low"}`, no `thinking` parameter
  (always on for Opus 5.5), no temperature/top_p, no prefill, `tool_choice` left at auto (forced
  choice returns 400) with `strict: true` tools.
* Server-side refusal fallback enabled: beta `server-side-fallback-2026-07-01` + `fallbacks: "default"`.
  A `refusal` stop discards the partial reply and speaks a fixed fallback line.
* Prompt caching: `cache_control` on the stable system prompt; the per-call date/time goes in a
  mid-conversation system message after the cached prefix.
* **History is append-only** (preserved thinking binds thinking blocks to the exact prefix). So an
  interrupted reply is not edited in place: what the caller actually heard is added as a system note
  (`They heard only: "..."`), and the `turns` table stores the heard text. A reply cancelled while
  still streaming is recorded as the text generated so far.
* `eager_input_streaming` left off: tool inputs are a few fields, and strict server-side validation
  is preferred.

## Booking safety

* **Confirmation enforced in code**: `book_appointment` refuses unless `confirmed` is true AND the
  previous caller turn contains an explicit yes (and no hedge such as "wait" or "actually").
  `cancel_booking` has the same guard (extension of the plan).
* **Double booking**: free/busy is re-queried under a lock right before inserting.
  ponytail: the lock is one process-wide `threading.Lock`, not per slot: per-slot locks do not protect
  overlapping appointments that start at different times. Ceiling: one server process; several
  workers would need the guard in the database or calendar.
* **Alternatives are the free slots nearest to the lost one** (changed 2026-12-13). Before, the caller got the
  first slots of the day, so a caller who asked for the afternoon was offered 9 AM.
* **Unique index** `(calendar_id, start) WHERE status='active'` instead of the plan's
  `UNIQUE(start, service_id)`: the plan says "(start, calendar)" in section 7 and "(start, service_id)"
  in section 10; per-service uniqueness would allow two services at the same start, and a partial
  index lets a cancelled booking free its slot.
* **Idempotency**: the calendar event id is derived from the booking code (`vdbk` + code). Codes use
  only letters a-v and digits 2-9, so the id is valid Google base32hex; a retried insert returns 409,
  treated as success. Codes always mix letters and digits so they cannot be mistaken for words.
* Caller name and phone go in the event description (service accounts cannot invite attendees
  without domain-wide delegation).

## Conversation behaviour

* Greeting, reprompts, silence prompts, filler, time-limit and fallback lines are **fixed lines in
  `business.yaml`**, not generated: no LLM call or latency for them, and the AI disclosure in the
  greeting cannot be skipped.
* `check_availability` gained an optional `preferred_time` (so "3:30" can be honoured) and offers
  slots at least 60 minutes apart (`offer_spacing_minutes`); three adjacent 15-minute slots sounded
  robotic.
* Filler line if a tool takes over 0.7 s and nothing has been said yet in that turn.
* LLM error or refusal: spoken fallback, the next caller utterance is saved as a message, the call ends.
* Back-channels ("mm-hm", "okay", anything under 2 words) do not interrupt.
* The plan's `agent/logging.py` is merged into the core (`brain/db.py`, `brain/conversation.py`), so
  every front end logs identically.
* Limits: 240 s per call, 2 concurrent calls, 200 calls per day. The daily cap is in calls, not
  money, because cost per call is not yet measured.
* Reschedule (SHOULD) skipped: cancel + book covers it.

## Offline stand-ins (selected automatically when keys are missing)

| Real | Stand-in | Selection |
|---|---|---|
| `ClaudeLLM` | `OfflinePolicy`: deterministic slot-filling policy emitting the same tool calls | `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` set, or `VOICEDESK_LLM=claude` |
| `GoogleCalendar` | `LocalCalendar` (SQLite) | key file exists and `GCAL_CALENDAR_ID` set, or `VOICEDESK_CALENDAR` |
| LiveKit worker | browser Web Speech API / typed text | all five LiveKit/Deepgram/ElevenLabs variables set |

Every API response carries the modes; the UI shows an OFFLINE MODE banner and badges.

## Verify-before-coding results (plan section 20)

| Item | Result |
|---|---|
| LiveKit Agents API | Checked in the installed 1.9.2 source: `AgentSession(turn_handling=...)`, `Agent.llm_node`, `AgentServer` + `rtc_session`, events `conversation_item_added` (interrupted items carry only the played text), `user_state_changed`, `error`. The `turn_detector` plugin is deprecated in favour of `inference.TurnDetector`. |
| Pipecat on Windows | Not evaluated (D1 default taken). |
| STT/TTS models | Model names from the installed plugins. Pricing and free credits **not checked** (no accounts). |
| Google Calendar | Event id rules (base32hex, 5-1024 chars, 409 on duplicate) and free/busy shapes checked on the web; request shapes unit-tested against the real client with a stubbed HTTP layer. Quota not checked. |
| Telephony | Skipped (D3). |
| Tier/effort vs latency budget | **Not measured** (no key). |

## Toolchain

Python 3.12 (uv), FastAPI 0.167, anthropic 2.20, livekit-agents 1.9.2, google-api-python-client 2.204;
React 19.3, Vite 8.4, TypeScript 7.0, Tailwind 4.3. `livekit-client` is loaded only when the LiveKit
path is used (keeps the main bundle at ~240 kB).

## What broke in testing (and the fix)

* YAML 1.1 read a bare `yes` as `True` (scenario steps, back-channel list): quoted.
* Offered slots were adjacent (12:00, 12:15, 12:30): added spacing.
* Several concurrent WebSocket sends could reorder events: single writer per call.
* After an LLM failure, an empty caller turn produced "message saved" with nothing saved: now a goodbye.
* Opening hours were read day by day: consecutive days with equal hours are grouped.
* Percentile helper was one rank off: nearest-rank `ceil(p*n)`.
* A booking code without digits could not be read back, and a code spelled out with commas was not
  recognised: codes always mix letters and digits; the parser strips separators.
* The barge-in test harness measured from the wrong turn, so "mid-reply" landed after the tool phase:
  fixed, plus a dedicated test that cancels during streaming.
* Two cancel scenarios never asserted "no new booking": every scenario now states its booking count.
* `AgentSession.shutdown()` is synchronous; it had been wrapped as a coroutine.
