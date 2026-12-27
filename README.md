# Rehearsal
Rehearsal is our entry for the virtax holiday hackathon. An AI agent works inside a virtax microVM. Before a risky action reaches the real environment, a gateway runs it on a fork, reports what changed (for example, rows deleted) and waits for a human to approve or reject it.

## Run

Build the approval screen (React app in `web/`, served by the gateway from `web/dist`):

```bash
cd web && npm install && npm run build
```

The gateway needs `DB_ID`, `APPROVAL_KEY`, `AGENT_KEY`, `VIRTAX_API` and `VIRTAX_API_KEY` in its environment. On the virtax host, secrets come from Envi (`envi run`, project `rehearsal`) and the virtax key stays in `~/.virtax-state/api-key`:

```bash
export VIRTAX_API_KEY="$(cat "$HOME/.virtax-state/api-key")"
envi run -- python3 -m uvicorn gateway:app --host 127.0.0.1 --port 9000
```

## Tests

Fake-vx gateway tests (no real virtax needed; needs the frontend build for the screen checks):

```bash
python3 -m venv .venv-test
. .venv-test/bin/activate           # Windows: .venv-test\Scripts\activate
pip install -r tests/requirements-test.txt
npm --prefix web install && npm --prefix web run build
python tests/test_gateway_fake_vx.py
```

Status: in development.

Team MatrixTechTeam: Gerald (lead), David, Excel.
