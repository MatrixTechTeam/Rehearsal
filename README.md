# Rehearsal

Rehearsal is our entry for the virtax holiday hackathon. An AI agent works
inside a virtax microVM. Before a risky action reaches the real environment,
a gateway runs it on a fork, reports what changed (for example, rows deleted)
and waits for a human to approve or reject it.

Status: in development. The gateway, approval screen and a scripted agent
are in this repo. The agent has no AI model yet: `agent/scripted_agent.py`
runs inside its own virtax VM, holds only the agent key, and submits the
delete-inactive-customers request described below.

Team MatrixTechTeam: Gerald (lead), David, Excel.

## The problem

An agent with database access can do damage that looks small from the
request alone. "Delete the inactive customers" sounds like housekeeping.
What the request does not say is what else goes with them: foreign keys,
cascades and `SET NULL` updates in other tables. By the time a human sees
the result, the rows are already gone from the real database.

Rehearsal puts a rehearsal between the agent and the real environment. The
action runs first on a forked copy, a human sees the full effect, and only
an approved action is applied for real.

## The hidden damage example

The demo data (`demo/seed.sql`) has 15 customers and 4,000 orders. Ten
customers are `inactive`, and each of them has 400 orders. Orders reference
customers with `ON DELETE CASCADE`.

So "delete customers where status is inactive" deletes:

- 10 customers (the part the request mentions), and
- 4,000 orders (the part it does not).

The gateway rehearses that delete on a fork and reports both numbers,
flagging `hidden_damage` because a table other than the named one changed.
The fake-vx tests assert exactly this: 10 customers deleted, 4,000 orders
deleted, `hidden_damage` true, and rejecting the request leaves the real
database unchanged. The same reporting counts `SET NULL` effects as rows
changed rather than deleted (also covered by the tests).

## The agent

`agent/scripted_agent.py` (stdlib only) sends "delete inactive customers"
to the gateway with the agent key, prints the report, and if the report
shows hidden damage to other tables, sends the safer delete-closed-customers
request instead. It never approves anything: it holds no approval key and
the gateway answers approve/reject/rollback calls made with the agent key
with 401.

It runs inside its own virtax machine on its own network (`agent-net`,
egress none), separate from the database network. From there it can reach
only the gateway, through the `gateway-fwd` host service
(`10.64.255.200:9000`, see `deploy/`): the forwarder accepts only the agent
VM's address, so even a fork of the agent machine with egress none gets its
connection closed and cannot use the gateway. The database, the internet,
the virtax control API and port 22 on the service address are all
unreachable from the agent VM in tests. The agent key reaches the VM from a
virtax secret store; the approval key, the virtax API key and Envi
credentials never enter it.

## How it works

1. **Submit (agent key).** The agent sends `POST /actions` with the agent
   key. The only supported action is `delete_rows`, on the `orders` or
   `customers` table, filtered by equality on the `status` column. Anything
   else (another table, another column, an empty or malformed filter) is
   refused with 400 before anything runs.
2. **Rehearse on a fork.** The gateway captures the database machine, copies
   the disk, starts a fork on its own network with egress disabled, runs the
   delete there, and compares every public table before and after: rows
   deleted and rows changed per table, including cascades. If rehearsal
   fails, the action is denied. The fork is then removed.
3. **Wait for a human.** The request sits pending with its report. The
   approval screen (the React app in `web/`, served by the gateway) lists
   pending requests once the approval key is entered. The agent key cannot
   approve, reject or roll back; the gateway refuses it with 401.
4. **Approve (approval key).** Approval is single use: the pending request
   is consumed whether the apply succeeds or fails, so it cannot be approved
   twice. Before applying, the gateway captures a restore point, locks every
   rehearsed table, and checks a fingerprint (row count plus a hash of the
   rows) of every table against the rehearsed state. If any table changed
   since rehearsal, the apply is refused with 409 and nothing is deleted;
   the action must be rehearsed again.
5. **Reject (approval key).** The pending request is discarded. Nothing was
   ever applied, so the real database is untouched.
6. **Rollback (approval key).** Only the most recent applied request can be
   rolled back. The gateway builds a fresh database machine from the
   restore point taken at approval time, verifies every table's row count
   and fingerprint against the rehearsed state, and only then switches to
   it. The old machine is stopped, not deleted. One rollback clears the
   older rollback entries too.
