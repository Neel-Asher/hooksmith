import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Activity, ArrowDownLeft, ArrowUpRight, Check, Copy, Inbox, Play, Plus, Radio, Webhook, Zap } from 'lucide-react'
import './style.css'

type InboxRecord = { id: string; name: string; created_at: string }
type EventRecord = { id: string; method: string; body: string; headers: Record<string, string>; created_at: string; size_bytes: number }
type Attempt = { id: string; status_code: number | null; scenario: string; duration_ms: number; response_body: string; created_at: string; destination: string; error: string | null; job_id: string | null; attempt_number: number | null }
type Destination = { id: string; url: string | null }
type Job = { id: string; destination: string; target_url: string; status: 'queued' | 'running' | 'retrying' | 'delivered' | 'failed'; attempt_count: number; max_attempts: number; next_attempt_at: number; last_error: string | null }
const jobLabels = { queued: 'Queued', running: 'Delivering', retrying: 'Waiting to retry', delivered: 'Delivered', failed: 'Failed — stopped' }

async function api<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, body === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  })
  if (!response.ok) {
    const data = await response.json().catch(() => ({}))
    throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${response.status}). Please try again.`)
  }
  return response.json()
}
function pretty(value: string) {
  try { return JSON.stringify(JSON.parse(value), null, 2) } catch { return value || '(empty body)' }
}
function time(value: string) { return new Date(value).toLocaleTimeString() }
function eventName(event: EventRecord) {
  try {
    const body = JSON.parse(event.body)
    return String(body.type || body.event || 'Incoming webhook')
  } catch { return 'Incoming webhook' }
}

function App() {
  const [inboxes, setInboxes] = useState<InboxRecord[]>([])
  const [inboxId, setInboxId] = useState('')
  const [events, setEvents] = useState<EventRecord[]>([])
  const [eventId, setEventId] = useState('')
  const [attempts, setAttempts] = useState<Attempt[]>([])
  const [jobs, setJobs] = useState<Job[]>([])
  const [maxAttempts, setMaxAttempts] = useState(3)
  const [destinations, setDestinations] = useState<Destination[]>([])
  const [destination, setDestination] = useState('demo')
  const [name, setName] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState(false)
  const [tab, setTab] = useState<'payload' | 'headers'>('payload')
  const inbox = inboxes.find(item => item.id === inboxId)
  const event = events.find(item => item.id === eventId)
  const endpoint = `${window.location.origin}/hooks/${inboxId}`

  useEffect(() => {
    api<Destination[]>('/api/destinations').then(setDestinations).catch(err => setError(err.message))
    api<InboxRecord[]>('/api/inboxes').then(items => {
      setInboxes(items); setInboxId(items[0]?.id || '')
    }).catch(err => setError(err.message))
  }, [])
  useEffect(() => {
    setEvents([]); setEventId('')
    if (!inboxId) return
    let active = true
    const refresh = () => api<EventRecord[]>(`/api/inboxes/${inboxId}/events`).then(items => {
      if (active) {
        setEvents(items)
        setEventId(current => items.some(item => item.id === current) ? current : items[0]?.id || '')
      }
    }).catch(err => { if (active) setError(err.message) })
    refresh()
    const timer = setInterval(refresh, 2500)
    return () => { active = false; clearInterval(timer) }
  }, [inboxId])
  useEffect(() => {
    setAttempts([]); setJobs([])
    if (!eventId) return
    let active = true
    let timer: ReturnType<typeof setTimeout>
    const refresh = async () => {
      try {
        const [attemptItems, jobItems] = await Promise.all([
          api<Attempt[]>(`/api/events/${eventId}/attempts`),
          api<Job[]>(`/api/events/${eventId}/jobs`),
        ])
        if (active) { setAttempts(attemptItems); setJobs(jobItems) }
      } catch (err) {
        if (active) setError(err instanceof Error ? err.message : 'Could not refresh delivery progress')
      } finally {
        if (active) timer = setTimeout(refresh, 1000)
      }
    }
    refresh()
    return () => { active = false; clearTimeout(timer) }
  }, [eventId])

  async function perform(action: () => Promise<void>) {
    setBusy(true); setError('')
    try { await action() } catch (err) { setError(err instanceof Error ? err.message : 'Something went wrong') }
    finally { setBusy(false) }
  }
  async function createInbox() {
    await perform(async () => {
      const item = await api<InboxRecord>('/api/inboxes', { name: name.trim() })
      setInboxes(current => [item, ...current]); setInboxId(item.id); setName('')
    })
  }
  async function sendSample() {
    await perform(async () => {
      await api(`/hooks/${inboxId}`, {
        id: crypto.randomUUID(), type: 'payment.completed',
        data: { order_id: 'ORD-1042', amount: 4900, currency: 'USD', customer: 'demo@example.com' },
      })
      const items = await api<EventRecord[]>(`/api/inboxes/${inboxId}/events`)
      setEvents(items); setEventId(items[0]?.id || '')
    })
  }
  async function replay(scenario: 'success' | 'failure') {
    await perform(async () => {
      const job = await api<Job>(`/api/events/${eventId}/replay`, { scenario, destination, max_attempts: maxAttempts })
      setJobs(current => [job, ...current.filter(item => item.id !== job.id)])
    })
  }

  return <div className="shell">
    <aside className="sidebar">
      <a className="brand" href="/"><span className="brand-icon"><Webhook size={23}/></span>hooksmith<span className="version">LAB</span></a>
      <div className="workspace"><span className="avatar">N</span><div>Local workspace<small>Your webhook playground</small></div></div>
      <div className="section-label">WORKSPACE</div>
      <div className="nav-active"><Inbox size={17}/> Webhook inboxes <span>{inboxes.length}</span></div>
      <div className="section-label inbox-label">YOUR INBOXES</div>
      {inboxes.map(item => <button disabled={busy} className={`inbox-link ${inboxId === item.id ? 'selected' : ''}`} key={item.id} onClick={() => setInboxId(item.id)}><span className="dot"/>{item.name}</button>)}
      <form onSubmit={e => { e.preventDefault(); createInbox() }} className="create-form">
        <label className="sr-only" htmlFor="inbox-name">New inbox name</label>
        <input id="inbox-name" placeholder="New inbox name" maxLength={80} value={name} onChange={e => setName(e.target.value)}/>
        <button aria-label="Create inbox" disabled={busy || !name.trim()}><Plus size={17}/></button>
      </form>
      <div className="sidebar-note"><Zap size={18}/><strong>Break it. Understand it.</strong><p>Explore what happens when webhook delivery doesn’t go to plan.</p></div>
      <div className="local-status"><span className="dot"/> Local development <span>v0.1</span></div>
    </aside>
    <main>
      <header className="topbar"><span>Workspace <span className="slash">/</span> <strong>Webhook inboxes</strong></span><span className="local-pill"><span className="dot"/> LOCAL LAB</span></header>
      <div className="content">
        <div className="heading"><div><div className="eyebrow">CAPTURE · INSPECT · REPLAY</div><h1>{inbox?.name || 'Your webhook lab'}</h1><p>Every request tells a story. Find out what happened.</p></div><button className="primary" disabled={!inboxId || busy} onClick={sendSample}><Zap size={16}/> Send sample event</button></div>
        {error && <div className="error" role="alert">{error}<button onClick={() => setError('')}>Dismiss</button></div>}
        {!inbox ? <section className="welcome"><Webhook size={42}/><h2>Give your first webhook a home.</h2><p>Create an inbox in the sidebar, then send a sample event.<br/>You’ll see its payload, headers, and replay history here.</p></section> : <>
          <section className="endpoint"><div><span className="section-label">INBOX ENDPOINT</span><div className="endpoint-url"><span className="method">POST</span><code>{endpoint}</code></div></div><button className="icon-button" aria-label="Copy endpoint" onClick={() => perform(async () => { await navigator.clipboard.writeText(endpoint); setCopied(true); setTimeout(() => setCopied(false), 2000) })}>{copied ? <Check size={18}/> : <Copy size={18}/>}</button></section>
          <div className="metrics"><div><span className="metric-icon"><ArrowDownLeft size={19}/></span><div><small>Captured events</small><strong>{events.length}<span> latest 100</span></strong></div></div><div><span className="metric-icon"><ArrowUpRight size={19}/></span><div><small>Selected event replays</small><strong>{attempts.length}<span> attempts</span></strong></div></div><div><span className="metric-icon"><Radio size={19}/></span><div><small>Inbox activity</small><strong className="listening">Listening<span> refreshes every 2.5s</span></strong></div></div></div>
          <section className="inspector">
            <div className="event-list"><div className="panel-title"><h2>Incoming events</h2><span className="count">{events.length}</span></div>
              {!events.length && <div className="empty"><Inbox size={28}/><p>Waiting for the first event.</p><small>Send a sample or POST to your endpoint.</small></div>}
              {events.map(item => <button disabled={busy} key={item.id} onClick={() => setEventId(item.id)} className={`event-item ${item.id === eventId ? 'active' : ''}`}><div><span className="method">POST</span><time>{time(item.created_at)}</time></div><strong>{eventName(item)}</strong><small>{item.id.slice(0, 12)} <span>· {item.size_bytes} B</span></small></button>)}
            </div>
            <div className="event-detail">{!event ? <div className="empty detail-empty"><Activity size={32}/><h2>A closer look starts here</h2><p>Select an event to inspect the request.</p></div> : <>
              <div className="panel-title"><div><h2>Event details</h2><small>{event.id}</small></div><span className="received"><span className="dot"/> Captured</span></div>
              <div className="tabs"><button className={tab === 'payload' ? 'active' : ''} onClick={() => setTab('payload')}>Payload</button><button className={tab === 'headers' ? 'active' : ''} onClick={() => setTab('headers')}>Headers <span>{Object.keys(event.headers).length}</span></button><span>{event.size_bytes} bytes</span></div>
              <pre className="payload">{tab === 'payload' ? pretty(event.body) : JSON.stringify(event.headers, null, 2)}</pre>
              <div className="replay-box">
                <h3><Play size={15}/> Replay this event</h3>
                <p>Queue the original body for delivery. Temporary failures retry automatically.</p>
                <label className="destination-label" htmlFor="destination">Destination</label>
                <select id="destination" value={destination} disabled={busy} onChange={e => setDestination(e.target.value)}>
                  <option value="demo">Built-in demo</option>
                  {destinations.filter(item => item.id !== 'demo').map(item => <option key={item.id} value={item.id}>{item.id}</option>)}
                </select>
                <p className="destination-url">{destination === 'demo' ? 'Runs inside Hooksmith' : destinations.find(item => item.id === destination)?.url}</p>
                <label className="destination-label" htmlFor="max-attempts">Maximum attempts, including the first delivery</label>
                <select id="max-attempts" value={maxAttempts} disabled={busy} onChange={e => setMaxAttempts(Number(e.target.value))}>
                  <option value={1}>1 — no retries</option>
                  <option value={3}>3 — retry after 2s, then 4s</option>
                  <option value={5}>5 — retry after 2s, 4s, 8s, then 16s</option>
                </select>
                <div className="replay-actions">
                  <button disabled={busy || !destinations.length} onClick={() => replay('success')}><Play size={14}/>{busy ? 'Queueing…' : 'Queue delivery'}</button>
                  {destination === 'demo' && <button className="failure" disabled={busy} onClick={() => replay('failure')}><Zap size={14}/> Queue failure → 500</button>}
                </div>
                <p>One job per click · 5-second timeout per attempt · progress refreshes every second</p>
              </div>
              <div className="jobs">
                <h3>Delivery jobs <span>{jobs.length}</span></h3>
                {!jobs.length && <p className="muted">Queue a delivery to follow its progress here.</p>}
                {jobs.map(job => <div className="job" key={job.id}>
                  <div className="job-heading"><strong>{job.destination === 'demo' ? 'Built-in demo' : job.destination}</strong><span className={`job-status ${job.status}`}>{jobLabels[job.status]}</span></div>
                  <p className="muted">Job {job.id.slice(0, 8)} · {job.attempt_count}/{job.max_attempts} attempts started</p>
                  {job.status === 'queued' && <p className="muted">Waiting for a worker. Jobs remain saved while the worker is stopped.</p>}
                  {job.status === 'retrying' && <p className="muted">Next attempt due {new Date(job.next_attempt_at * 1000).toLocaleTimeString()}</p>}
                  {job.last_error && <p className="delivery-error">{job.last_error}</p>}
                </div>)}
              </div>
              <div className="attempts"><h3>Delivery attempts <span>{attempts.length}</span></h3>{!attempts.length ? <p className="muted">No replays yet. Choose a destination and send this event.</p> : attempts.map(attempt => {
                const delivered = !attempt.error && attempt.status_code !== null && attempt.status_code >= 200 && attempt.status_code < 300
                return <div className="attempt" key={attempt.id}>
                  <div><span className={`status ${delivered ? '' : 'bad'}`}>{attempt.status_code ?? 'ERR'}</span><strong>{attempt.error ? 'Delivery error' : delivered ? 'Delivered' : 'Rejected'}</strong><span>{attempt.duration_ms} ms · {time(attempt.created_at)}</span></div>
                  <p className="muted">To: {attempt.destination === 'demo' ? 'Built-in demo' : attempt.destination}</p>
                  {attempt.job_id && <p className="muted">Job {attempt.job_id.slice(0, 8)} · attempt {attempt.attempt_number}</p>}
                  {attempt.error && <p className="delivery-error">{attempt.error}</p>}
                  {attempt.response_body && <code>{attempt.response_body}</code>}
                </div>
              })}</div>
            </>}</div>
          </section>
        </>}
        <footer><Webhook size={14}/> Hooksmith <span>Built for the moments between request and response.</span></footer>
      </div>
    </main>
  </div>
}

createRoot(document.getElementById('root')!).render(<App/>)
