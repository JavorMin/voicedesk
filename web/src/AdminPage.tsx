import { useEffect, useState } from 'react'
import { getJSON } from './api'
import { Icon } from './icons'

type Call = {
  id: string; started_at: string; channel: string; outcome: string | null; duration_s: number | null; turns: number
  llm_first_token_p50_ms: number | null; first_audio_p50_ms: number | null; llm_mode: string; calendar_mode: string; model: string
}
type Turn = { idx: number; role: string; text: string; interrupted: number; stt_confidence: number | null
  t_eot_ms: number | null; t_llm_first_token_ms: number | null; t_tts_first_audio_ms: number | null }
type ToolCall = { id: number; turn_idx: number; name: string; args: object; result: object; ms: number; error: string | null }
type Detail = { call: Call & { prompt_version: string }; turns: Turn[]; tool_calls: ToolCall[] }
type Booking = { code: string; service_name: string; start_local: string; caller_name: string; phone: string; status: string; call_id: string }
type Message = { id: number; text: string; callback_phone: string | null; created_at: string; call_id: string }
type Stage = { n: number; p50: number | null; p95: number | null }
type Stats = { calls: number; outcomes: Record<string, number>; latency_ms: Record<string, Stage>; tool_ms: Record<string, Stage> }

const ms = (v: number | null | undefined) => (v == null ? '-' : `${Math.round(v)} ms`)
const when = (iso: string) => new Date(iso).toLocaleString()

