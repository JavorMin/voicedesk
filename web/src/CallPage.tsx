import { useEffect, useRef, useState, type FormEvent } from 'react'
import type { Room } from 'livekit-client'
import { getJSON, localTime, type Config, type Modes } from './api'
import { isEcho, Player, Recognizer, speechSupported } from './speech'
import { Icon } from './icons'

type Line = { key: string; turn: number; role: 'assistant' | 'caller' | 'tool'; text: string; interrupted?: boolean; error?: boolean }
type Indicator = 'idle' | 'connecting' | 'listening' | 'thinking' | 'speaking' | 'ended'
type CalDay = {
  mode: Modes
  day: string
  hours: [string, string] | null
  error?: string
  events: { start_local: string; end_local: string; label: string; booked_by_receptionist: boolean }[]
}
// Server -> browser messages of /ws/call (see api/main.py and brain/conversation.py)
type ServerEvent =
  | { type: 'call'; call_id: string }
  | { type: 'state'; turn: number }
  | { type: 'assistant'; turn: number; text: string }
  | { type: 'transcript'; turn: number; role: string; text: string }
  | { type: 'tool'; turn: number; name: string; args: Record<string, string>; result: Record<string, unknown>; is_error: boolean; ms: number }
  | { type: 'turn_end'; turn: number; interrupted: boolean }
  | { type: 'stop_audio' }
  | { type: 'end'; outcome: string; reason: string }
  | { type: 'error'; message: string }

const INDICATOR_STYLE: Record<Indicator, string> = {
  idle: 'bg-slate-200 text-slate-700',
  connecting: 'bg-slate-200 text-slate-700',
  listening: 'bg-emerald-100 text-emerald-800',
  thinking: 'bg-amber-100 text-amber-900',
  speaking: 'bg-brand-100 text-brand-800',
  ended: 'bg-slate-300 text-slate-800',
}

function addAssistant(lines: Line[], turn: number, text: string): Line[] {
  const last = lines[lines.length - 1]
  if (last?.role === 'assistant' && last.turn === turn)
    return [...lines.slice(0, -1), { ...last, text: `${last.text} ${text.trim()}` }]
  return [...lines, { key: `a${turn}-${lines.length}`, turn, role: 'assistant', text: text.trim() }]
}

function toolSummary(result: Record<string, unknown>): string {
  if (typeof result.speak === 'string') return `${result.status ?? 'ok'}: ${result.speak}`
  return JSON.stringify(result).slice(0, 160)
}

