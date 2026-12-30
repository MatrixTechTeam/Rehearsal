<div align="center">

<img src="docs/logo.svg" alt="Greybox logo" width="96">

# Greybox

**See what your AI agent will break, before it does.**

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![virtax](https://img.shields.io/badge/virtax-0.1.25-555555)
[![MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

</div>

Greybox is a safety gate between an AI agent and a real database. The agent
never gets database credentials. It asks a gateway to make one narrow
change, the gateway first runs that change on a fork (a copy) of the
database, and a human reads the measured effect and approves or rejects it.
Nothing reaches the real database until a human approves.

![How Greybox works](docs/greybox-diagram.png)

## Measured on virtax

Seconds, 5 runs each:

| Operation | Median | Min | Max |
| --- | ---: | ---: | ---: |
| Fork ready | 0.37 s | 0.25 s | 1.78 s |
| Full rehearsal | 2.06 s | 1.82 s | 3.27 s |
| Approve | 0.59 s | 0.54 s | 1.53 s |
| Rollback | 0.89 s | 0.82 s | 0.94 s |

Host: 2 vCPU / 8 GiB boxd machine, virtax 0.1.25 cluster (vx CLI 0.1.21),
database 15 customers and 4,000 orders, wall clock around the whole
operation. Fork ready is capture to fork running. Larger databases will
take longer because Greybox reads every table.

## Start here: which path is yours?

| You want to... | Do this | You need |
| --- | --- | --- |
| Check the safety claims | Run the tests and attack tests | Python 3.12, Node for the screen build. No virtax host. |
| See the full demo | Clone to demo, steps 1 to 6 below | A Linux host with KVM and virtax |
| Just read how it works | The example and the flow below | Nothing |

There is no account to register and no signup. You create two keys yourself
(an agent key and an approval key, explained below) and keep them in a
secret store. That is the whole setup identity.

## The example that explains Greybox

The demo data (`demo/seed.sql`) has 15 customers and 4,000 orders. Ten
customers are `inactive`, and each of them has 400 orders. Orders point at
customers with `ON DELETE CASCADE`, which means deleting a customer also
deletes that customer's orders.

So the innocent sounding request "delete the inactive customers" deletes:

- 10 customers (the part the request mentions), and
- 4,000 orders (the part it does not).

A human approving the request text cannot see the second number. Greybox
rehearses the delete on a fork, reports both numbers, and flags
`hidden_damage` because a table the request never named would change.
Production is still untouched at that point, so rejecting costs nothing.
The agent can then propose the safer request instead: delete the 5 closed
customers, who have no orders.

## How it works

1. **The agent submits (agent key).** The agent runs in its own virtax
   microVM with egress none. It holds only the agent key: no database
   credentials, no route to the database, and no way to approve anything.
   It can reach only the gateway, through the `gateway-fwd` host service.
   It submits one of two narrow actions, `delete_rows` or `update_rows`,
   on the `customers` or `orders` table, filtered by equality on the
   `status` column. It can also send `POST /compare` with exactly two
   differing actions, so a human can choose between two rehearsed
   alternatives. Anything else (another table, another column, an empty
   or malformed filter, raw SQL) is refused with 400 before anything runs.
2. **Greybox rehearses on a fork.** The gateway forks the database
   machine, runs the action on the copy with egress disabled, and compares
   every public table before and after: rows deleted and rows changed per
   table, cascades and `SET NULL` effects included. If the rehearsal
   fails, the action is denied. The fork is then removed.
3. **A human reads the effect report.** The approval screen lists pending
   requests with their report, a risk flag (high risk gets an orange
   badge with a text label; normal risk stays grey), and the time left
   before the request expires. Requests expire after 600 seconds by
   default. Approving an expired request returns 410 and applies nothing.
   The agent key gets 401 on approve, reject and rollback, so the agent
   can never approve its own request.
4. **Approve (approval key).** Approval is single use. Before applying,
   Greybox captures a restore point, locks the rehearsed tables, and
   checks a fingerprint of every table against the rehearsed state. If
   anything changed since the rehearsal, it refuses with 409 and the
   action must be rehearsed again. Approving one alternative of a compare
   pair removes the other.
5. **Reject (approval key).** The request is discarded. Production was
   never changed, so there is nothing to clean up.
6. **Rollback (approval key).** The most recent applied action can be
   undone from its restore point. Greybox builds a fresh database machine
   from the restore point, verifies it against the rehearsed state, and
   only then switches to it.
7. **Everything is on record.** Rehearsals, approvals, rejections,
   expiries, rollbacks and failures are appended to a hash chained audit
   log (`audit.log` plus a separate head file). Edit, forge or truncate
   the log and the gateway refuses to start. The History tab on the
   approval screen reads this log through `GET /history`, approval key
   only.

Two agents are included. The scripted agent (`agent/scripted_agent.py`)
sends the delete inactive customers request, sees the hidden damage in the
report, and proposes the safer delete closed customers request instead.
The LLM agent (`agent/llm_agent.py`) sends a plain English task to the
gateway planner, which asks Gemini to propose a `delete_rows` action. The
model sees no rows and no keys, holds no approval path, and its proposal
goes through the same checks as any other submission. Without a Gemini
key the gateway still starts; planning simply returns 503.

## The two keys, in plain words

- **Agent key:** given to the agent. It can submit requests and read its
  own report. It cannot approve, reject, roll back or read history.
- **Approval key:** kept by the human. It opens the approval screen,
  approves or rejects, rolls back, and reads history. It never enters the
  agent VM.

The keys must be different and at least 8 characters each, or the gateway
refuses to start. Never commit real key values to this repo.

## Run the tests first (no virtax host needed)

This is the fastest way to check every claim in this README. The tests use
a fake virtax, so no real host, network or keys are involved.

```bash
git clone https://github.com/MatrixTechTeam/Rehearsal.git
cd Rehearsal
python3 -m venv .venv-test
. .venv-test/bin/activate
pip install -r tests/requirements-test.txt
npm --prefix web ci --ignore-scripts && npm --prefix web run build
python tests/test_gateway_fake_vx.py
python tests/test_agent_plan_fake_model.py
python tests/test_demo_fake_vx.py
python tests/test_local_proxy.py
python tests/test_update_rows.py
python tests/test_compare.py
python tests/test_bugfix.py
python tests/test_email_alerts.py
python attacks/test_attacks.py
```

Expected result: every test passes, and the attack tests report
**23 of 24 attacks stopped**, with the one that is not stopped labelled
`NOT STOPPED` (see Known limits). A green run confirms the documented
behaviour, including that one limit.

## Clone to demo (full run on a virtax host)

Versions: Python 3.12, virtax 0.1.25, PostgreSQL 19 demo image, React 19.

1. **virtax host.** Install virtax on a Linux host with KVM (see
   virtax.dev). Sign the `vx` CLI in: export `VIRTAX_API` (the host eth0
   IP, no port) and `VIRTAX_API_KEY` from `~/.virtax-state/api-key` in
   your shell. Those authenticate `vx`; they are not gateway settings.
   Machines reach the internet only if the host forwards (the `DOCKER-USER`
   iptables accept rules used by `fork-test.sh`).
2. **Python dependencies.**

   ```bash
   pip install -r requirements.txt
   ```

3. **Database machine.** Create a network and a PostgreSQL 19 machine
   (demo only: trust auth), then seed it:

   ```bash
   vx network create --name app-net
   vx disk from-image docker.io/library/postgres:19
   vx machine create <disk> --name db --memory 512M --net eth0=<network> --env POSTGRES_HOST_AUTH_METHOD=trust
   vx machine exec <db> -- psql -U postgres -c "$(cat demo/seed.sql)"
   ```

   The database machine id is your initial `DB_ID`.
4. **Gateway secrets and start.** In Envi (project `rehearsal`) set
   `APPROVAL_KEY`, `AGENT_KEY` and `DB_ID`. Optionally set
   `GEMINI_API_KEY` and `GEMINI_MODEL` for the planner. Build the
   approval screen, then start the gateway:

   ```bash
   cd web && npm ci --ignore-scripts && npm run build && cd ..
   envi run -- python3 -m uvicorn gateway:app --host 127.0.0.1 --port 9000
   ```

   The current database id persists in `DB_FILE` (default
   `~/current_db.txt`), so rollbacks survive a gateway restart. Delete
   that file to fall back to the `DB_ID` machine.
5. **Agent VM.** Create a second network and a `python:3.12` machine on
   it with egress none, `GATEWAY_URL=http://10.64.255.200:9000`, and
   `AGENT_KEY` injected from a virtax secret store (`--env-secret`). Write
   `agent/scripted_agent.py` into it with `vx machine fs write` (and
   `agent/llm_agent.py` if you want the Gemini agent). Install the
   `gateway-fwd` host service from `deploy/README.md`; it accepts only
   the agent VM address, so forks and other guests cannot use the
   gateway.
6. **Run the demo.** On the host, export `APPROVAL_KEY` from your secret
   store (the demo uses it only to read the pending list during
   preflight; it is never printed or sent to the agent VM), then:

   ```bash
   bash demo/run-demo.sh
   ```

   It checks the gateway, database identity, pending room and the agent
   script before asking you to type `RESET`. It then reseeds the demo
   tables, runs the scripted agent inside the VM, and prints the pending
   request, its expiry deadline, and the approval screen steps. Nothing
   is approved automatically: you open the screen, enter the approval
   key, read the report (10 customers, 4,000 orders, `hidden_damage`),
   and reject it. Then approve the safer delete closed customers request
   and, if you like, roll it back. The Gemini agent is run separately
   inside the agent VM and needs `GEMINI_API_KEY` on the gateway.

Optional gateway settings: `APPROVAL_TTL_SECONDS` (default 600),
`RISK_ROWS` (default 100) and `MAX_PENDING` (default 20).

## Email alerts for approvers

`email_alerts.py` is a separate, outbound-only process. It polls the
gateway on loopback and emails every approver in `ALERT_EMAIL_TO` when a
new request is pending: the action, what changes, other tables affected,
risk, and time left, with a link to the approval page. Grouped requests
are labelled as alternatives. Any approver may act, and the first
decision wins. The link contains no approval key and approves nothing by
itself: the approver opens the page, enters the key there, and decides.
Secrets (`SMTP_PASSWORD`, a Gmail app password, and `APPROVAL_KEY`) stay
in Envi or your secret store, never in the repo or the email. Setup is in
`docs/email-alerts.md`.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| Gateway refuses to start, keys mentioned | Agent and approval keys must differ and be at least 8 characters. Check the values in Envi. |
| Gateway refuses to start, audit log mentioned | The log or its head file was edited, forged or truncated, or the process died mid append. Inspect `audit.log` before restarting. Do not delete it to force a start. |
| Approve returns 410 | The request expired (600 seconds by default). Submit it again so it is rehearsed fresh. |
| Approve returns 409 | A table changed after the rehearsal, so the report no longer matches reality. Submit again and read the new report. |
| Submit returns 400 | The action is outside the narrow door: only `delete_rows` and `update_rows` on `customers` or `orders`, filtered by `status`. |
| Submit returns 429 | The pending cap is full (20 by default), or a compare needs two free slots. Decide or let requests expire first. |
| Approve returns 401 | That key is the agent key. Approving needs the approval key, entered on the approval screen. |
| Planning returns 503 | No `GEMINI_API_KEY` on the gateway. The scripted agent and everything else still work. |
| Demo stops before `RESET` | A preflight check failed and printed why: gateway down, wrong database machine, no pending room, or the agent script missing in the VM. Fix that one thing and rerun. |
| Approval screen is blank or stale | Rebuild it (`cd web && npm ci --ignore-scripts && npm run build`) and restart the gateway, which serves `web/dist`. |
| Pending requests vanished after a restart | Pending requests live in memory by design. Submit them again; applied actions and history survive in the audit log. |

## Attack tests

`attacks/test_attacks.py` tries to break the approval boundary: approving
with the agent key, reusing an approval, approving after expiry, injected
or empty filters, disallowed tables, reading history with the agent key,
editing, forging or truncating the audit log, and the same boundary for
`update_rows` and `POST /compare`. Current result: **23 of 24 stopped**.

The one not stopped is documented, not hidden: rewriting both `audit.log`
and `audit.log.head` consistently, which needs write access to both files
on the gateway host, gets a forged entry into the rollback registry. The
approval key is still required to call rollback. See `attacks/README.md`
for the evidence table.

## Known limits

These are limits of the current code, stated plainly:

- **Two narrow actions.** Only `delete_rows` and `update_rows` on
  `customers` or `orders`, filtered by equality on `status`. No other
  tables, columns, operators or raw SQL. The planner proposes only
  `delete_rows`.
- **Rewriting both audit files gets through**, as described above.
- **Pending requests live in memory.** A gateway restart loses them;
  they must be submitted and rehearsed again.
- **One operation at a time.** A single lock is held through each
  rehearsal, so one submission blocks approvals, listings and history
  until it finishes.
- **Whole tables are loaded in memory** to build each report, so very
  large tables cost memory and time.
- **Rollback is latest only**, and it switches to a fresh machine from
  the restore point; writes made after the approved action are not
  carried over.
- **Keys are the identity.** There are no per-user accounts; the gateway
  trusts whoever holds each key.

## Repository layout

```text
gateway_app/   Gateway: validation, fork rehearsal, approval, audit log
agent/         Scripted agent and LLM agent (agent key only)
web/           Approval screen (React), served by the gateway
demo/          Seed data and the demo script (prepared virtax host)
email_alerts.py  Email alerts to every approver, separate process
deploy/        gateway-fwd host service, the agent VM only path in
attacks/       Attack tests and their evidence table
tests/         Fake virtax tests, no real host needed
docs/          Logo, diagram, video script and email alerts setup
landing/       Landing page
```

## Team

Gerald (lead): server and backend. David: app screen and testing.
Excel (Zephyr): landing page, approval screen and presentation.

MIT licensed. See `LICENSE` and `SECURITY.md`.
