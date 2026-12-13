export type Modes = { llm: string; calendar: string; voice: string; offline: boolean }
export type Config = {
  mode: Modes
  business: string
  timezone: string
  today: string
  silence_seconds: number
  services: { id: string; name: string; minutes: number }[]
}

export async function getJSON<T>(url: string): Promise<T> {
  const r = await fetch(url)
  if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`)
  return r.json() as Promise<T>
}

export const localTime = (iso: string) => iso.slice(11, 16) // ISO with the business offset -> HH:MM
