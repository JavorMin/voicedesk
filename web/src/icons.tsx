// Icons drawn for voicedesk. Each one is a single line path in a 24x24 box.
const PATHS = {
  calcheck: 'M4 5h16v15H4z M4 9.5h16 M8 3v4 M16 3v4 M8.5 14.5l2.5 2.5 4.5-4.5',
  gauge: 'M4.2 18a9 9 0 1 1 15.6 0z M12 14.5l4-5.5',
  hangup: 'M2.5 14.5c5.3-5.5 13.7-5.5 19 0l-1.5 3.3-4.6-1.4v-2.7c-2.1-.7-4.7-.7-6.8 0v2.7L4 17.8z',
  log: 'M5 3h14v18H5z M8.5 8h7 M8.5 12h7 M8.5 16h4',
  message: 'M3 5h18v14H3z M3 6l9 7 9-7',
  micoff: 'M9 9v3a3 3 0 0 0 4.8 2.4 M15 11V6a3 3 0 0 0-5.7-1.3 M5.5 11.5a6.5 6.5 0 0 0 10.3 5.3 M18.2 13.3a6.5 6.5 0 0 0 .3-1.8 M12 18v3 M8.5 21h7 M4 3.5L20 20',
  phone: 'M6.5 3.5l3 .5 1 4-2 1.8a12 12 0 0 0 5.7 5.7l1.8-2 4 1 .5 3c0 1.7-1.3 3-3 3C10 20.5 3.5 14 3.5 6.5c0-1.7 1.3-3 3-3z',
  retry: 'M20 12a8 8 0 1 1-2.5-5.8 M18 2.5v4h-4',
  send: 'M3.5 11.5L20.5 4l-5.5 16-4-6.5z M11 13.5L20.5 4',
  shield: 'M12 3l8 3v6c0 4.5-3.4 7.7-8 9-4.6-1.3-8-4.5-8-9V6z M8.5 12l2.5 2.5 4.5-5',
  wave: 'M3 10v4 M6.6 7v10 M10.2 4v16 M13.8 8v8 M17.4 5.5v13 M21 10v4',
} as const

export type IconName = keyof typeof PATHS
export const LOGO = new URL('./logo.svg', import.meta.url).href

export function Icon({ name, className = 'size-4' }: { name: IconName; className?: string }) {
  return (
    <svg viewBox="0 0 24 24" className={`inline-block shrink-0 ${className}`} fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={PATHS[name]} />
    </svg>
  )
}
