#!/usr/bin/env bash
set -euo pipefail
pg_config=${1:-pg_config}
root=$(cd "$(dirname "$0")/.." && pwd)
python=${PG_GUARD_PYTHON:-python3}
bindir=$("$pg_config" --bindir)
work=$(mktemp -d /tmp/pg-dml-guard-benchmark-XXXXXX)
runner=()
if [[ $(id -u) == 0 ]]; then
 chown postgres "$work"
 runner=(runuser -u postgres -- sh -c 'cd /tmp; exec "$@"' sh)
fi
trap '"${runner[@]}" "$bindir/pg_ctl" -D "$work/data" -m immediate -w stop >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
"${runner[@]}" "$bindir/initdb" -D "$work/data" -U postgres -A trust --no-locale --encoding=UTF8 > "$work/init.log"
"${runner[@]}" "$bindir/pg_ctl" -D "$work/data" -l "$work/server.log" -o "-p 5641 -k $work -c listen_addresses='' -c shared_preload_libraries=pg_dml_guard" -w start >/dev/null
cd "$root"
export PG_GUARD_DSN="host=$work port=5641 user=postgres dbname=postgres"
major=$("$pg_config" --version | sed -E 's/.* ([0-9]+).*/\1/')
"$python" scripts/benchmark.py --output "artifacts/benchmark-pg${major}.json"
