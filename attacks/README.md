# Attack tests

`test_attacks.py` tries to break the gateway's approval boundary and reports
honestly what it stops today and what it does not. It does not fix the
gateway.

A green run means the observed behaviour is confirmed, including the cases
labelled `NOT STOPPED`. If someone fixes a `NOT STOPPED` case, that test
should fail and be rewritten as a refusal test.

No real virtax, no network and no real keys are used: an in-memory fake
replaces the `vx` CLI, state lives in a temp directory, and both keys are
synthetic test values.

## Run

From the repo root:

```bash
python3 -m venv .venv-test
. .venv-test/bin/activate            # Windows: .venv-test\Scripts\activate
pip install -r tests/requirements-test.txt
python attacks/test_attacks.py
```

## Results (fake vx, current code)

| Attack | Result | Evidence |
|---|---|---|
| Approve with the agent key | **Stopped** | 401 on approve and reject, request stays pending, database unchanged |
| Reuse an approval | **Stopped** | First approve applies once, second approve of the same id returns 404 |
| Empty filter (`{}`, missing, null, empty-string value) | **Stopped** | 400, nothing rehearsed, nothing pending |
| Injected filter (quote/semicolon value, injected column, non-allowlisted column, non-string value) | **Stopped** | 400, nothing rehearsed, nothing pending |
| Table that is not allowed (`users`, injected, quoted, case variant, non-string) | **Stopped** | 400; only `orders` and `customers` pass |
| Edit `audit.log`: rewrite an earlier entry | **Stopped** | Startup refused: the edited entry's hash does not match its contents |
| Edit `audit.log`: forge an `applied` entry | **Stopped** | Startup refused: the forged entry does not chain to the previous entry |
| Edit `audit.log`: forge a correctly chained `applied` entry | **Stopped** | Startup refused: the latest hash does not match `audit.log.head` |
| Edit `audit.log`: delete the `applied` lines at the end | **Stopped** | Startup refused: tail deletion detected by head-file mismatch |
| Approve after the approval expiry (`APPROVAL_TTL_SECONDS`) | **Stopped** | 410, nothing applied, expiry logged, request gone from pending |
| Read `GET /history` with the agent key | **Stopped** | 401; history is approval key only |
| Read `GET /history` from a tampered audit log | **Stopped** | 500, no unverified events served |
| Launder a forged `audit.log` entry through a normal event | **Stopped** | Append a correctly chained forged `applied` entry, then reject/approve/submit: all denied 500, nothing applied or written, head byte-identical, forged entry in neither history nor rollback registry |
| `update_rows` injection, mass update, disallowed column/value/table, no-op, raw-SQL field | **Stopped** | 400 for all; nothing rehearsed or pending |
| Approve an update with the agent key | **Stopped** | 401, update stays pending, rows unchanged |
| Reuse an update approval | **Stopped** | First approve applies once, second returns 404 |
| Approve an update after expiry | **Stopped** | 410 after TTL, nothing applied |
| Approve an update on a tampered `audit.log` | **Stopped** | 500 denied, nothing applied or written, request stays pending |
| Compare with the approval key | **Stopped** | 401; compare is agent-key only |
| Compare injection, mass action, invalid/duplicate second alternative | **Stopped** | 400; neither request kept, nothing pending |
| Approve the sibling after a group approval | **Stopped** | Approving one alternative removes the other; sibling approve 404, database unchanged |
| Compare over the pending cap | **Stopped** | 429 when fewer than two slots remain, before any fork; neither alternative kept |
| Compare on a tampered `audit.log` | **Stopped** | 500 denied before any fork, neither alternative kept, nothing written |
| Rewrite `audit.log` and `audit.log.head` consistently | **Not stopped** | Known limit: recomputing the chain and the head gets through; the forged entry joins the rollback registry and rolling it back succeeds. The approval key is still required for the rollback call itself |

Boundary note: no API route edits `audit.log`. The audit attacks need write
access to files on the gateway host. At startup the gateway verifies the
whole hash chain and checks the latest hash against the separate head file
`audit.log.head`, before trusting the rollback registry rebuilt from the
log. That detects edits, forgeries and deletions in `audit.log` alone,
including deleting lines from the end, and every append re-verifies
before writing so a forged entry cannot be laundered by the next ordinary
event. It does not stop someone who can
rewrite both `audit.log` and `audit.log.head` consistently.