7. **Audit log.** Rehearsals, approvals, rejections, rollbacks and failures
   are appended to `audit.log` as hash-chained JSON lines, and the latest
   hash is kept in a separate file, `audit.log.head`. At startup the whole
   chain is verified and the latest hash is checked against the head file
   before anything in the log is trusted; if an entry was edited, forged
   or removed, including lines deleted from the end, the gateway refuses
   to start with a clear message. An existing valid log written before the
   head file existed still loads, and the head file is backfilled after
   verification. On restart, the rollback registry is rebuilt from the
   verified log. See the known limits below.

## How to run it

Build the approval screen (React app in `web/`, served by the gateway from
`web/dist`):

```bash
cd web && npm install && npm run build
```

The gateway needs `DB_ID`, `APPROVAL_KEY`, `AGENT_KEY`, `VIRTAX_API` and
`VIRTAX_API_KEY` in its environment. The agent and approval keys must differ
and be at least 8 characters, or the gateway refuses to start. On the virtax
host, secrets come from Envi (`envi run`, project `rehearsal`) and the virtax
key stays in `~/.virtax-state/api-key`. Do not put real key values in this
repo or in shell history you share.

```bash
envi run -- python3 -m uvicorn gateway:app --host 127.0.0.1 --port 9000
```

The agent VM reaches this gateway only through the `gateway-fwd` host
service (`deploy/README.md`); forks and other guests cannot use it.

The gateway also needs the `vx` CLI available, since it drives virtax
machines through it. `fork-test.sh` is a standalone check of fork isolation
that runs on the virtax host; it is not part of the gateway.

### Tests

Fake-vx gateway tests (no real virtax needed; the screen checks run only if
`web/dist` is built):

```bash
python3 -m venv .venv-test
. .venv-test/bin/activate           # Windows: .venv-test\Scripts\activate
pip install -r tests/requirements-test.txt
npm --prefix web install && npm --prefix web run build
python tests/test_gateway_fake_vx.py
```

Attack tests, which try to break the approval boundary and report what the
gateway stops and what it does not (see `attacks/README.md`):

```bash
python attacks/test_attacks.py
```

## Known limits

These are limits of the current code, not a roadmap. Claims here are limited
to what the code and the fake-vx tests show; behaviour on a real virtax host
is not covered by those tests.

- **The agent is scripted, not a model.** `agent/scripted_agent.py` sends
  fixed requests; there is no AI model yet. It holds only the agent key
  (injected into its VM from a virtax secret store) and cannot approve:
  approve/reject/rollback with the agent key return 401. The gateway still
  trusts whoever holds each key, there are no per-user accounts, and no
  rate limiting on submissions or key attempts.
- **One narrow action.** Only `delete_rows` on `orders` or `customers`,
  filtered by equality on `status` with a short alphanumeric value. No other
  tables, columns, operators or action types. That narrowness is what makes
  the injection and disallowed-table attacks fail, and it also limits what
  the gateway can rehearse.
- **Rewriting both audit files gets through.** Startup verification detects
  edits, forgeries and deletions in `audit.log` alone, including deleting
  lines from the end, because the latest hash must match `audit.log.head`.
  But someone who can rewrite both `audit.log` and `audit.log.head`
  consistently, recomputing the chain and the head, can still get through:
  the attack tests show a forged `applied` entry then joins the rollback
  registry. No API route edits either file; this needs file access to
  both on the gateway host. The approval key is still required to call
  rollback. One operational consequence of failing closed: if the process
  dies after appending to `audit.log` but before updating the head file,
  the next startup refuses to start, because a lagging head is
  indistinguishable from a forged appended entry. An operator must inspect
  the log before restarting.
- **Pending requests live in memory.** A gateway restart loses requests
  waiting for approval (they must be submitted and rehearsed again). Applied
  requests are rebuilt from the verified `audit.log`, subject to the
  both-files limit above. Pending requests do not expire.
- **Rollback is latest only.** Only the most recent applied request can be
  rolled back, and one rollback clears the older entries. Rollback switches
  to a new database machine built from the restore point; anything written
  to the current database after the approved delete is not carried over.
- **Approval applies to the rehearsed state.** If any rehearsed table
  changed since rehearsal, approval is refused and the action must be
  rehearsed again. The fingerprint check is a row count plus an MD5-based
  hash of the rows, computed in SQL; it detects change, it is not a
  signature.
- **Attack results.** The attack tests currently show 9 of 10 attacks
  stopped: approving with the agent key, reusing an approval, an empty
  filter, an injected filter, a disallowed table, and editing, forging or
  truncating `audit.log` alone. The 1 not stopped is rewriting both
  `audit.log` and `audit.log.head` consistently. See `attacks/README.md`
  for the evidence.
