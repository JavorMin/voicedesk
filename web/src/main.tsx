import { StrictMode, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import { getJSON, type Config } from './api'
import { ModeBadges, OfflineBanner } from './ui'
import { Icon, LOGO } from './icons'
import CallPage from './CallPage'
import AdminPage from './AdminPage'

function App() {
  const [route, setRoute] = useState(location.hash)
  const [cfg, setCfg] = useState<Config | null>(null)
  const [err, setErr] = useState('')
  useEffect(() => {
    const on = () => setRoute(location.hash)
    window.addEventListener('hashchange', on)
    getJSON<Config>('/api/config').then(setCfg).catch((e) => setErr(String(e)))
    return () => window.removeEventListener('hashchange', on)
  }, [])
  if (err) return <p className="p-6 text-red-700">Cannot reach the voicedesk API: {err}</p>
  if (!cfg) return <p className="p-6">Loading...</p>
  const admin = route.startsWith('#/admin')
  return (
    <>
      <OfflineBanner mode={cfg.mode} />
      <header className="flex flex-wrap items-center gap-4 border-b-4 border-brand-500 bg-linear-to-r from-slate-800 via-brand-800 to-brand-600 px-4 py-3 text-white">
        <h1 className="flex items-center gap-2 text-lg font-semibold"><img src={LOGO} alt="" className="size-7" />{cfg.business} <span className="font-normal text-slate-200">front desk (demo)</span></h1>
        <nav className="flex gap-3 text-sm">
          <a href="#/" className={`inline-flex items-center gap-1.5 ${admin ? 'text-slate-200 hover:text-white' : 'font-semibold underline underline-offset-4'}`}><Icon name="phone" />Call</a>
          <a href="#/admin" className={`inline-flex items-center gap-1.5 ${admin ? 'font-semibold underline underline-offset-4' : 'text-slate-200 hover:text-white'}`}><Icon name="gauge" />Admin</a>
        </nav>
        <div className="ml-auto"><ModeBadges mode={cfg.mode} /></div>
      </header>
      <main className="mx-auto max-w-6xl p-4">{admin ? <AdminPage /> : <CallPage cfg={cfg} />}</main>
    </>
  )
}

createRoot(document.getElementById('root')!).render(<StrictMode><App /></StrictMode>)
