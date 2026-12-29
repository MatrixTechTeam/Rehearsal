<div align="center">

<img src="docs/logo.svg" alt="Greybox logo" width="96">

# Greybox

See what your AI agent will break, before it does

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![virtax](https://img.shields.io/badge/virtax-0.1.25-555555)
![Gemini](https://img.shields.io/badge/Gemini-8E75B2?logo=googlegemini&logoColor=white)
[![MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

</div>

Greybox is our entry for the virtax holiday hackathon. An AI agent works
inside a virtax microVM. Before a risky action reaches the real environment,
a gateway runs it on a fork, reports what changed (for example, rows deleted)
and waits for a human to approve or reject it.

Status: in development. The gateway, approval screen, a scripted agent and
an LLM agent are in this repo. `agent/scripted_agent.py` runs inside its own
virtax VM, holds only the agent key, and submits the
delete-inactive-customers request described below. `agent/llm_agent.py`
sends a plain English task to the gateway planner (`POST /agent/plan`,
agent key only), which asks Gemini for a proposed `delete_rows` action and
runs nothing; the agent then submits the proposal through the same
`POST /actions` checks. The gateway still starts without a Gemini key, in
which case planning returns 503.

Team MatrixTechTeam: Gerald (lead), David, Excel.

## The problem

An agent with database access can do damage that looks small from the
request alone. "Delete the inactive customers" sounds like housekeeping.
What the request does not say is what else goes with them: foreign keys,
cascades and `SET NULL` updates in other tables. By the time a human sees
the result, the rows are already gone from the real database.

Greybox puts a rehearsal between the agent and the real environment. The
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

The LLM agent (`agent/llm_agent.py`, stdlib only) holds only the agent key
too and has no approve or rollback path. The model sees only the task and
the allowed tables, columns and status values: no rows and no keys. Its
proposal is validated with the same checks as `POST /actions`, and if the
rehearsal report shows hidden damage the agent gives the model the report
counts once and submits the safer proposal instead. Planning is rate
limited, and the Gemini key is sent in a header, never in a URL or log.

The scripted agent runs inside its own virtax machine on its own network
(`agent-net`,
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
   key. The supported actions are `delete_rows` and `update_rows`, on the
   `orders` or `customers` table, filtered by equality on the `status`
   column. `update_rows` sets `status` to one allowlisted value on the
   matched rows (for example `{"action": "update_rows", "table":
   "customers", "filter": {"status": "inactive"}, "set": {"status":
   "closed"}}`); its filter and set values must be allowlisted for that
   table, and a no-op update is refused. Anything else (another table,
   another column, an empty or malformed filter, raw SQL) is refused with
   400 before anything runs. The model planner still proposes only
   `delete_rows`. The agent can instead send `POST /compare` with exactly
   two differing actions: each is rehearsed on its own fork, and both are
   left pending under one shared `group_id` (returned by `GET /actions`;
   ungrouped requests have `group_id: null`) for a human to choose
   between. If validation or either rehearsal fails, neither request is
   kept. A compare counts as two against the pending cap and is refused
   with 429 before any fork if fewer than two slots remain.
2. **Rehearse on a fork.** The gateway captures the database machine, copies
   the disk, starts a fork on its own network with egress disabled, runs the
   action there, and compares every public table before and after: rows
   deleted and rows changed per table, including cascades and, for an
   update, side effects in other tables. If rehearsal
   fails, the action is denied. The fork is then removed.
3. **Wait for a human.** The request sits pending with its report. Pending
   approvals expire after `APPROVAL_TTL_SECONDS` (default 600): approving
   an expired request is refused with 410 and applies nothing, and the
   expiry is written to the audit log. `GET /actions` (approval key only)
   lists each pending request with `expires_in` (seconds left) and `risk`
   (`high` if there is hidden damage, or any table loses at least
   `RISK_ROWS` rows, default 100, or at least half its rows; otherwise
   `normal`). The approval screen (the React app in `web/`, served by the
   gateway) lists pending requests once the approval key is entered. The
   agent key cannot approve, reject or roll back; the gateway refuses it
   with 401. Pending requests are capped at `MAX_PENDING` (default 20);
   submissions beyond the cap are refused with 429 before any fork is
   created.
4. **Approve (approval key).** Approval is single use: the pending request
   is consumed whether the apply succeeds or fails, so it cannot be approved
   twice. Before applying, the gateway captures a restore point, locks every
   rehearsed table, and checks a fingerprint (row count plus a hash of the
   rows) of every table against the rehearsed state. If any table changed
   since rehearsal, the apply is refused with 409 and nothing is deleted;
   the action must be rehearsed again. Approving one alternative of a
   compare group removes the other (logged as `superseded`); it cannot
   then be approved or rejected. A failed approval (stale 409 or expired
   410) does not remove the sibling.
5. **Reject (approval key).** The pending request is discarded. Nothing was
   ever applied, so the real database is untouched. Rejecting one
   alternative of a compare group leaves the other pending.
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
   verified log. `GET /history` (approval key only) serves rehearsed,
   approved, rejected, expired and rolled back events from the verified
   log, newest first, with no keys or row data; a tampered log is refused
   rather than served. Every append re-verifies the chain and head before
   writing, so a forged entry cannot be laundered by the next ordinary
   event. See the known limits below.

## From clone to demo

Versions: Python 3.12, virtax 0.1.25, PostgreSQL 19 (demo image), React 19;
gateway Python dependency ranges are in `requirements.txt`.

1. **virtax host.** Install virtax on a Linux host with KVM (see
   virtax.dev). You need the `vx` CLI signed in: export for your shell
   `VIRTAX_API` (the host's eth0 IP, no port) and `VIRTAX_API_KEY` from
   `~/.virtax-state/api-key` — those authenticate `vx`, they are not
   gateway settings. Machines reach the internet only if the host forwards
   (the `DOCKER-USER` iptables accept rules used by `fork-test.sh`).
2. **Python deps.** `pip install -r requirements.txt`.
3. **Database machine.** Create a network and a PostgreSQL 19 machine
   (demo only: trust auth), then seed it:
   `vx network create --name app-net`, `vx disk from-image
   docker.io/library/postgres:19`, `vx machine create <disk> --name db
   --memory 512M --net eth0=<network> --env
   POSTGRES_HOST_AUTH_METHOD=trust`, and
   `vx machine exec <db> -- psql -U postgres -c "$(cat demo/seed.sql)"`.
   Its machine id is the initial `DB_ID`.
4. **Gateway secrets.** In Envi (project `rehearsal`) set `APPROVAL_KEY`,
   `AGENT_KEY`, `DB_ID` (and optionally `GEMINI_API_KEY`/`GEMINI_MODEL`).
   Build the screen (`cd web && npm ci && npm run build`), then start
   the gateway with `envi run` as under "How to run it" below. The current
   database id persists in `DB_FILE` (default `~/current_db.txt`; see
   "How to run it" for how relative paths resolve).
5. **Agent VM.** Create a second network and a `python:3.12` machine on it
   with egress none, `GATEWAY_URL=http://10.64.255.200:9000` and
   `AGENT_KEY` injected from a virtax secret store (`--env-secret`);
   write `agent/scripted_agent.py` (and `agent/llm_agent.py` if you want
   the Gemini agent) into it with `vx machine fs write`.
   The gateway is reachable from there only via the `gateway-fwd` host
   service — see `deploy/README.md` to install it (allowlist = the agent
   VM's address).
6. **Demo.** On the host, export `APPROVAL_KEY` from your secret store
   (preflight uses it only to read the pending list; it is never printed
   or sent to the agent VM), then `bash demo/run-demo.sh`. It checks the
   gateway, database identity, pending-cap room and the agent script
   before asking you to type `RESET`, reseeds the fake tables, runs the
   scripted agent inside the VM, and prints the pending ids, their expiry
   deadline and the approval-screen steps (SSH tunnel plus
   `demo/local-proxy.py`). Nothing is approved automatically. This
   one-command demo is scripted only; the Gemini agent
   (`agent/llm_agent.py`) is run separately inside the agent VM and
   needs `GEMINI_API_KEY` set on the gateway.

## How to run it

Build the approval screen (React app in `web/`, served by the gateway from
`web/dist`):

```bash
cd web && npm ci && npm run build
```

The gateway itself needs `DB_ID`, `APPROVAL_KEY` and `AGENT_KEY` in its
environment. Optional: `GEMINI_API_KEY` and `GEMINI_MODEL` (default
`gemini-2.5-flash`) for the planner, `APPROVAL_TTL_SECONDS` (default 600),
`RISK_ROWS` (default 100) and `MAX_PENDING` (default 20). `DB_FILE`
holds the current database machine id: it is written at startup and
whenever a rollback switches databases, and an existing `DB_FILE` wins
over `DB_ID` on restart so rollbacks survive; delete it to fall back
to the `DB_ID` machine. `DB_FILE` resolves independently of the folder
the gateway starts from: an absolute path (or `~/...`) is used as
given, and a relative path is anchored at the home directory, so the
default is `~/current_db.txt`. If no home file exists but the same
relative path exists in the repo root (the old start-from-repo-root
location), that file is used instead; a new relative file is created
under the home directory. `demo/run-demo.sh` applies exactly the same
resolution, so the demo and the gateway always agree on the file. The agent and approval
keys must differ and be at least 8 characters, or the gateway refuses to
start. On the virtax host, secrets come from Envi (`envi run`, project
`rehearsal`). `VIRTAX_API`/`VIRTAX_API_KEY` are not gateway settings —
they authenticate the `vx` CLI subprocess the gateway drives, so export
them for `vx` in the shell that starts the gateway (the virtax key stays
in `~/.virtax-state/api-key`). Do not put real key values in this repo
or in shell history you share.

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
npm --prefix web ci && npm --prefix web run build
python tests/test_gateway_fake_vx.py
python tests/test_agent_plan_fake_model.py
python tests/test_demo_fake_vx.py
python tests/test_local_proxy.py
python tests/test_update_rows.py
python tests/test_compare.py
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

- **Agents cannot approve.** The scripted agent sends fixed requests; the
  LLM agent's model only proposes a `delete_rows` action through the
  gateway planner. Both hold only the agent key (injected into the VM from
  a virtax secret store) and cannot approve: approve/reject/rollback with
  the agent key return 401. The gateway still trusts whoever holds each
  key, there are no per-user accounts, and no rate limiting on submissions
  or key attempts (planning calls are rate limited to 10/minute, and
  pending approvals are capped at `MAX_PENDING`, default 20).
- **Two narrow actions.** Only `delete_rows` and `update_rows` on `orders`
  or `customers`, filtered by equality on `status`. Delete filter values
  are 1 to 50 letters, digits, spaces, underscores or hyphens; update
  filter and set values must be allowlisted for the table, and `status` is
  the only settable column. No other tables, columns, operators or action
  types, and no raw SQL. That narrowness is what makes the injection and
  disallowed-table attacks fail, and it also limits what the gateway can
  rehearse. The model planner still proposes only `delete_rows`, and the
  approval screen was built for delete reports, so an update's report is
  shown as returned by the gateway rather than specially rendered, and
  compare groups are not specially rendered either.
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
  both-files limit above. Pending requests expire after
  `APPROVAL_TTL_SECONDS` (default 600); an expired approval applies
  nothing and must be rehearsed again.
- **One operation at a time.** A single global lock is held through the
  whole rehearsal (capture, fork, hardening), so one submission blocks
  approvals, listings and history until its rehearsal finishes. The
  pending cap (`MAX_PENDING`, default 20) bounds how many requests can
  wait, not how long the lock is held.
- **Whole tables are loaded in memory.** Every rehearsal reads every
  row of every public table into gateway memory to build the damage
  report, so memory use and latency scale with the total database
  size, not with the size of the change. A large table can exhaust
  gateway memory mid-rehearsal.
- **Rollback is latest only.** Only the most recent applied request can be
  rolled back, and one rollback clears the older entries. Rollback switches
  to a new database machine built from the restore point; anything written
  to the current database after the approved action is not carried over.
- **Approval applies to the rehearsed state.** If any rehearsed table
  changed since rehearsal, approval is refused and the action must be
  rehearsed again. The fingerprint check is a row count plus an MD5-based
  hash of the rows, computed in SQL; it detects change, it is not a
  signature.
- **Attack results.** The attack tests currently show 23 of 24 attacks
  stopped: approving with the agent key, reusing an approval, approving
  after expiry, reading history with the agent key or from a tampered
  audit log, laundering a forged entry through a normal event, an empty
  filter, an injected filter, a disallowed table, and editing, forging or
  truncating `audit.log` alone, and the same boundary for `update_rows`
  (injection, mass update, agent-key approval, reuse, expiry, tampered
  log), and the same boundary for `POST /compare` (approval-key submit,
  injected or invalid second alternative, approving a superseded sibling,
  over-cap compare, tampered log). The 1 not stopped is rewriting both
  `audit.log` and `audit.log.head` consistently. See `attacks/README.md`
  for the evidence.
