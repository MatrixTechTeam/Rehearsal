import { useEffect, useState } from 'react'
import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Progress } from '@/components/ui/progress'
import { Separator } from '@/components/ui/separator'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'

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
      <div className="space-y-5">
        <div className="grid items-end gap-6 sm:grid-cols-2">
          <div>
            <p className="text-sm font-medium text-muted-foreground">{isUpdate ? 'Rows changed' : 'Rows deleted'}</p>
            <p className="mt-1 text-5xl font-medium leading-none tracking-tight tabular-nums sm:text-6xl">{fmt(isUpdate ? (r.rows_changed ?? r.rows_matched) : r.rows_deleted)}</p>
            <p className="mt-3 text-sm text-muted-foreground">
              from <span className="font-mono text-[13px]">{r.table}</span>
              {isUpdate && <span className="font-mono text-[13px]"> · {kv(r.filter)} → {kv(r.set)}</span>}
            </p>
          </div>
          {!isUpdate && before > 0 && (
            <div className="space-y-2">
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="font-semibold tabular-nums">{fmt(before)}</span>
                <span className="text-muted-foreground">rows before</span>
              </div>
              <Progress value={pct} className="min-h-2 bg-secondary" aria-label={`${fmt(before)} rows before, ${fmt(after)} after`} />
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="font-semibold tabular-nums">{fmt(after)}</span>
                <span className="text-muted-foreground">after, if approved</span>
              </div>
            </div>
          )}
        </div>
        {others.length > 0 && (
          <div className="space-y-2">
            <p className="text-sm font-semibold text-risk">Also affected: hidden damage</p>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Table</TableHead>
                  <TableHead className="text-right">Deleted</TableHead>
                  <TableHead className="text-right">Changed</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {others.map(([t, d]) => (
                  <TableRow key={t}>
                    <TableCell className="font-mono text-[13px]">{t}</TableCell>
                    <TableCell className={`text-right tabular-nums ${d.rows_deleted > 0 ? 'font-semibold text-risk' : 'text-muted-foreground'}`}>{d.rows_deleted > 0 ? `−${fmt(d.rows_deleted)}` : '0'}</TableCell>
                    <TableCell className={`text-right tabular-nums ${d.rows_changed > 0 ? 'font-semibold text-risk' : 'text-muted-foreground'}`}>{d.rows_changed > 0 ? fmt(d.rows_changed) : '0'}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
        {a.sql && <pre className="whitespace-pre-wrap break-words rounded-lg bg-code p-4 font-mono text-sm leading-relaxed text-code-foreground">{a.sql}</pre>}
      </div>
    )
  }

  const groups = new Map()
  for (const a of pending) if (a.group_id) groups.set(a.group_id, [...(groups.get(a.group_id) || []), a])
  const grouped = new Set([...groups.values()].filter((g) => g.length > 1).flat().map((a) => a.id))
  const seen = new Set()

  const card = (a) => {
    const high = a.risk === 'high' || a.report?.hidden_damage
    const left = typeof a.expires_in === 'number' ? a.expires_in - (loadedAt ? (now - loadedAt) / 1000 : 0) : null
    const confirming = high && confirmId === a.id
    return (
      <Card key={a.id} className={high ? 'ring-risk-border' : undefined}>
        <CardContent className="space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <Badge variant={high ? 'destructive' : 'secondary'} className={high ? 'border-risk-border bg-risk-subtle text-risk' : undefined}>
              {high ? (a.report?.hidden_damage ? 'High risk · hidden damage' : 'High risk') : 'Normal risk'}
            </Badge>
            {left !== null && <span className={`text-sm font-medium tabular-nums ${left < 60 ? 'text-destructive' : 'text-muted-foreground'}`}>{countdown(left)}</span>}
          </div>
          {effect(a)}
          {a.reason && (
            <div className="space-y-1">
              <Separator />
              <p className="pt-3 text-[13px] font-medium text-muted-foreground">Agent says</p>
              <p className="text-[15px] leading-relaxed">{a.reason}</p>
            </div>
          )}
          <div className="flex flex-col gap-2 sm:flex-row">
            {confirming ? (
              <>
                <Button type="button" variant="destructive" size="lg" className="min-h-11 flex-1 bg-destructive! text-white! hover:bg-destructive/90" disabled={busy} onClick={() => void decide(a.id, 'approve')}>Confirm approve</Button>
                <Button type="button" variant="ghost" size="lg" className="min-h-11" disabled={busy} onClick={() => setConfirmId(null)}>Cancel</Button>
              </>
            ) : (
              <Button type="button" size="lg" className="min-h-11 flex-1" disabled={busy} onClick={() => { if (high) { setConfirmId(a.id); return } void decide(a.id, 'approve') }}>Approve effect</Button>
            )}
            <Button type="button" variant="outline" size="lg" className="min-h-11 flex-1" disabled={busy} onClick={() => void decide(a.id, 'reject')}>Reject</Button>
          </div>
          <p className="text-sm leading-relaxed text-muted-foreground">Production is untouched until you approve. Approval applies once, with a restore point saved first.</p>
        </CardContent>
      </Card>
    )
  }

  return (
    <div className="flex min-h-screen flex-col">
      <header className="sticky top-0 z-10 border-b bg-background/90 backdrop-blur">
        <div className="mx-auto flex w-full max-w-5xl items-center justify-between gap-4 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-3">
            <Logo />
            <strong className="text-[17px] font-semibold tracking-tight">Greybox</strong>
            <span className="hidden border-l pl-3 text-sm text-muted-foreground sm:inline">Approval console</span>
          </div>
          <Badge variant={unlocked ? 'secondary' : 'outline'}>
            <span aria-hidden="true" className={`size-2 rounded-full ${unlocked ? 'bg-accent' : 'bg-muted-foreground'}`} />
            {unlocked ? 'Gateway connected' : 'Locked'}
          </Badge>
        </div>
      </header>

      <main className="mx-auto w-full max-w-5xl flex-1 px-4 py-10 sm:px-6 sm:py-12">
        <section className="space-y-3">
          <h1 className="max-w-2xl text-3xl font-medium leading-tight tracking-tight text-balance sm:text-4xl">
            {tab === 'history' ? 'Every decision, on record.' : !unlocked ? 'Locked.' : pending.length ? 'Waiting on you.' : 'Nothing waiting.'}
          </h1>
          <p className="max-w-2xl text-base leading-relaxed text-muted-foreground">
            The agent cannot approve its own request. You approve the measured effect, not the wording.
          </p>
          {unlocked && (
            <p className="text-sm tabular-nums text-muted-foreground">
              {pending.length} waiting · {applied.length} applied · {history.length} history events
            </p>
          )}
        </section>

        {!unlocked && (
          <Card className="mt-8">
            <CardContent className="grid gap-6 md:grid-cols-2 md:items-end">
              <div className="space-y-2">
                <h2 className="text-xl font-medium tracking-tight">Unlock the queue</h2>
                <p className="text-sm leading-relaxed text-muted-foreground">Kept only in this page&apos;s memory. Never sent to the agent.</p>
              </div>
              <form onSubmit={unlock} className="space-y-2">
                <Label htmlFor="approval-key">Approval key</Label>
                <div className="flex flex-col gap-2 sm:flex-row">
                  <Input id="approval-key" type="password" autoComplete="current-password" placeholder="Enter approval key" className="min-h-11 flex-1" value={keyInput} onChange={(e) => setKeyInput(e.target.value)} />
                  <Button type="submit" size="lg" className="min-h-11">Unlock</Button>
                </div>
              </form>
            </CardContent>
          </Card>
        )}

        {error && (
          <Alert variant="destructive" className="mt-6">
            <AlertDescription>{error}</AlertDescription>
            <AlertAction>
              <Button type="button" variant="outline" size="sm" onClick={() => (key ? void load() : setError(null))}>Retry</Button>
            </AlertAction>
          </Alert>
        )}

        <Tabs value={tab} onValueChange={(v) => { setTab(v); if (v === 'history' && key) void load() }} className="mt-10 flex flex-col gap-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <TabsList aria-label="Approval screen" className="h-11!">
              <TabsTrigger value="queue" className="px-4 data-active:bg-card data-active:shadow-sm">Queue{pending.length ? ` (${pending.length})` : ''}</TabsTrigger>
              <TabsTrigger value="history" className="px-4 data-active:bg-card data-active:shadow-sm">History</TabsTrigger>
            </TabsList>
            <Button type="button" variant="ghost" size="sm" disabled={loading || busy || !key} onClick={() => void load()}>{loading ? 'Refreshing…' : 'Refresh'}</Button>
          </div>

          <TabsContent value="queue" className="space-y-10 outline-none">
            <section aria-label="Waiting for approval">
              {!unlocked ? <p className="text-muted-foreground">Enter the approval key to load requests.</p>
                : loading ? <div className="space-y-4" aria-busy="true"><Skeleton className="h-64 w-full rounded-xl" /></div>
                : pending.length === 0 ? <p className="text-muted-foreground">Nothing waiting. When the agent submits a risky write, its rehearsal lands here.</p>
                : <div className="space-y-5">{pending.flatMap((a) => {
                    if (a.group_id && grouped.has(a.id)) {
                      if (seen.has(a.group_id)) return []
                      seen.add(a.group_id)
                      return [<div key={a.group_id}><p className="mb-3 font-medium">Alternatives: approving one removes the other.</p><div className="grid items-start gap-5 lg:grid-cols-2">{groups.get(a.group_id).map(card)}</div></div>]
                    }
                    return [card(a)]
                  })}</div>}
            </section>

            {unlocked && applied.length > 0 && (
              <section aria-label="Applied" className="space-y-4">
                <h2 className="text-2xl font-medium tracking-tight">Applied</h2>
                <div className="space-y-5">{applied.map((a) => (
                  <Card key={a.id}>
                    <CardContent className="space-y-5">
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <Badge variant="secondary" className={a.rollbackable ? 'bg-accent text-accent-foreground' : undefined}>{a.rollbackable ? 'Latest · rollbackable' : 'Applied'}</Badge>
                      </div>
                      {effect(a)}
                      {a.rollbackable
                        ? <Button type="button" variant="secondary" size="lg" className="min-h-11" disabled={busy} onClick={() => void decide(a.id, 'rollback')}>Roll back</Button>
                        : <p className="text-sm text-muted-foreground">Only the most recent applied request can be rolled back.</p>}
                      <Separator />
                      <p className="break-all font-mono text-xs text-muted-foreground">Request {a.id}{a.restore_point ? ` · Restore point ${a.restore_point}` : ''}</p>
                    </CardContent>
                  </Card>))}</div>
              </section>
            )}
          </TabsContent>

          <TabsContent value="history" className="outline-none">
            <section aria-label="History">
              {!unlocked ? <p className="text-muted-foreground">Enter the approval key to load history.</p>
                : loading ? <div aria-busy="true"><Skeleton className="h-48 w-full rounded-xl" /></div>
                : history.length === 0 ? <p className="text-muted-foreground">No history yet.</p>
                : <ol className="space-y-4">{history.map((e, i) => (
                  <li key={`${e.request}-${e.event}-${e.time}-${i}`} className="flex gap-4">
                    <span aria-hidden="true" className={`mt-5 size-3 shrink-0 rounded-full ${e.hidden_damage ? 'bg-risk' : 'bg-accent'}`} />
                    <Card size="sm" className="min-w-0 flex-1">
                      <CardContent className="space-y-2 py-4">
                        <div className="flex flex-wrap items-baseline justify-between gap-2">
                          <strong className="font-medium">{LABELS[e.event] || e.event}{e.hidden_damage ? ' · hidden damage' : ''}</strong>
                          {e.time && <time className="text-sm text-muted-foreground">{new Date(e.time).toLocaleString()}</time>}
                        </div>
                        {(e.table || e.rows_deleted != null || e.rows_changed != null) && <p className="text-sm text-muted-foreground">{e.action === 'update_rows' ? `${fmt(e.rows_changed)} rows changed` : e.rows_deleted != null ? `${fmt(e.rows_deleted)} rows deleted` : ''}{e.table ? <> in <span className="font-mono text-[13px]">{e.table}</span></> : null}</p>}
                        {e.sql && <pre className="whitespace-pre-wrap break-words rounded-lg bg-code p-3 font-mono text-[13px] leading-relaxed text-code-foreground">{e.sql}</pre>}
                        {e.request && <p className="break-all font-mono text-xs text-muted-foreground">Request {e.request}</p>}
                      </CardContent>
                    </Card>
                  </li>))}</ol>}
            </section>
          </TabsContent>
        </Tabs>
      </main>

      <footer className="border-t">
        <div className="mx-auto flex w-full max-w-5xl items-center gap-3 px-4 py-5 text-sm text-muted-foreground sm:px-6">
          <Logo size={22} />
          <span>Greybox: let your agent rehearse before it touches production.</span>
        </div>
      </footer>
    </div>
  )
}
