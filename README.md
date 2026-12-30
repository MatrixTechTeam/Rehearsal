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

An agent with database access can do damage that looks small in the request alone. Greybox stands between the agent and the real database: the agent never gets database credentials, and nothing reaches the real database until a human approves it.

The demo data has 15 customers and 4,000 orders. Ten customers are `inactive`, each with 400 orders linked by a cascade delete. So "delete the inactive customers" sounds like housekeeping — and would also delete 4,000 orders the request never mentions.

Greybox runs that delete on a fork of the running database, reports every table that would change, and waits. Rejecting costs nothing, because production was never touched. A safer request — delete the 5 closed customers, who have no orders — can then be approved instead.

![Approval screen: pending requests with risk, expiry and effect reports](docs/approval.png)

## The flow

1. **Ask.** The agent submits one narrow action with the agent key. It cannot approve anything.
2. **Fork.** The gateway copies the running database and runs the action on the copy, with egress off.
3. **Report.** A human sees rows deleted and changed in every table, hidden damage flagged, and the risk and time left.
4. **Approve or reject.** Only the approval key can decide. Approval is single-use and checks nothing changed since the rehearsal.
5. **Roll back.** The most recent applied action can be undone from the restore point taken at approval.

## Why it needs virtax

A virtex point captures a running machine — memory, CPU and disks — at one instant, and a fork starts from that point. So the rehearsal runs against the live database exactly as it is, cascades included, not against a file copy replayed later. Separate networks and per-network egress rules keep the agent, the database and each fork apart, and the `gateway-fwd` host service is the only path from the agent VM to the gateway.

## How it works

```text
agent VM ── agent key ──▶ gateway ── vx ──▶ virtex
                           │  fork · rehearse · report
human ── approval key ──▶  approval screen
                           │  approve only
                           ▼
                      real database
```

| Folder | What is in it |
| --- | --- |
| `gateway_app/` | Gateway: validation, fork rehearsal, approval, audit log |
| `agent/` | Scripted agent and LLM agent (agent key only) |
| `web/` | Approval screen (React), served by the gateway |
| `demo/` | Seed data, the demo script and the local proxy (prepared virtex host) |
| `email_alerts.py` | Email alerts to every approver, separate process |
| `deploy/` | `gateway-fwd` host service — the agent VM's only path in |
| `attacks/` | Attack tests and their evidence table |
| `tests/` | Fake virtex tests, no real host needed |
| `docs/` | Logo, diagram, approval screenshot, setup, video script, email alerts |
| `landing/` | Landing page |

## What is new

Built during the hackathon, in this repo:

- **All-table rehearsal reports** — rows deleted and changed in every public table, including cascades and `SET NULL`, with a `hidden_damage` flag when a table the request never named would change.
- **Hardened forks** — before any action runs on a fork: a fresh random password is required for network connections, copied sessions are ended, and egress is off. The real database is never modified by a rehearsal.
- **Approval bound to the rehearsal** — single-use approval, every table locked and fingerprinted again before applying, a 10-minute expiry, and a cap on pending requests.
- **A verified audit log** — hash-chained, checked at startup and before actions and history are served, with a separate head file so tail deletion shows.
- **Compare and update** — two alternatives rehearsed side by side (`POST /compare`), and `update_rows` actions reported by rows matched and changed, not wording.
- **Agents that can only propose** — a scripted agent and a Gemini-backed planner (the model proposes `delete_rows` only; the gateway validates and rehearses it like any submission). Both hold only the agent key.
- **Email alerts, self-hosted** — a separate outbound-only process that emails every approver per new request. See [`docs/setup.md`](docs/setup.md) and [`docs/email-alerts.md`](docs/email-alerts.md).

## Numbers

Seconds, 5 runs each, wall clock around the whole operation:

| Operation | Median | Min | Max |
| --- | ---: | ---: | ---: |
| Fork ready | 0.37 s | 0.25 s | 1.78 s |
| Full rehearsal | 2.06 s | 1.82 s | 3.27 s |
| Approve | 0.59 s | 0.54 s | 1.53 s |
| Rollback | 0.89 s | 0.82 s | 0.94 s |

Host: 2 vCPU / 8 GiB boxd machine, virtax 0.1.25 cluster (vx CLI 0.1.21),
database 15 customers and 4,000 orders. Fork ready is capture to fork
running. Larger databases will take longer because Greybox reads every
table.

