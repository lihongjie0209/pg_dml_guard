#!/usr/bin/env bash
set -euo pipefail
# Builds and installs the extension, then tests it in a disposable cluster.
pg_config=${1:-pg_config}
python=${PG_GUARD_PYTHON:-python3}
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
bindir=$("$pg_config" --bindir)
major=$("$pg_config" --version | sed -E 's/.* ([0-9]+).*/\1/')
work=$(mktemp -d /tmp/pg-dml-guard-test-XXXXXX)
port=${PG_GUARD_TEST_PORT:-5640}
runner=()
if [[ $(id -u) == 0 ]]; then
  chown postgres "$work"
  runner=(runuser -u postgres -- sh -c 'cd /tmp; exec "$@"' sh)
fi
cleanup() {
  "${runner[@]}" "$bindir/pg_ctl" -D "$work/data" -m immediate -w stop >/dev/null 2>&1 || true
  if [[ ${PG_GUARD_KEEP_TEST_DATA:-0} == 1 ]]; then echo "Test files: $work"; else rm -rf "$work"; fi
}
trap cleanup EXIT
make clean PG_CONFIG="$pg_config" >/dev/null
make -j"${PG_BUILD_JOBS:-4}" PG_CONFIG="$pg_config"
make install PG_CONFIG="$pg_config" >/dev/null
"${runner[@]}" "$bindir/initdb" -D "$work/data" -U postgres -A trust --no-locale --encoding=UTF8 > "$work/init.log"
"${runner[@]}" "$bindir/pg_ctl" -D "$work/data" -l "$work/server.log" -o "-p $port -k $work -c listen_addresses='' -c shared_preload_libraries=${PG_GUARD_PRELOAD:-pg_dml_guard,pg_stat_statements}" -w start
export PG_GUARD_DSN="host=$work port=$port user=postgres dbname=postgres"
"$python" tests/integration.py
"$python" tests/upgrade.py
# Extension removal and unprotected backends must continue to work.
"$bindir/psql" "$PG_GUARD_DSN" -X -v ON_ERROR_STOP=1 \
 -c 'CREATE TABLE uninstall_sentinel(v int); INSERT INTO uninstall_sentinel VALUES(42)' \
 -c 'DROP EXTENSION pg_dml_guard CASCADE' \
 -c "DO \$\$ BEGIN IF (SELECT v FROM uninstall_sentinel) <> 42 OR EXISTS(SELECT FROM pg_trigger WHERE tgname LIKE 'pg_dml_guard_%') THEN RAISE EXCEPTION 'uninstall verification failed'; END IF; END \$\$;"
"${runner[@]}" "$bindir/pg_ctl" -D "$work/data" -m fast -w stop >/dev/null
"${runner[@]}" "$bindir/pg_ctl" -D "$work/data" -l "$work/no-preload.log" -o "-p $port -k $work -c listen_addresses=''" -w start >/dev/null
if "$bindir/psql" "$PG_GUARD_DSN" -X -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION pg_dml_guard' > "$work/no-preload-client.log" 2>&1; then
  echo "ERROR: installation succeeded without preload"; exit 1
fi
grep -q 'shared_preload_libraries' "$work/no-preload-client.log"
echo "PostgreSQL $major integration suite passed (including no-preload rejection)"