export default function CallPage({ cfg }: { cfg: Config }) {
  const [input, setInput] = useState<'voice' | 'typed'>(speechSupported ? 'voice' : 'typed')
  const [speakTyped, setSpeakTyped] = useState(false)
  const [lines, setLines] = useState<Line[]>([])
  const [indicator, setIndicator] = useState<Indicator>('idle')
  const [interim, setInterim] = useState('')
  const [draft, setDraft] = useState('')
  const [notice, setNotice] = useState('')
  const [outcome, setOutcome] = useState('')
  const [mic, setMic] = useState('unknown')
  const [day, setDay] = useState(cfg.today)
  const [cal, setCal] = useState<CalDay | null>(null)
  const [calTick, setCalTick] = useState(0)

  const ws = useRef<WebSocket | null>(null)
  const player = useRef(new Player())
  const rec = useRef<Recognizer | null>(null)
  const room = useRef<Room | null>(null)
  const voice = useRef(false)
  const speak = useRef(false)
  const busy = useRef(false)
  const ended = useRef(true)
  const lastFinalAt = useRef(0)
  const lastPartial = useRef('')
  const silenceTimer = useRef<number | undefined>(undefined)
  const transcriptEnd = useRef<HTMLDivElement>(null)

  useEffect(() => {
    getJSON<CalDay>(`/api/calendar?day=${day}`).then(setCal).catch(() => setCal(null))
  }, [day, calTick])

  useEffect(() => {
    navigator.permissions?.query({ name: 'microphone' as PermissionName }).then((p) => {
      setMic(p.state)
      p.onchange = () => setMic(p.state)
    }).catch(() => setMic('unknown'))
    const p = player.current
    return () => {
      ws.current?.close()
      p.stop()
      rec.current?.stop()
      room.current?.disconnect()
    }
  }, [])

  // Braces matter: scrollIntoView returns a Promise in current Chrome, and React would call a returned value as cleanup.
  useEffect(() => {
    transcriptEnd.current?.scrollIntoView({ block: 'nearest' })
  }, [lines, interim])

  const send = (msg: object) => {
    if (ws.current?.readyState === WebSocket.OPEN) ws.current.send(JSON.stringify(msg))
  }
  const refresh = () =>
    setIndicator(ended.current ? 'ended' : player.current.playing ? 'speaking' : busy.current ? 'thinking' : 'listening')
  const disarmSilence = () => {
    window.clearTimeout(silenceTimer.current)
    silenceTimer.current = undefined
  }
  const armSilence = () => {
    disarmSilence()
    if (!voice.current || ended.current || busy.current || player.current.playing) return
    silenceTimer.current = window.setTimeout(() => send({ type: 'silence' }), cfg.silence_seconds * 1000)
  }

  const sendCaller = (text: string, confidence: number | null = null, eotMs: number | null = null) => {
    const p = player.current
    const playing = p.playing
    send({ type: 'caller', text, confidence, playing, heard: playing ? p.heard() : undefined, t_eot_ms: eotMs })
    lastFinalAt.current = performance.now()
    lastPartial.current = ''
  }

  const onEvent = (ev: ServerEvent) => {
    switch (ev.type) {
      case 'state':
        busy.current = true
        disarmSilence()
        break
      case 'assistant':
        disarmSilence()
        setLines((ls) => addAssistant(ls, ev.turn, ev.text))
        if (speak.current) player.current.enqueue(ev.turn, ev.text)
        break
      case 'transcript':
        if (ev.role === 'caller') setLines((ls) => [...ls, { key: `c${ev.turn}`, turn: ev.turn, role: 'caller', text: ev.text }])
        setInterim('')
        break
      case 'tool':
        setLines((ls) => [...ls, {
          key: `t${ev.turn}-${ls.length}`, turn: ev.turn, role: 'tool', error: ev.is_error,
          text: `${ev.name}(${JSON.stringify(ev.args)}) -> ${toolSummary(ev.result)} [${ev.ms} ms]`,
        }])
        if (ev.name === 'check_availability' && ev.args.date) setDay(ev.args.date)
        if (ev.name === 'book_appointment' && ev.args.start) setDay(ev.args.start.slice(0, 10))
        if (ev.name === 'book_appointment' || ev.name === 'cancel_booking') setCalTick((t) => t + 1)
        break
      case 'turn_end':
        busy.current = false
        if (ev.interrupted)
          setLines((ls) => ls.map((l) => (l.role === 'assistant' && l.turn === ev.turn ? { ...l, interrupted: true } : l)))
        armSilence()
        break
      case 'stop_audio':
        player.current.stop()
        lastPartial.current = ''
        break
      case 'end':
        ended.current = true
        setOutcome(`${ev.outcome} (${ev.reason})`)
        rec.current?.stop()
        disarmSilence()
        setCalTick((t) => t + 1)
        break
      case 'error':
        setNotice(ev.message)
        break
    }
    refresh()
  }

  const onInterim = (text: string) => {
    disarmSilence()
    setInterim(text)
    const p = player.current
    if (p.playing && text !== lastPartial.current && !isEcho(text, p.echoText())) {
      lastPartial.current = text // the server decides: back-channel (ignored) or barge-in (stop_audio)
      send({ type: 'partial', text, heard: p.heard() })
    }
  }
  const onFinal = (text: string, confidence: number | null, eotMs: number | null) => {
    disarmSilence()
    setInterim('')
    if (isEcho(text, player.current.echoText())) return
    sendCaller(text, confidence, eotMs)
  }

  const startCall = () => {
    setLines([])
    setOutcome('')
    setNotice('')
    setInterim('')
    ended.current = false
    busy.current = false
    voice.current = input === 'voice'
    speak.current = input === 'voice' || speakTyped
    setIndicator('connecting')
    const p = player.current
    p.onChange = () => {
      refresh()
      if (!p.playing) armSilence()
    }
    p.onFirstAudio = (turn) => {
      // caller finished -> first assistant audio, measured where the caller hears it
      if (lastFinalAt.current) send({ type: 'playback', turn, first_audio_ms: Math.round(performance.now() - lastFinalAt.current) })
      lastFinalAt.current = 0
    }
    const sock = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/call`)
    ws.current = sock
    sock.onmessage = (m) => onEvent(JSON.parse(m.data) as ServerEvent)
    sock.onclose = () => {
      ended.current = true
      rec.current?.stop()
      disarmSilence()
      refresh()
    }
    if (voice.current) {
      const r = new Recognizer()
      r.onInterim = onInterim
      r.onFinal = onFinal
      r.onError = (e) => setNotice(`Speech recognition error: ${e}`)
      rec.current = r
      r.start()
    }
  }

  const hangUp = () => {
    send({ type: 'hangup' })
    player.current.stop()
    rec.current?.stop()
    room.current?.disconnect()
  }

  const startLiveKit = async () => {
    // Real cascaded pipeline (agent/worker.py). Written against livekit-client; NOT run live (no keys).
    setNotice('')
    const t = await (await fetch('/api/token', { method: 'POST' })).json()
    if (t.mode !== 'livekit') return setNotice(t.detail)
    const { Room, RoomEvent, Track } = await import('livekit-client') // loaded only for this path
    const r = new Room()
    r.on(RoomEvent.TrackSubscribed, (track) => {
      if (track.kind === Track.Kind.Audio) document.body.appendChild(track.attach())
    })
    r.on(RoomEvent.Disconnected, () => {
      room.current = null
      setIndicator('ended')
    })
    await r.connect(t.url, t.token)
    await r.localParticipant.setMicrophoneEnabled(true)
    room.current = r
    setIndicator('listening')
    setNotice('Connected to LiveKit. The transcript of this call appears on the Admin page.')
  }

  const submitTyped = (e: FormEvent) => {
    e.preventDefault()
    const text = draft.trim()
    if (!text) return
    sendCaller(text)
    setDraft('')
  }

  const inCall = !['idle', 'ended'].includes(indicator)
  return (
    <div className="grid gap-4 md:grid-cols-[1fr_340px]">
      <section className="rounded-lg border bg-white p-4">
        <div className="flex flex-wrap items-center gap-3">
          <fieldset disabled={inCall} className="flex gap-3 text-sm">
            <label className="flex items-center gap-1">
              <input type="radio" checked={input === 'voice'} disabled={!speechSupported} onChange={() => setInput('voice')} />
              Voice (browser speech)
            </label>
            <label className="flex items-center gap-1">
              <input type="radio" checked={input === 'typed'} onChange={() => setInput('typed')} />
              Typed text
            </label>
            {input === 'typed' && (
              <label className="flex items-center gap-1">
                <input type="checkbox" checked={speakTyped} onChange={(e) => setSpeakTyped(e.target.checked)} />
                Read replies aloud
              </label>
            )}
          </fieldset>
          <span className={`rounded-full px-3 py-1 text-sm font-medium ${INDICATOR_STYLE[indicator]}`} data-testid="indicator">
            {indicator}
          </span>
        </div>
        {!speechSupported && (
          <p className="mt-2 text-sm text-slate-600">This browser has no Web Speech API; use typed mode (or Chrome / Edge for voice).</p>
        )}
        <p className="mt-2 text-xs text-slate-500">
          Microphone permission: {mic}. Use headphones in voice mode so the assistant does not hear itself.
        </p>

        <div className="mt-4 flex gap-3">
          {!inCall ? (
            <button onClick={startCall} className="inline-flex items-center gap-2 rounded-lg bg-emerald-600 px-6 py-3 text-lg font-semibold text-white hover:bg-emerald-700">
              <Icon name="phone" className="size-5" />Call
            </button>
          ) : (
            <button onClick={hangUp} className="inline-flex items-center gap-2 rounded-lg bg-red-600 px-6 py-3 text-lg font-semibold text-white hover:bg-red-700">
              <Icon name="hangup" className="size-6" />Hang up
            </button>
          )}
          {cfg.mode.voice === 'livekit' && !inCall && (
            <button onClick={startLiveKit} className="inline-flex items-center gap-1.5 rounded-lg border px-4 py-3 text-sm"><Icon name="wave" />Call via LiveKit</button>
          )}
        </div>
        {notice && <p className="mt-3 rounded bg-red-50 p-2 text-sm text-red-800">{notice}</p>}
        {outcome && <p className="mt-3 text-sm">Call ended: <strong>{outcome}</strong></p>}

        <div className="mt-4 h-[26rem] space-y-2 overflow-y-auto rounded border bg-slate-50 p-3 text-sm" data-testid="transcript">
          {lines.length === 0 && <p className="text-slate-500">Press Call. The receptionist greets you; ask for an appointment.</p>}
          {lines.map((l) =>
            l.role === 'tool' ? (
              <p key={l.key} className={`font-mono text-xs ${l.error ? 'text-red-700' : 'text-slate-500'}`}><Icon name="shield" className="mr-1 size-3.5 align-text-bottom" />tool: {l.text}</p>
            ) : (
              <p key={l.key} className={l.role === 'caller' ? 'text-right' : ''}>
                <span className={`inline-block max-w-[85%] rounded-lg px-3 py-2 ${l.role === 'caller' ? 'bg-brand-600 text-white' : 'bg-white shadow-sm'}`}>
                  {l.text}
                  {l.interrupted && <em className="ml-2 text-xs text-amber-700">(interrupted)</em>}
                </span>
              </p>
            ),
          )}
          {interim && <p className="text-right italic text-slate-500">{interim}...</p>}
          <div ref={transcriptEnd} />
        </div>

        {input === 'typed' && inCall && indicator !== 'connecting' && (
          <form onSubmit={submitTyped} className="mt-3 flex gap-2">
            <input
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              placeholder="Say something as the caller (you can send while it is replying to interrupt)"
              className="flex-1 rounded border px-3 py-2"
              autoFocus
            />
            <button className="inline-flex items-center gap-1.5 rounded bg-brand-600 px-4 py-2 text-white"><Icon name="send" />Send</button>
            <button type="button" onClick={() => send({ type: 'silence' })} className="inline-flex items-center gap-1.5 rounded border px-3 py-2 text-sm">
              <Icon name="micoff" />Stay silent
            </button>
          </form>
        )}
      </section>

      <aside className="rounded-lg border bg-white p-4">
        <h2 className="flex items-center gap-2 font-semibold"><Icon name="calcheck" className="size-5" />Calendar</h2>
        <p className="text-xs text-slate-500">
          {cal?.mode.calendar === 'google' ? 'Google Calendar' : 'Local demo calendar (SQLite)'}, {cfg.timezone}. Bookings appear here as they land.
        </p>
        <input type="date" value={day} onChange={(e) => setDay(e.target.value)} className="mt-2 rounded border px-2 py-1" />
        <p className="mt-2 text-sm">{cal?.hours ? `Open ${cal.hours[0]} - ${cal.hours[1]}` : 'Closed'}</p>
        {cal?.error && <p className="text-sm text-red-700">{cal.error}</p>}
        <ul className="mt-2 space-y-1 text-sm" data-testid="calendar-events">
          {cal?.events.length === 0 && <li className="text-slate-500">No events.</li>}
          {cal?.events.map((e) => (
            <li key={e.start_local + e.label} className={`rounded px-2 py-1 ${e.booked_by_receptionist ? 'bg-emerald-50 text-emerald-900' : 'bg-slate-100'}`}>
              {localTime(e.start_local)}-{localTime(e.end_local)} {e.label}
            </li>
          ))}
        </ul>
      </aside>
    </div>
  )
}
