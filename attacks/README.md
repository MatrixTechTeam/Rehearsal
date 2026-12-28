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
| Edit `audit.log`: rewrite an earlier entry | **Not stopped** | The hash chain is broken by the edit, but nothing verifies it; restart loads normally |
| Edit `audit.log`: forge an `applied` entry | **Not stopped** | A bogus-hash forged entry is trusted on restart and joins the rollback registry; rolling it back succeeds and switches the database. The approval key is still required for the rollback call itself |
| Edit `audit.log`: delete the `applied` lines | **Not stopped** | Rollback history silently disappears after restart; truncation is not detected |

Boundary note: no API route edits `audit.log`. The audit attacks need write
access to that file on the gateway host. The finding is that, given that
access, the gateway does not notice: the log is hash-chained when written,
but the chain is never verified when read, and the rollback registry rebuilt
from it is trusted as-is.
