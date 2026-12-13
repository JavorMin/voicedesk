// Browser demo transport: Web Speech API in (SpeechRecognition) and out (speechSynthesis).
// Barge-in decisions are made by the server; this file only reports what was heard and plays audio.

interface SR extends EventTarget {
  continuous: boolean
  interimResults: boolean
  lang: string
  onresult: ((e: SpeechRecognitionEvent) => void) | null
  onerror: ((e: SpeechRecognitionErrorEvent) => void) | null
  onend: (() => void) | null
  start(): void
  abort(): void
}
const w = window as unknown as { SpeechRecognition?: new () => SR; webkitSpeechRecognition?: new () => SR }
const SRCtor = w.SpeechRecognition ?? w.webkitSpeechRecognition
export const speechSupported = Boolean(SRCtor) && 'speechSynthesis' in window

const words = (s: string) => s.toLowerCase().match(/[a-z0-9']+/g) ?? []

/** True if what the mic picked up is most likely our own TTS coming back through the speakers.
 * ponytail: word-overlap heuristic; a caller repeating the offer ("Thursday at 2 PM") counts as echo.
 * Headphones remove the problem; the LiveKit path uses real echo cancellation. */
export function isEcho(heard: string, assistantText: string): boolean {
  const h = words(heard)
  if (!h.length || !assistantText) return false
  const a = new Set(words(assistantText))
  return h.filter((x) => a.has(x)).length / h.length >= 0.6
}

type Item = { turn: number; text: string }

export class Player {
  private queue: Item[] = []
  private current: (Item & { startedAt: number; char: number | null }) | null = null
  private spoken = '' // finished sentences of the turn being played
  private turn: number | null = null
  private started = new Set<number>()
  private endedAt = 0
  private lastTurnText = ''
  onFirstAudio?: (turn: number) => void
  onChange?: () => void

  get playing() {
    return this.current !== null
  }

  enqueue(turn: number, text: string) {
    this.queue.push({ turn, text })
    if (!this.current) this.next()
  }

  /** What the caller has actually heard of the current turn: finished sentences plus the words of the
   * current one up to the last word boundary (or a ~14 chars/s estimate if the voice reports none). */
  heard(): string {
    const c = this.current
    if (!c) return this.spoken.trim()
    const n = !c.startedAt ? 0 : c.char ?? Math.round(((performance.now() - c.startedAt) / 1000) * 14)
    return `${this.spoken}${c.text.slice(0, n)}`.trim()
  }

  /** Text that could be echoing back right now (playing, or finished under 1.5 s ago). */
  echoText(): string {
    if (this.current) return [this.spoken, this.current.text, ...this.queue.map((q) => q.text)].join(' ')
    return performance.now() - this.endedAt < 1500 ? this.lastTurnText : ''
  }

  stop() {
    this.queue = []
    if (this.current) this.finish()
    speechSynthesis.cancel()
  }

  private finish() {
    this.lastTurnText = this.echoText()
    this.current = null
    this.endedAt = performance.now()
    this.onChange?.()
  }

  private next() {
    const item = this.queue.shift()
    if (!item) return this.finish()
    if (this.turn !== item.turn) {
      this.turn = item.turn
      this.spoken = ''
    }
    const cur = { ...item, startedAt: 0, char: null as number | null }
    this.current = cur
    const u = new SpeechSynthesisUtterance(item.text)
    u.lang = 'en-US'
    u.onstart = () => {
      cur.startedAt = performance.now()
      if (!this.started.has(item.turn)) {
        this.started.add(item.turn)
        this.onFirstAudio?.(item.turn)
      }
    }
    u.onboundary = (e) => {
      if (e.name === 'word') cur.char = e.charIndex
    }
    u.onend = u.onerror = () => {
      if (this.current !== cur) return // cancelled by stop()
      this.spoken += item.text + ' '
      this.next()
    }
    this.onChange?.()
    speechSynthesis.speak(u)
  }
}

export class Recognizer {
  private sr: SR | null = null
  private active = false
  private lastSpeechAt = 0
  onInterim?: (text: string) => void
  onFinal?: (text: string, confidence: number | null, eotMs: number | null) => void
  onError?: (error: string) => void

  start() {
    if (!SRCtor) return this.onError?.('not supported in this browser')
    const sr = new SRCtor()
    sr.continuous = true
    sr.interimResults = true
    sr.lang = 'en-US'
    sr.onresult = (e) => {
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i]
        const text = r[0].transcript.trim()
        if (!text) continue
        if (r.isFinal) {
          // end-of-turn delay as the browser endpointer sees it: last interim result -> final result
          const eot = this.lastSpeechAt ? Math.round(performance.now() - this.lastSpeechAt) : null
          this.lastSpeechAt = 0
          this.onFinal?.(text, r[0].confidence || null, eot)
        } else {
          this.lastSpeechAt = performance.now()
          this.onInterim?.(text)
        }
      }
    }
    sr.onerror = (e) => {
      if (e.error === 'no-speech' || e.error === 'aborted') return
      if (e.error === 'not-allowed' || e.error === 'service-not-allowed') this.active = false
      this.onError?.(e.error)
    }
    sr.onend = () => {
      if (!this.active) return
      try {
        sr.start() // Chrome ends recognition on its own after a while; keep listening
      } catch {
        /* already restarting */
      }
    }
    this.sr = sr
    this.active = true
    sr.start()
  }

  stop() {
    this.active = false
    this.sr?.abort()
    this.sr = null
  }
}
