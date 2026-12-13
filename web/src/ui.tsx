import type { Modes } from './api'

export function ModeBadges({ mode }: { mode: Modes }) {
  const badge = (label: string, value: string, real: boolean) => (
    <span key={label} className={`rounded px-2 py-0.5 text-xs font-medium ${real ? 'bg-emerald-100 text-emerald-800' : 'bg-amber-100 text-amber-900'}`}>
      {label}: {value}
    </span>
  )
  return (
    <div className="flex flex-wrap gap-2" data-testid="mode-badges">
      {badge('LLM', mode.llm === 'claude' ? 'Claude' : 'offline stand-in', mode.llm === 'claude')}
      {badge('Calendar', mode.calendar === 'google' ? 'Google' : 'local SQLite', mode.calendar === 'google')}
      {badge('Voice', mode.voice === 'livekit' ? 'LiveKit pipeline' : 'browser speech', mode.voice === 'livekit')}
    </div>
  )
}

export function OfflineBanner({ mode }: { mode: Modes }) {
  if (!mode.offline) return null
  const parts = [
    mode.llm !== 'claude' && 'replies come from a deterministic stand-in dialogue policy, not Claude',
    mode.calendar !== 'google' && 'bookings go to a local SQLite calendar, not Google Calendar',
    mode.voice !== 'livekit' && 'speech uses the browser (Web Speech API), not the Deepgram/ElevenLabs pipeline',
  ].filter(Boolean)
  return (
    <div role="status" className="border-b-2 border-amber-500 bg-amber-100 px-4 py-2 text-sm text-amber-950">
      <strong>OFFLINE MODE</strong>: {parts.join('; ')}. Add the keys in .env to go live (see README).
    </div>
  )
}