export default function AdminPage() {
  const [calls, setCalls] = useState<Call[]>([])
  const [bookings, setBookings] = useState<Booking[]>([])
  const [messages, setMessages] = useState<Message[]>([])
  const [stats, setStats] = useState<Stats | null>(null)
  const [detail, setDetail] = useState<Detail | null>(null)
  const [err, setErr] = useState('')

  const load = () =>
    Promise.all([
      getJSON<{ calls: Call[] }>('/api/calls').then((r) => setCalls(r.calls)),
      getJSON<{ bookings: Booking[] }>('/api/bookings').then((r) => setBookings(r.bookings)),
      getJSON<{ messages: Message[] }>('/api/messages').then((r) => setMessages(r.messages)),
      getJSON<Stats>('/api/stats').then(setStats),
    ]).catch((e) => setErr(String(e)))
  useEffect(() => {
    load()
  }, [])
  const open = (id: string) => getJSON<Detail>(`/api/calls/${id}`).then(setDetail).catch((e) => setErr(String(e)))

  return (
    <div className="space-y-6">
      {err && <p className="text-red-700">{err}</p>}
      <button onClick={load} className="inline-flex items-center gap-1.5 rounded border px-3 py-1 text-sm"><Icon name="retry" />Refresh</button>

      <section>
        <h2 className="mb-2 flex items-center gap-2 font-semibold"><Icon name="gauge" className="size-5" />Latency summary</h2>
        {stats && (
          <div className="grid gap-3 sm:grid-cols-3">
            {Object.entries(stats.latency_ms).map(([k, v]) => (
              <div key={k} className="rounded border bg-white p-3 text-sm">
                <div className="text-slate-500">{k.replaceAll('_', ' ')}</div>
                <div>p50 {ms(v.p50)} / p95 {ms(v.p95)} <span className="text-slate-400">(n={v.n})</span></div>
              </div>
            ))}
          </div>
        )}
        {stats && (
          <p className="mt-2 text-sm text-slate-600">
            {stats.calls} calls. Outcomes: {Object.entries(stats.outcomes).map(([k, v]) => `${k} ${v}`).join(', ') || 'none'}.
            Tool time p50: {Object.entries(stats.tool_ms).map(([k, v]) => `${k} ${ms(v.p50)}`).join(', ') || '-'}.
          </p>
        )}
      </section>

      <section>
        <h2 className="mb-2 flex items-center gap-2 font-semibold"><Icon name="phone" className="size-5" />Calls</h2>
        <table className="w-full border bg-white text-sm" data-testid="calls-table">
          <thead className="bg-slate-100 text-left">
            <tr><th className="p-2">Started</th><th>Outcome</th><th>Duration</th><th>Turns</th><th>LLM first token p50</th><th>First audio p50</th><th>Mode</th></tr>
          </thead>
          <tbody>
            {calls.map((c) => (
              <tr key={c.id} onClick={() => open(c.id)} className={`cursor-pointer border-t hover:bg-brand-50 ${detail?.call.id === c.id ? 'bg-brand-50' : ''}`}>
                <td className="p-2">{when(c.started_at)}</td><td>{c.outcome ?? 'in progress'}</td>
                <td>{c.duration_s == null ? '-' : `${c.duration_s} s`}</td><td>{c.turns}</td>
                <td>{ms(c.llm_first_token_p50_ms)}</td><td>{ms(c.first_audio_p50_ms)}</td>
                <td>{c.llm_mode} / {c.calendar_mode}</td>
              </tr>
            ))}
            {calls.length === 0 && <tr><td colSpan={7} className="p-2 text-slate-500">No calls yet.</td></tr>}
          </tbody>
        </table>
      </section>

      {detail && (
        <section className="rounded border bg-white p-4">
          <h2 className="flex items-center gap-2 font-semibold"><Icon name="log" className="size-5" />Call {detail.call.id}</h2>
          <p className="text-xs text-slate-500">
            {detail.call.channel}, model {detail.call.model}, prompt {detail.call.prompt_version}, outcome {detail.call.outcome}
          </p>
          <ol className="mt-3 space-y-2 text-sm">
            {detail.turns.map((t) => (
              <li key={t.idx}>
                <div className={t.role === 'caller' ? 'text-brand-800' : ''}>
                  <strong>{t.role}</strong>: {t.text}
                  {t.interrupted ? <em className="ml-2 text-amber-700">(interrupted; text = what the caller heard)</em> : null}
                </div>
                <div className="text-xs text-slate-500">
                  {t.role === 'caller'
                    ? `confidence ${t.stt_confidence ?? '-'}, end of turn ${ms(t.t_eot_ms)}`
                    : `LLM first token ${ms(t.t_llm_first_token_ms)}, caller stop -> first audio ${ms(t.t_tts_first_audio_ms)}`}
                </div>
                {detail.tool_calls.filter((c) => c.turn_idx === t.idx).map((c) => (
                  <pre key={c.id} className={`mt-1 overflow-x-auto rounded p-2 text-xs ${c.error ? 'bg-red-50' : 'bg-slate-50'}`}>
                    {c.name}({JSON.stringify(c.args)}) {Math.round(c.ms)} ms{'\n'}-&gt; {JSON.stringify(c.result)}
                  </pre>
                ))}
              </li>
            ))}
          </ol>
        </section>
      )}

      <section>
        <h2 className="mb-2 flex items-center gap-2 font-semibold"><Icon name="calcheck" className="size-5" />Upcoming bookings</h2>
        <ul className="space-y-1 text-sm" data-testid="bookings">
          {bookings.map((b) => (
            <li key={b.code} className="rounded border bg-white px-3 py-2">
              <strong>{b.code}</strong> {b.service_name}, {b.start_local.replace('T', ' ').slice(0, 16)}, {b.caller_name} ({b.phone})
            </li>
          ))}
          {bookings.length === 0 && <li className="text-slate-500">None.</li>}
        </ul>
      </section>

      <section>
        <h2 className="mb-2 flex items-center gap-2 font-semibold"><Icon name="message" className="size-5" />Messages for a human</h2>
        <ul className="space-y-1 text-sm">
          {messages.map((m) => (
            <li key={m.id} className="rounded border bg-white px-3 py-2">
              {when(m.created_at)}: {m.text} {m.callback_phone && <span className="text-slate-500">(call back {m.callback_phone})</span>}
            </li>
          ))}
          {messages.length === 0 && <li className="text-slate-500">None.</li>}
        </ul>
      </section>
    </div>
  )
}
