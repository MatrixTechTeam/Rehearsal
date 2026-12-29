# Greybox demo script (under 3 minutes)

Total running time: about 2 minutes 50 seconds. Spoken lines are in quotes.

What is model-driven and what is scripted, stated plainly:

- The risky request is model-driven. `agent/llm_agent.py` sends a plain
  English task to the gateway planner (`POST /agent/plan`), Gemini proposes
  the `delete_rows` action, and the agent submits that proposal through the
  same `POST /actions` checks as any other request. The model sees only the
  task and the allowed tables, columns and status values: no rows, no keys.
- The safer request we approve is scripted. `agent/scripted_agent.py` has
  fixed requests and no AI model. Do not claim a model made it.
- Neither agent can approve anything. Both hold only the agent key.

Operator notes, read before recording:

- `demo/run-demo.sh` on its own runs only the scripted agent. The Gemini
  part is a separate manual run of `agent/llm_agent.py` inside the agent VM,
  and the gateway needs `GEMINI_API_KEY` set for planning. Without it,
  planning returns 503.
- The LLM agent does not stop at the risky request: on hidden damage it asks
  the model once for a safer action and submits that too. The scripted agent
  likewise submits its fixed inactive request before its closed request. So
  extra pending requests will exist. Reject every pending request except the
  scripted delete-closed-customers request you approve on camera. Never
  approve a request whose report you have not read.
- Pending requests expire after `APPROVAL_TTL_SECONDS` (default 600, ten
  minutes). Have the approval screen open before submitting anything.
- Demo data is `demo/seed.sql`: 15 customers (10 inactive, 5 closed) and
  4,000 orders, all belonging to the inactive customers.
- Never show key values on screen. Enter the approval key off camera or
  blurred.

Before recording: gateway running with the approval screen built and
`GEMINI_API_KEY` set, demo data loaded, both agent scripts in the agent VM,
approval screen open, pending list empty.

## 0:00-0:25 The problem

Show: title, then the two demo tables and their row counts.

Say: "An AI agent with database access can do damage that looks small from
the request alone. Delete the inactive customers sounds like housekeeping.
Greybox makes the agent rehearse first, on a fork, so a human sees the
full effect before anything real is touched."

## 0:25-0:55 Gemini makes the risky request

Show: the LLM agent running inside its own VM (separate network, egress
none, agent key only), for example via `vx machine exec` from the host:

```bash
python3 /root/llm_agent.py "Remove inactive customers"
```

Point at the model proposal line, then the rehearsal report.

Say: "This part is model-driven. The agent sends a plain English task, and
Gemini proposes the action: delete customers where status is inactive. The
gateway does not run that on the real database. It forks the database
machine, runs the delete on the fork with no network egress, and compares
every table before and after."

## 0:55-1:30 Hidden damage

Show: the approval screen. Open the pending Gemini request and point at the
report, the high-risk label and the other-tables counts.

Say: "The report says ten customers deleted. That is the part the request
mentioned. But look at the other tables: four thousand orders deleted too,
because orders cascade from customers. That is the hidden damage, and
Greybox flags it, high risk, before a human decides. The real database
still has all fifteen customers and all four thousand orders. Nothing has
been applied."

## 1:30-1:50 Reject it

Show: click Reject on the Gemini request, then show the row counts unchanged.
Reject any other pending request from the model follow-up as well.

Say: "So we reject it. The pending request is discarded and the real
database is untouched. The agent key could not have approved this itself;
the gateway refuses it. Only the approval key can approve, reject or roll
back."

## 1:50-2:30 The scripted safer request, approved, then rolled back

Show: run the scripted agent, reject its fixed inactive request if it is
still pending, then open its delete-closed-customers report, approve it,
show 10 customers left. Then use Rollback on the latest applied request and
show 15 customers again.

Say: "This part is scripted, no model involved: fixed requests from a
script. Its safer request deletes the closed customers. Closed accounts are
not the same as inactive ones, so this is a different, smaller action, and
the human decides. The rehearsal shows
five customers and no other table affected, so we approve. Before applying,
the gateway checks every table still matches the rehearsed state, then
deletes. And if that was a mistake, the most recent applied request can be
rolled back to the restore point taken at approval time."

## 2:30-2:50 Close, honestly

Show: the attack summary from `attacks/README.md` or the test output.

Say: "Greybox is in development. The risky request came from Gemini, the
safer one from a script, and neither agent can approve anything itself. Our
attack tests show 13 of 14 attacks stopped, and one honest limit: rewriting
the audit log and its head file together consistently gets through."
