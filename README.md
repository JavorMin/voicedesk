<div align="center">

<picture><img src="docs/banner.svg" width="100%" alt="voicedesk. It answers the call, finds a free time and makes the appointment."></picture>

**A voice receptionist that answers a call, finds a free time and makes the appointment.**

[![ci](https://img.shields.io/github/actions/workflow/status/JavorMin/voicedesk/ci.yml?branch=main&label=ci&style=flat-square&labelColor=1D356D)](https://github.com/JavorMin/voicedesk/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-C23E73?style=flat-square&labelColor=1D356D)
![React 19](https://img.shields.io/badge/React-19-C23E73?style=flat-square&labelColor=1D356D)
![License MIT](https://img.shields.io/badge/license-MIT-C23E73?style=flat-square&labelColor=1D356D)

![The voicedesk call page: a conversation, the tool call that makes the appointment, and the appointment in the calendar](docs/screenshot.jpg)

</div>

> [!IMPORTANT]
> **This build operates in offline mode.** A local program replaces Claude, and a SQLite table replaces Google Calendar.
> The conversation control, the tools and the appointment checks are real.
> The adapters for Claude, Google Calendar and LiveKit are complete, but their tests use simulated services. They did not call the live services.

## Contents

<table>
<tr>
<td align="center" width="20%"><a href="#1-purpose"><img src="docs/icons/bell.svg" width="44" alt=""><br>Purpose</a></td>
<td align="center" width="20%"><a href="#2-how-the-pipeline-operates"><img src="docs/icons/wave.svg" width="44" alt=""><br>How the pipeline operates</a></td>
<td align="center" width="20%"><a href="#3-test-results"><img src="docs/icons/calcheck.svg" width="44" alt=""><br>Test results</a></td>
<td align="center" width="20%"><a href="#4-start-the-system"><img src="docs/icons/terminal.svg" width="44" alt=""><br>Start the system</a></td>
<td align="center" width="20%"><a href="#5-use-the-system"><img src="docs/icons/phone.svg" width="44" alt=""><br>Use the system</a></td>
</tr>
<tr>
<td align="center" width="20%"><a href="#6-connect-the-live-services"><img src="docs/icons/plug.svg" width="44" alt=""><br>Connect the live services</a></td>
<td align="center" width="20%"><a href="#7-do-the-tests"><img src="docs/icons/flask.svg" width="44" alt=""><br>Do the tests</a></td>
<td align="center" width="20%"><a href="#8-failure-control"><img src="docs/icons/lifebuoy.svg" width="44" alt=""><br>Failure control</a></td>
<td align="center" width="20%"><a href="#9-limits"><img src="docs/icons/micoff.svg" width="44" alt=""><br>Limits</a></td>
<td align="center" width="20%"><a href="#10-files-and-documents"><img src="docs/icons/folder.svg" width="44" alt=""><br>Files and documents</a></td>
</tr>
</table>

<picture><img src="docs/divider.svg" width="100%" alt=""></picture>

## <picture><img src="docs/icons/bell.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;1. Purpose

A telephone call is difficult for software. Callers interrupt, change their decisions and speak unclear words. Two callers can ask for the same time.

voicedesk keeps the model away from the important decisions:

- The model selects the words and the tool.
- Code examines each appointment before it goes into the calendar.
- The caller must say "yes" immediately before the system makes an appointment. Code does this check.

The demo company is fictional. All names and numbers are synthetic.

## <picture><img src="docs/icons/wave.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;2. How the pipeline operates

![Pipeline diagram: speech goes to the call session. The AI step selects words and tools. A tool guard examines each appointment before it reaches the calendar.](docs/architecture.svg)

| Step | File | Function |
|---|---|---|
| 1. Speech to text | `web/src/speech.ts` or `agent/worker.py` | Uses the browser, or LiveKit with Deepgram. You can also type. |
| 2. Call session | `brain/conversation.py` | Controls the turns, the interruptions, the silence and the time limit. |
| 3. Receptionist | `brain/llm.py` or `brain/offline.py` | Selects the next words and the next tool. |
| 4. Tool guard | `brain/tools.py` | Examines all inputs. Makes sure that the caller said "yes" and that the time is free. |
| 5. Calendar | `brain/calendar.py` | Reads the free times. Adds or removes the event. |
| 6. Text to speech | `web/src/speech.ts` or `agent/worker.py` | Speaks each sentence when it is ready. |
| 7. Call log | `brain/db.py` | Records each turn, tool call, time and result. |

All three inputs (typed text, browser speech and LiveKit) use the same call session. Thus one set of tests is applicable to all of them.

### Interruptions

1. The caller speaks during a reply.
2. The session examines the words. It ignores short signals such as "okay".
3. The session stops the reply and the audio.
4. The session records the words that the caller heard. The model gets this information in the next turn.

If a tool is in operation, the tool completes first. Thus an appointment is never half complete.

### Appointments

- One lock controls all appointments. Two callers cannot get the same time.
- The system reads the calendar again immediately before it adds the event.
- If the time is not free, the system offers the nearest free times.
- The event number comes from the confirmation code. Thus a second attempt cannot make a second event.

## <picture><img src="docs/icons/calcheck.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;3. Test results

Date of the test: 2026-12-13. The test used a clean copy of this repository and the offline mode.

| Check | Result |
|---|---|
| Automatic tests | 111 of 111 pass |
| Scripted calls | 26 of 26 correct |
| Incorrect appointments | 0 |
| Caller turns for each appointment | 5.9 (mean) |
| Two callers, same time, real server | The first caller gets the time. The second caller gets other times. |
| Interruption during a reply | The audio stops and the log shows the interruption |
| Browser check with typed text | The appointment shows in the calendar panel |
| Microphone, LiveKit, Deepgram, ElevenLabs | **No test** |
| Time from the end of speech to the first audio | **Not measured** (keys are necessary) |
| Cost for each call | **Not measured** (a key is necessary) |

<picture><img src="docs/divider.svg" width="100%" alt=""></picture>

## <picture><img src="docs/icons/terminal.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;4. Start the system

You must have [uv](https://docs.astral.sh/uv/) and Node 20.19 or a later version. Keys are not necessary.

1. Copy the repository.

   ```bash
   git clone https://github.com/JavorMin/voicedesk.git
   cd voicedesk
   ```

2. Install the Python packages.

   ```bash
   uv sync
   ```

3. Build the user interface.

   ```bash
   npm --prefix web ci
   npm --prefix web run build
   ```

4. Start the server.

   ```bash
   uv run uvicorn api.main:app --port 8102
   ```

5. Open <http://127.0.0.1:8102> in a browser.

## <picture><img src="docs/icons/phone.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;5. Use the system

1. Select **Typed text**.
2. Click **Call**.
3. Type `Book a product demo on Thursday afternoon`.
4. Type `the first one`.
5. Type a name and a telephone number.
6. Type `yes`. The appointment shows in the calendar panel.
7. Click **Admin** to see the call log.

> [!NOTE]
> For voice mode, use Chrome or Edge and wear headphones. Without headphones, the system can hear its own voice.

To make a call from the terminal, use `uv run python -m brain.textloop`.

To change the company, the services or the opening hours, edit `business.yaml`. It is not necessary to change the code.

## <picture><img src="docs/icons/plug.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;6. Connect the live services

Copy `.env.example` to `.env`. You can connect each service independently. Start the server again after each change.

### Claude

Write your key in `ANTHROPIC_API_KEY`.

### Google Calendar

1. Make a Google Cloud project and enable the Calendar API.
2. Make a service account and download its key file.
3. Make a demo calendar.
4. Share the calendar with the email address of the service account. Give the permission "Make changes to events".
5. Write the file path in `GOOGLE_APPLICATION_CREDENTIALS`.
6. Write the calendar number in `GCAL_CALENDAR_ID`.

### LiveKit voice

1. Write the values for `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `DEEPGRAM_API_KEY` and `ELEVEN_API_KEY`.
2. Download the voice models.

   ```bash
   uv run python -m agent.worker download-files
   ```

3. Start the voice worker in a second terminal.

   ```bash
   uv run python -m agent.worker dev
   ```

The call page then shows the button **Call via LiveKit**.

## <picture><img src="docs/icons/flask.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;7. Do the tests

| Task | Command |
|---|---|
| Do all automatic tests | `uv run pytest` |
| Measure the 26 scripted calls | `uv run python scripts/eval.py` |
| Make two real calls to a server in operation | `uv run python scripts/smoke_call.py` |

## <picture><img src="docs/icons/lifebuoy.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;8. Failure control

| Failure | Reaction of the system |
|---|---|
| The model is not available | Apologizes, records a message and ends the call |
| The calendar is not available | Tells the caller. It does not make an appointment. |
| The words are not clear, three times | Offers to record a message |
| The caller is silent, two times | Says goodbye and ends the call |
| The call is too long (240 seconds) | Ends the call |
| The caller gives instructions to the model | The tool guard continues to do all checks |
| A tool has an error | The model gets an error result. The call continues. |

## <picture><img src="docs/icons/micoff.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;9. Limits

- **The live services have no real test.** No real speech, calendar event or model call went through this system.
- The offline program knows only a small number of sentences. Its function is to operate the session, not to talk freely.
- In voice mode, Chrome sends the audio to Google to get the text.
- The appointment lock operates in one server process only.
- There is no telephone number and no hosted demo.

## <picture><img src="docs/icons/folder.svg" width="36" align="absmiddle" alt=""></picture>&nbsp;10. Files and documents

```text
brain/          call session, tools, calendar, prompts, offline program
agent/          LiveKit voice worker
api/            server and WebSocket
web/            React user interface
tests/          automatic tests and 26 scripted calls
scripts/        evaluation and real-server test
business.yaml   company data
docs/           banner, icons, diagram, screenshot, presentation
```

- [Presentation (PDF)](docs/presentation.pdf): a short description of the project with pictures.
- [DECISIONS.md](DECISIONS.md): each technical decision, the options and the data.

<picture><img src="docs/divider.svg" width="100%" alt=""></picture>

**Language:** This file follows the writing rules of ASD-STE100 Simplified Technical English. It has no formal STE certification.

**License:** [MIT](LICENSE).
