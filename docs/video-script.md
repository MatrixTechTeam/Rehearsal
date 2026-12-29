# Greybox demo script (under 3 minutes)

Total running time: about 2 minutes 45 seconds. Spoken lines are in quotes.
Everything shown is current gateway behaviour on the demo data
(`demo/seed.sql`: 15 customers, 4,000 orders). The agent exists and works:
a scripted agent inside its own VM submits the request with the agent key.
An LLM agent also exists (`agent/llm_agent.py`), but this demo uses the
scripted agent: do not claim a model did it.

Before recording: gateway running with the approval screen built, demo data
loaded, approval key ready to paste (never show the key value on screen),
and the scripted agent ready to run inside its VM (agent key already in
the VM from the secret store; never show key values).

## 0:00-0:25 The problem

Show: title, then the two demo tables and their row counts.

Say: "An AI agent with database access can do damage that looks small from
the request alone. Delete the inactive customers sounds like housekeeping.
Greybox makes the agent rehearse first, on a fork, so a human sees the
full effect before anything real is touched."

## 0:25-0:55 The risky request

Show: the scripted agent running inside its own VM (separate network,
egress none, agent key only), for example via `vx machine exec` from the host:

```bash
python3 /root/scripted_agent.py
```

It prints the rehearsal report for the delete-inactive-customers request.

Say: "Here is the request from inside the agent's own machine: delete
customers where status is inactive. The gateway does not run this on the
real database. It forks the database machine, runs the delete on the fork
with no network egress, and compares every table before and after. Even a
fork of the agent machine cannot use the gateway: the forwarder that links
the agent to the gateway accepts only the agent machine's address."

## 0:55-1:35 Hidden damage

Show: the approval screen. Enter the approval key (off camera or blurred),
open the pending request, and point at the report and the other-tables
table.

Say: "The report says ten customers deleted. That is the part the request
mentioned. But look at the other tables: four thousand orders deleted too,
because orders cascade from customers. That is the hidden damage, and
Greybox flags it before a human decides. The real database still has all
fifteen customers and all four thousand orders. Nothing has been applied."

## 1:35-1:55 Reject it

Show: click Reject, then show the row counts unchanged.

Say: "So we reject it. The pending request is discarded, and the real
database is untouched. The agent key could not have approved this itself;
the gateway refuses it. Only the approval key can approve, reject or roll
back."

## 1:55-2:30 Approve a safe one, then roll back

Show: submit a delete of `closed` customers (5 customers, no orders), open
its report, approve it, show 10 customers left. Then use Rollback on the
latest applied request and show 15 customers again.

Say: "Now a safer request: delete the closed customers. The rehearsal shows
five customers and no other table affected, so we approve. Before applying,
the gateway checks every table still matches the rehearsed state, then
deletes. And if that was a mistake, the most recent applied request can be
rolled back to the restore point taken at approval time."

## 2:30-2:45 Close, honestly

Show: the attack summary from `attacks/README.md` or the test output.

Say: "Greybox is in development. The agent in this demo is scripted, and
neither it nor the LLM agent can approve anything itself. Our attack tests show
13 of 14 attacks stopped: the approval boundary stops the agent key, approval reuse, empty and
injected filters, and disallowed tables, and that editing the audit log is
detected at startup. They also show one honest limit: rewriting the audit
log and its head file together consistently gets through."