## Try it without a server

No account, no signup: you create two keys yourself (an agent key and an
approval key) and keep them in a secret store. The tests below use a fake
virtex, so no real host, network or keys are involved:

```bash
git clone https://github.com/MatrixTechTeam/Rehearsal.git
cd Rehearsal
python3 -m venv .venv-test
. .venv-test/bin/activate           # Windows: .venv-test\Scripts\activate
pip install -r tests/requirements-test.txt
npm --prefix web ci --ignore-scripts && npm --prefix web run build
python tests/test_gateway_fake_vx.py
python tests/test_agent_plan_fake_model.py
python tests/test_update_rows.py
python tests/test_compare.py
python tests/test_bugfix.py
python tests/test_email_alerts.py
python tests/test_demo_fake_vx.py
python tests/test_local_proxy.py
python attacks/test_attacks.py
```

Expected result: every test passes, and the attack tests report
**23 of 24 attacks stopped**, with the one that is not stopped labelled
`NOT STOPPED` (see below). A green run confirms the documented behavior,
including that one limit. On Windows, run the demo, bugfix and email
suites under WSL/Linux — they fail there for Windows-only reasons
(shell and home-directory handling), not because the code differs.

## Run it on a real server

Short version; full setup, email alerts and troubleshooting are in
[`docs/setup.md`](docs/setup.md).

1. Install virtex on a Linux host with KVM; export `VIRTAX_API` and
   `VIRTAX_API_KEY` (from `~/.virtax-state/api-key`) for the `vx` CLI.
2. `pip install -r requirements.txt`
3. Create a PostgreSQL 19 database machine and seed it:
   `vx machine exec <db> -- psql -U postgres -c "$(cat demo/seed.sql)"`
   — its machine id becomes `DB_ID`.
4. Put `APPROVAL_KEY`, `AGENT_KEY` and `DB_ID` in Envi (project
   `rehearsal`), build the screen (`cd web && npm ci --ignore-scripts
   && npm run build`), then start the gateway:
   `envi run -- python3 -m uvicorn gateway:app --host 127.0.0.1 --port 9000`
   The current database id persists in `DB_FILE` (`~/current_db.txt`).
5. Create the agent VM on its own network (egress none, `AGENT_KEY` from
   a virtex secret store, `GATEWAY_URL=http://10.64.255.200:9000`) and
   install the `gateway-fwd` host service from `deploy/README.md`.
6. On the host, `bash demo/run-demo.sh` reseeds the fake data (after you
   type `RESET`) and runs the scripted agent inside the VM. You approve
   or reject on the screen; nothing is approved automatically.

## What does not work yet

- **Two narrow actions.** Only `delete_rows` and `update_rows` on
  `customers` or `orders`, filtered by equality on `status`. No other
  tables, columns, operators or raw SQL. The planner proposes only
  `delete_rows`.
- **Rewriting both audit files gets through.** Startup verification
  detects edits, forgeries and deletions in `audit.log` alone, including
  deleting lines from the end, because the latest hash must match
  `audit.log.head`. But someone who can rewrite both files consistently,
  recomputing the chain and the head, can still get through: the attack
  tests show a forged `applied` entry then joins the rollback registry.
  No API route edits either file; this needs file access to both on the
  gateway host. The approval key is still required to call rollback.
- **Pending requests live in memory** and expire after
  `APPROVAL_TTL_SECONDS` (default 600). A gateway restart loses them;
  they must be submitted and rehearsed again. Applied requests are
  rebuilt from the verified `audit.log`, subject to the both-files
  limit above.
- **One operation at a time.** A single lock is held through each
  rehearsal, so one submission blocks approvals, listings and history
  until it finishes.
- **Whole tables are loaded in memory** to build each report, so very
  large tables cost memory and time.
- **Rollback is latest only**, and it switches to a fresh machine from
  the restore point; writes made after the approved action are not
  carried over.
- **Keys are the identity.** There are no per-user accounts; the gateway
  trusts whoever holds each key. Planning calls are rate limited
  (10/minute); submissions and key attempts are not, beyond the pending
  cap (`MAX_PENDING`, default 20).

---

Gerald (lead): server and backend. David: app screen and testing.
Excel (Zephyr): landing page, approval screen and presentation.

MIT licensed. See `LICENSE` and `SECURITY.md`.
