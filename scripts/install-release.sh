#!/usr/bin/env bash
set -euo pipefail
# Install only into the PostgreSQL major version this package was built for.
pg_config=${1:-pg_config}
root=$(cd "$(dirname "$0")" && pwd)
expected=$(cat "$root/PG_MAJOR")
actual=$("$pg_config" --version | sed -E 's/.* ([0-9]+).*/\1/')
if [[ "$actual" != "$expected" ]]; then
  echo "This package is for PostgreSQL $expected, but pg_config reports $actual" >&2
  exit 1
fi
pkglibdir=$("$pg_config" --pkglibdir)
sharedir=$("$pg_config" --sharedir)
install -d "$pkglibdir" "$sharedir/extension"
install -m 755 "$root/lib/pg_dml_guard.so" "$pkglibdir/pg_dml_guard.so"
install -m 644 "$root/share/extension/"* "$sharedir/extension/"
echo "Installed pg_dml_guard for PostgreSQL $expected. See README.md for preload and database setup."
