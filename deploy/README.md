# deploy/ — gateway-fwd host service

How the agent VM reaches the gateway, and nothing else.

A virtax guest cannot open connections to its own worker (node-guard drops
them), and the per-network gateway address answers only DNS/DHCP/ARP — so a
process on the virtax host is unreachable from a guest by binding a host
port. The sanctioned path is a **host service**: a program the worker runs
beside the machines, reachable at one address from every guest, which
egress rules never block (docs: `setup/services`).

`gateway-fwd.toml` is the exact block appended to `cluster.toml` on
gray-fawn: a small TCP forwarder (public `python:3.12` image, no custom
image to publish) listening at `10.64.255.200:9000`, piping bytes to the
gateway on the host's loopback `127.0.0.1:9000`.

The allowlist matters: **any** guest can route to a host-service address,
including egress-`none` rehearsal forks. The forwarder therefore accepts
only peer `10.64.0.6` — the agent VM's address on `agent-net` (a net
device keeps its address while it has the net). Every other peer gets the
connection closed with no response; verified with an egress-`none` fork of
the agent VM. The gateway API itself still requires the agent/approval
keys per route.

## Apply (operator, on the virtax host)

This restarts cluster services; do not improvise it.

1. Back up first: `cp cluster.toml cluster.toml.bak` and
   `cp -a .virtax-state .virtax-state.bak` (never print key files).
2. Append `gateway-fwd.toml` to `cluster.toml`
   (`cat gateway-fwd.toml >> cluster.toml`). The command's program must be
   the absolute path inside the image (`/usr/local/bin/python3`) — a bare
   `python3` is looked up inside the service files and fails.
3. Validate without touching hosts: `./virtax-install up cluster.toml --dry-run`.
4. Apply: `./virtax-install up cluster.toml`. On a single-worker cluster it
   refuses while machines run ("stop or hibernate them first", nothing
   changed): hibernate the running machines (`vx machine hibernate`),
   re-run `up`, then wake them (`vx machine wake`). DB data survives on its
   disk either way.
5. Verify: `vx host-service list`; from the agent VM,
   `curl http://10.64.255.200:9000/actions` returns 401 quickly (no key),
   and from any other guest it is closed.

Rollback: restore the two backups, then `./virtax-install up cluster.toml`
from the restored file (same hibernate/wake dance if it refuses).

## Agent VM (summary)

Own network (`agent-net`), egress `none`, `GATEWAY_URL=http://10.64.255.200:9000`,
`AGENT_KEY` injected from a virtax secret store (`--env-secret`), never the
approval key, virtax API key or Envi credentials. It reaches the database,
the internet, the control API and port 22 on the service address all
timeout/refused in tests; only the gateway answers.
