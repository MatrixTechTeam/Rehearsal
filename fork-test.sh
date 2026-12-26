#!/usr/bin/env bash
# Rehearsal fork test. Run on the virtax host: bash fork-test.sh
# Builds a Postgres machine, forks it, deletes rows in the fork, checks isolation, cleans up.
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
export VIRTAX_API="$(ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1)"
export VIRTAX_API_KEY="$(cat "$HOME/.virtax-state/api-key")"

ID="t$(date +%H%M%S)"
DB="" FORK="" DISK="" COPY="" NET="" FNET="" P=""

cleanup() {
  echo "== Cleaning up"
  for m in $FORK $DB; do
    vx machine stop "$m" --force --wait >/dev/null 2>&1 || true
    vx machine remove "$m" --disks all >/dev/null 2>&1 || true
  done
  [ -n "$P" ] && { vx point remove "$P" >/dev/null 2>&1 || echo "Note: point $P was not removed"; }
  [ -n "$DISK" ] && { vx disk remove "$DISK" >/dev/null 2>&1 || true; }
  for n in $FNET $NET; do vx network remove "$n" >/dev/null 2>&1 || true; done
}
trap cleanup EXIT

fail() { echo "FAIL: $1"; exit 1; }
sql() { vx machine exec "$1" -- psql -U postgres -XAtc "$2"; }
online() { vx machine exec "$1" -- timeout 5 bash -c '</dev/tcp/1.1.1.1/443' >/dev/null 2>&1; }

# Let machines reach the internet (rules are lost when the host restarts)
rule() { sudo iptables -C DOCKER-USER "$@" 2>/dev/null || sudo iptables -I DOCKER-USER "$@"; }
rule -s 10.64.0.0/10 -j ACCEPT
rule -d 10.64.0.0/10 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT

echo "== Database machine"
NET=$(vx network create --name "app-$ID" --json | jq -r .id)
DISK=$(vx disk from-image docker.io/library/postgres:19 --name "img-$ID" --json | jq -r .id)
vx disk wait "$DISK"
# 'trust' means no password: fake data only
DB=$(vx machine create "$DISK" --name "db-$ID" --memory 512M --net "eth0=$NET" \
  --env POSTGRES_HOST_AUTH_METHOD=trust --wait --json | jq -r .id)
for i in $(seq 30); do
  vx machine exec "$DB" -- pg_isready -h 127.0.0.1 >/dev/null 2>&1 && break
  [ "$i" = 30 ] && fail "Postgres did not start"
  sleep 2
done

sql "$DB" "create table orders(id serial, status text);
  insert into orders(status) select 'real' from generate_series(1,5000);
  insert into orders(status) select 'test' from generate_series(1,1000);"
vx machine exec "$DB" -- sync

echo "== Point and fork"
OUT=$(vx machine capture "$DB" --name "point-$ID")
P=$(echo "$OUT" | grep -oE 'pnt_[0-9a-f]+' | head -1)
BOOT=$(echo "$OUT" | grep -oE 'dsk_[0-9a-f]+' | head -1)
vx point wait "$P"
COPY=$(vx disk copy "$BOOT" --name "fork-boot-$ID" --json | jq -r .id)
vx disk wait "$COPY"
FNET=$(vx network create --name "fork-$ID" --json | jq -r .id)
FORK=$(vx machine create "$COPY" --point "$P" --name "fork-$ID" --net "eth0=$FNET" --wait --json | jq -r .id)
vx machine egress "$FORK" eth0 --none

echo "== Checks"
sql "$FORK" "delete from orders where status='test';"
F=$(sql "$FORK" "select count(*) from orders;" | tr -dc 0-9)
O=$(sql "$DB" "select count(*) from orders;" | tr -dc 0-9)
echo "fork=$F original=$O"
[ "$F" = 5000 ] && [ "$O" = 6000 ] || fail "row counts are wrong"

IP=$(vx machine get "$DB" | grep -oE '10\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+' | head -1)
[ -n "$IP" ] || fail "could not find the database address"
R=$(vx machine exec "$FORK" -- pg_isready -h "$IP" -t 3 2>&1 || true)
echo "$R" | grep -q "no response" || fail "fork check of original database: $R"

online "$DB" || fail "original is offline, so the internet test proves nothing"
if online "$FORK"; then fail "fork can reach the internet"; fi

echo "PASS: fork changed, original untouched, fork isolated"
