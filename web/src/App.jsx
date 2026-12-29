import { useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'

const fmt = (n) => new Intl.NumberFormat('en-US').format(n)

export default function App() {
  const [keyInput, setKeyInput] = useState('')
  const [key, setKey] = useState('')
  const [unlocked, setUnlocked] = useState(false)
  const [pending, setPending] = useState([])
  const [applied, setApplied] = useState([])
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  async function api(path, method, authKey = key, preserveError = false) {
    let res
    try {
      res = await fetch(path, { method, headers: { 'X-Approval-Key': authKey } })
    } catch {
      setError('Could not reach the gateway.')
      return null
    }
    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      if (res.status === 401) {
        setKey('')
        setKeyInput('')
        setUnlocked(false)
        setError('Wrong approval key. Enter the current key and try again.')
      } else {
        const detail = data.detail
        setError(typeof detail === 'string' ? detail : 'Request failed.')
      }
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
      setPending(items)
      const done = await api('/rollbacks', 'GET', authKey, preserveError)
      if (done !== null) setApplied(done)
    } finally {
      setLoading(false)
    }
  }

  async function decide(id, verb) {
    setBusy(true)
    await api(`/actions/${id}/${verb}`, 'POST', key, true)
    await load(key, true)
    setBusy(false)
  }

  function unlock(e) {
    e.preventDefault()
    const k = keyInput.trim()
    if (!k) return
    setKey(k)
    setUnlocked(true)
    void load(k)
  }

  function effectHead(a) {
    const r = a.report
    const isUpdate = a.action === 'update_rows' || r.action === 'update_rows'
    const kv = (obj) =>
      Object.entries(obj || {})
        .map(([k, v]) => `${k} = '${v}'`)
        .join(', ')
    return (
      <>
        {isUpdate ? (
          <>
            <p className="flex flex-wrap items-baseline gap-x-3">
              <span className="text-xl font-medium tabular-nums">{fmt(r.rows_matched ?? r.rows_changed ?? 0)}</span>
              <span className="text-muted-foreground">rows matched in {r.table}</span>
            </p>
            <p className="mt-3 tabular-nums">
              <span className="font-medium">{fmt(r.rows_changed ?? 0)} rows changed</span>
              <span className="text-muted-foreground">
                {' · '}
                <span className="font-mono text-[13px]">{kv(r.filter)}</span>
                {' → '}
                <span className="font-mono text-[13px]">{kv(r.set)}</span>
              </span>
            </p>
          </>
        ) : (
          <>
            <p className="flex flex-wrap items-baseline gap-x-3">
              <span className="text-xl font-medium tabular-nums">{fmt(r.rows_deleted)}</span>
              <span className="text-muted-foreground">rows deleted from {r.table}</span>
            </p>
            <p className="mt-3 text-muted-foreground tabular-nums">
              {fmt(r.rows_before)} → {fmt(r.rows_after)} rows in {r.table}
            </p>
          </>
        )}
        {(() => {
          const others = Object.entries(a.report.tables || {}).filter(
            ([t, d]) => t !== a.report.table && (d.rows_deleted > 0 || d.rows_changed > 0),
          )
          if (!others.length) return null
          return (
            <div className="mt-4">
              <p className="text-sm font-medium">Other tables affected</p>
              <Table className="mt-2">
                <TableHeader>
                  <TableRow>
                    <TableHead className="text-muted-foreground">Table</TableHead>
                    <TableHead className="text-right text-muted-foreground">Deleted</TableHead>
                    <TableHead className="text-right text-muted-foreground">Changed</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {others.map(([t, d]) => (
                    <TableRow key={t}>
                      <TableCell className="font-mono text-[13px]">{t}</TableCell>
                      <TableCell className={`text-right tabular-nums ${d.rows_deleted > 0 ? 'font-medium text-accent' : 'text-muted-foreground'}`}>
                        {fmt(d.rows_deleted)}
                      </TableCell>
                      <TableCell className={`text-right tabular-nums ${d.rows_changed > 0 ? 'font-medium text-accent' : 'text-muted-foreground'}`}>
                        {fmt(d.rows_changed)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )
        })()}
        <div className="mt-4 overflow-x-auto rounded-lg bg-secondary p-4 font-mono text-[13px] leading-relaxed whitespace-pre-wrap text-secondary-foreground break-words">
          {a.sql}
        </div>
      </>
    )
  }

  return (
    <div className="mx-auto max-w-[960px] px-6 py-8 max-sm:px-4">
      <header className="relative border-b border-border pb-6">
        <h1 className="text-[30px] leading-[1.1] font-medium tracking-[-0.03em] max-sm:text-2xl">Greybox</h1>
        <p className="mt-2 max-w-[640px] text-muted-foreground">
          Gateway rehearsals, shown before anything touches the real environment.
        </p>
        <span aria-hidden className="absolute -bottom-px left-0 h-1 w-12 bg-accent" />
      </header>

      {!unlocked && (
        <Card className="mt-4 shadow-none">
          <CardContent>
            <form onSubmit={unlock}>
              <Label htmlFor="approval-key" className="mb-2 block">
                Approval key
              </Label>
              <div className="flex gap-2 max-sm:flex-col">
                <Input
                  id="approval-key"
                  type="password"
                  autoComplete="current-password"
                  placeholder="Enter approval key"
                  value={keyInput}
                  onChange={(e) => setKeyInput(e.target.value)}
                  className="h-10 flex-1 max-sm:min-h-11"
                />
                <Button type="submit" className="h-10 max-sm:min-h-11">
                  Unlock
                </Button>
              </div>
              <p className="mt-3 text-xs leading-relaxed text-muted-foreground">
                Kept only in this page's memory. Never sent to the agent.
              </p>
            </form>
          </CardContent>
        </Card>
      )}

      {error && (
        <Alert variant="destructive" className="mt-4 flex items-center justify-between gap-4">
          <AlertDescription>{error}</AlertDescription>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className="h-10"
            onClick={() => {
              if (key) void load()
              else setError(null)
            }}
          >
            Retry
          </Button>
        </Alert>
      )}

      <section className="mt-8">
        <div className="mb-4 flex items-center justify-between gap-4">
          <h2 className="text-2xl leading-[1.15] font-medium tracking-[-0.02em]">Waiting for approval</h2>
          <Button
            type="button"
            variant="secondary"
            className="h-10 max-sm:min-h-11"
            disabled={loading || busy || !key}
            onClick={() => void load()}
          >
            Refresh
          </Button>
        </div>
        {loading ? (
          <Skeleton className="h-44 w-full rounded-xl" />
        ) : !unlocked ? (
          <p className="py-2 text-muted-foreground">Enter the approval key to load requests.</p>
        ) : pending.length === 0 ? (
          <p className="py-2 text-muted-foreground">Nothing waiting.</p>
        ) : (
          <div className="space-y-4">
            {(() => {
              const groups = new Map()
              for (const a of pending) {
                if (!a.group_id) continue
                if (!groups.has(a.group_id)) groups.set(a.group_id, [])
                groups.get(a.group_id).push(a)
              }
              const groupedIds = new Set(
                [...groups.values()].filter((g) => g.length > 1).flat().map((a) => a.id),
              )
              const seenGroups = new Set()
              const card = (a) => {
                const highRisk = a.risk === 'high' || a.report.hidden_damage
                return (
              <Card key={a.id} className="relative h-full overflow-hidden shadow-none">
                <span
                  aria-hidden
                  className={`absolute inset-x-0 top-0 h-1 ${highRisk ? 'bg-accent' : 'bg-neutral-400'}`}
                />
                <CardContent className="pt-6">
                  <div className="mb-3">
                    <Badge variant="secondary" className={highRisk ? 'text-accent' : 'text-muted-foreground'}>
                      {highRisk ? 'High risk' : 'Normal risk'}
                    </Badge>
                  </div>
                  {effectHead(a)}
                  <p className="mt-4">
                    <span className="text-muted-foreground">Agent says: </span>
                    {a.reason}
                  </p>
                  <div className="mt-4 flex flex-wrap gap-2">
                    <Button type="button" className="h-10 max-sm:min-h-11" disabled={busy} onClick={() => void decide(a.id, 'approve')}>
                      Approve
                    </Button>
                    <Button type="button" variant="ghost" className="h-10 max-sm:min-h-11" disabled={busy} onClick={() => void decide(a.id, 'reject')}>
                      Reject
                    </Button>
                  </div>
                </CardContent>
              </Card>
                )
              }
              return pending.flatMap((a) => {
                if (a.group_id && groupedIds.has(a.id)) {
                  if (seenGroups.has(a.group_id)) return []
                  seenGroups.add(a.group_id)
                  return [
                    <div key={a.group_id}>
                      <p className="mb-3 font-medium">Alternatives — approving one removes the other.</p>
                      <div className="grid gap-4 sm:grid-cols-2">
                        {groups.get(a.group_id).map(card)}
                      </div>
                    </div>,
                  ]
                }
                return [card(a)]
              })
            })()}
          </div>
        )}
      </section>

      <section className="mt-8">
        <div className="mb-4 flex items-center justify-between gap-4">
          <h2 className="text-2xl leading-[1.15] font-medium tracking-[-0.02em]">Applied</h2>
        </div>
        {loading ? (
          <Skeleton className="h-44 w-full rounded-xl" />
        ) : !unlocked ? (
          <p className="py-2 text-muted-foreground">Enter the approval key to load requests.</p>
        ) : applied.length === 0 ? (
          <p className="py-2 text-muted-foreground">Nothing applied.</p>
        ) : (
          <div className="space-y-4">
            {applied.map((a) => (
              <Card key={a.id} className="shadow-none">
                <CardContent className="pt-6">
                  {effectHead(a)}
                  <div className="mt-4 flex flex-wrap items-center gap-2">
                    {a.rollbackable ? (
                      <>
                        <Badge variant="secondary" className="text-accent">
                          Latest · rollbackable
                        </Badge>
                        <Button
                          type="button"
                          variant="secondary"
                          className="h-10 max-sm:min-h-11"
                          disabled={busy}
                          onClick={() => void decide(a.id, 'rollback')}
                        >
                          Rollback
                        </Button>
                      </>
                    ) : (
                      <>
                        <Badge variant="secondary">Applied</Badge>
                        <p className="text-muted-foreground">
                          Only the most recent applied request can be rolled back.
                        </p>
                      </>
                    )}
                  </div>
                  <p className="mt-4 border-t border-border pt-3 font-mono text-xs leading-relaxed break-all text-muted-foreground">
                    Request {a.id}
                    {a.restore_point ? ` · Restore point ${a.restore_point}` : ''} ·{' '}
                    {fmt(a.report.rows_before)} rows before
                  </p>
                </CardContent>
              </Card>
            ))}
          </div>
        )}
      </section>
    </div>
  )
}
