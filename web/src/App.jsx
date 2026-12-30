import { useEffect, useState } from 'react'

const fmt = (n) => new Intl.NumberFormat('en-US').format(n ?? 0)
function countdown(seconds) {
  const s = Math.max(0, Math.ceil(seconds))
  if (s <= 0) return 'Expired. Refresh'
  const m = Math.floor(s / 60)
  return m > 0 ? `${m}m ${String(s % 60).padStart(2, '0')}s left` : `${s}s left`
}
const LABELS = { rehearsed: 'Rehearsed', approved: 'Approved', rejected: 'Rejected', expired: 'Expired', rolled_back: 'Rolled back', superseded: 'Superseded' }
const Logo = ({ size = 30 }) => (
  <svg width={size} height={size} viewBox="0 0 64 64" aria-hidden="true"><rect width="64" height="64" rx="12" fill="#6e6e6e" /><rect x="14" y="14" width="9" height="36" fill="#404040" /><rect x="28" y="14" width="9" height="36" fill="#8a8a8a" /><rect x="42" y="14" width="9" height="36" fill="#ffffff" /></svg>
)

export default function App() {
  const [keyInput, setKeyInput] = useState('')
  const [key, setKey] = useState('')
  const [unlocked, setUnlocked] = useState(false)
  const [pending, setPending] = useState([])
  const [applied, setApplied] = useState([])
  const [history, setHistory] = useState([])
  const [tab, setTab] = useState('queue')
  const [loadedAt, setLoadedAt] = useState(null)
  const [now, setNow] = useState(() => Date.now())
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [confirmId, setConfirmId] = useState(null)

  useEffect(() => {
    if (!pending.length) return undefined
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [pending.length])

  async function api(path, method, authKey = key, preserveError = false) {
    let res
    try { res = await fetch(path, { method, headers: { 'X-Approval-Key': authKey } }) }
    catch { setError('Could not reach the gateway.'); return null }
    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      if (res.status === 401) {
        setKey(''); setKeyInput(''); setUnlocked(false); setPending([]); setApplied([]); setHistory([])
        setError('Wrong approval key. Enter the current key and try again.')
      } else setError(typeof data.detail === 'string' ? data.detail : 'Request failed.')
      return null
    }
    if (!preserveError) setError(null)
    return data
  }
  async function load(authKey = key, preserveError = false) {
    if (!authKey) return
    setLoading(true)
    try {
      const items = await api('/actions', 'GET', authKey, preserveError)
      if (items === null) return
      setPending(items); setLoadedAt(Date.now()); setNow(Date.now())
      const done = await api('/rollbacks', 'GET', authKey, preserveError)
      if (done !== null) setApplied(done)
      const events = await api('/history', 'GET', authKey, preserveError)
      if (events !== null) setHistory(events)
    } finally { setLoading(false) }
  }
  useEffect(() => {
    if (!confirmId) return undefined
    const t = setTimeout(() => setConfirmId(null), 5000)
    return () => clearTimeout(t)
  }, [confirmId])

  async function decide(id, verb) {
    setConfirmId(null)
    setBusy(true)
    await api(`/actions/${id}/${verb}`, 'POST', key, true)
    await load(key, true)
    setBusy(false)
  }
  function unlock(e) {
    e.preventDefault()
    const k = keyInput.trim()
    if (!k) return
    setKey(k); setUnlocked(true); void load(k)
  }

  function effect(a) {
    const r = a.report || {}
    const isUpdate = a.action === 'update_rows' || r.action === 'update_rows'
    const kv = (o) => Object.entries(o || {}).map(([k, v]) => `${k} = '${v}'`).join(', ')
    const others = Object.entries(r.tables || {}).filter(([t, d]) => t !== r.table && (d.rows_deleted > 0 || d.rows_changed > 0))
    const before = r.rows_before ?? 0
    const after = r.rows_after ?? before
    const pct = before > 0 ? Math.max(2, Math.min(100, (after / before) * 100)) : 100
    return (
      <>
        <div className="gb-effect">
          <div>
            <p className="gb-kicker">{isUpdate ? 'Rows changed' : 'Rows deleted'}</p>
            <p className="gb-big">{fmt(isUpdate ? (r.rows_changed ?? r.rows_matched) : r.rows_deleted)}</p>
            <p className="gb-sub">from <span className="gb-mono">{r.table}</span>{isUpdate && <> · <span className="gb-mono">{kv(r.filter)} → {kv(r.set)}</span></>}</p>
          </div>
          {!isUpdate && before > 0 && (
            <div className="gb-meter" aria-label={`${fmt(before)} rows before, ${fmt(after)} after`}>
              <div className="gb-meter-row"><span>{fmt(before)}</span><span>before</span></div>
              <div className="gb-track"><span style={{ width: `${pct}%` }} /></div>
              <div className="gb-meter-row"><span>{fmt(after)}</span><span>after, if approved</span></div>
            </div>
          )}
        </div>
        {others.length > 0 && (
          <div className="gb-others">
            <p className="gb-kicker">Also affected: this is the hidden damage</p>
            {others.map(([t, d]) => (
              <div className="gb-other-row" key={t}>
                <span className="gb-mono">{t}</span>
                <span>{d.rows_deleted > 0 && <strong>−{fmt(d.rows_deleted)} deleted</strong>}{d.rows_changed > 0 && <strong>{fmt(d.rows_changed)} changed</strong>}</span>
              </div>
            ))}
          </div>
        )}
        {a.sql && <pre className="gb-sql">{a.sql}</pre>}
      </>
    )
  }

  const groups = new Map()
  for (const a of pending) if (a.group_id) groups.set(a.group_id, [...(groups.get(a.group_id) || []), a])
  const grouped = new Set([...groups.values()].filter((g) => g.length > 1).flat().map((a) => a.id))
  const seen = new Set()

  const card = (a) => {
    const high = a.risk === 'high' || a.report?.hidden_damage
    const left = typeof a.expires_in === 'number' ? a.expires_in - (loadedAt ? (now - loadedAt) / 1000 : 0) : null
    return (
      <article key={a.id} className={`gb-card${high ? ' is-risk' : ''}`}>
        <div className="gb-card-top">
          <span className={`gb-risk${high ? ' is-risk' : ''}`}>{high ? (a.report?.hidden_damage ? 'High risk · hidden damage' : 'High risk') : 'Normal risk'}</span>
          {left !== null && <span className={`gb-expires${left < 60 ? ' is-low' : ''}`}>{countdown(left)}</span>}
        </div>
        {effect(a)}
        {a.reason && <p className="gb-reason"><span>Agent says</span>{a.reason}</p>}
        <div className="gb-actions">
          <button type="button" className="gb-approve" disabled={busy} onClick={() => { if (high && confirmId !== a.id) { setConfirmId(a.id); return } void decide(a.id, 'approve') }}>{high && confirmId === a.id ? 'Confirm approve' : 'Approve effect'}</button>
          <button type="button" className="gb-reject" disabled={busy} onClick={() => void decide(a.id, 'reject')}>Reject</button>
        </div>
        <p className="gb-note">Production is untouched until you approve. Approval applies once, with a restore point saved first.</p>
      </article>
    )
  }

  return (
    <div className="gb-shell">
      <header className="gb-header">
        <div className="gb-brand"><Logo /><strong>Greybox</strong><span>Approval console</span></div>
        <span className="gb-live"><i />{unlocked ? 'Gateway connected' : 'Locked'}</span>
      </header>

      <main className="gb-main">
        <section className="gb-hero">
          <p className="gb-kicker">Rehearsed on a fork · production untouched</p>
          <h1>{tab === 'history' ? 'Every decision, on record.' : pending.length ? 'Waiting on you.' : 'Nothing waiting.'}</h1>
          <p className="gb-lede">The agent cannot approve its own request. You approve the measured effect, not the wording.</p>
          <div className="gb-stats">
            <div><strong>{pending.length}</strong><span>waiting</span></div>
            <div><strong>{applied.length}</strong><span>applied</span></div>
            <div><strong>{history.length}</strong><span>history events</span></div>
          </div>
        </section>

        {!unlocked && (
          <section className="gb-unlock">
            <div><p className="gb-kicker gb-kicker-dark">Approval key</p><h2>Unlock the queue</h2><p>Kept only in this page's memory. Never sent to the agent.</p></div>
            <form onSubmit={unlock}>
              <label htmlFor="approval-key">Approval key</label>
              <div className="gb-unlock-row">
                <input id="approval-key" type="password" autoComplete="current-password" placeholder="Enter approval key" value={keyInput} onChange={(e) => setKeyInput(e.target.value)} />
                <button type="submit">Unlock</button>
              </div>
            </form>
          </section>
        )}

        {error && <div className="gb-error" role="alert"><span>{error}</span><button type="button" onClick={() => (key ? void load() : setError(null))}>Retry</button></div>}

        <nav className="gb-tabs" aria-label="Approval screen">
          <button type="button" aria-pressed={tab === 'queue'} onClick={() => setTab('queue')}>Queue{pending.length ? ` (${pending.length})` : ''}</button>
          <button type="button" aria-pressed={tab === 'history'} onClick={() => { setTab('history'); if (key) void load() }}>History</button>
          <button type="button" className="gb-refresh" disabled={loading || busy || !key} onClick={() => void load()}>{loading ? 'Refreshing…' : 'Refresh'}</button>
        </nav>

        {tab === 'history' ? (
          <section aria-label="History">
            {!unlocked ? <p className="gb-empty">Enter the approval key to load history.</p>
              : loading ? <div className="gb-skeleton" />
              : history.length === 0 ? <p className="gb-empty">No history yet.</p>
              : <ol className="gb-history">{history.map((e, i) => (
                <li key={`${e.request}-${e.event}-${e.time}-${i}`}>
                  <span className={`gb-dot${e.hidden_damage ? ' is-risk' : ''}`} />
                  <div className="gb-history-body">
                    <div className="gb-history-top"><strong>{LABELS[e.event] || e.event}{e.hidden_damage ? ' · hidden damage' : ''}</strong>{e.time && <time>{new Date(e.time).toLocaleString()}</time>}</div>
                    {(e.table || e.rows_deleted != null || e.rows_changed != null) && <p>{e.action === 'update_rows' ? `${fmt(e.rows_changed)} rows changed` : e.rows_deleted != null ? `${fmt(e.rows_deleted)} rows deleted` : ''}{e.table ? <> in <span className="gb-mono">{e.table}</span></> : null}</p>}
                    {e.sql && <pre className="gb-sql">{e.sql}</pre>}
                    {e.request && <p className="gb-request">Request {e.request}</p>}
                  </div>
                </li>))}</ol>}
          </section>
        ) : (
          <>
            <section aria-label="Waiting for approval">
              {!unlocked ? <p className="gb-empty">Enter the approval key to load requests.</p>
                : loading ? <div className="gb-skeleton" />
                : pending.length === 0 ? <p className="gb-empty">Nothing waiting. When the agent submits a risky write, its rehearsal lands here.</p>
                : <div className="gb-stack">{pending.flatMap((a) => {
                    if (a.group_id && grouped.has(a.id)) {
                      if (seen.has(a.group_id)) return []
                      seen.add(a.group_id)
                      return [<div key={a.group_id}><p className="gb-alt">Alternatives: approving one removes the other.</p><div className="gb-alt-grid">{groups.get(a.group_id).map(card)}</div></div>]
                    }
                    return [card(a)]
                  })}</div>}
            </section>

            {unlocked && applied.length > 0 && (
              <section className="gb-applied" aria-label="Applied">
                <h2>Applied</h2>
                <div className="gb-stack">{applied.map((a) => (
                  <article key={a.id} className="gb-card">
                    <div className="gb-card-top"><span className="gb-risk">{a.rollbackable ? 'Latest · rollbackable' : 'Applied'}</span></div>
                    {effect(a)}
                    {a.rollbackable
                      ? <div className="gb-actions"><button type="button" className="gb-reject" disabled={busy} onClick={() => void decide(a.id, 'rollback')}>Roll back</button></div>
                      : <p className="gb-note">Only the most recent applied request can be rolled back.</p>}
                    <p className="gb-request">Request {a.id}{a.restore_point ? ` · Restore point ${a.restore_point}` : ''}</p>
                  </article>))}</div>
              </section>
            )}
          </>
        )}
      </main>
      <footer className="gb-footer"><Logo size={22} /><span>Greybox: let your agent rehearse before it touches production.</span></footer>
    </div>
  )
}
