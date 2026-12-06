#!/usr/bin/env bash
set -euo pipefail
# Build isolated PostgreSQL installations from official release archives.
cache=${PG_GUARD_CACHE:-/tmp/pg-dml-guard-matrix}
mkdir -p "$cache"
if [[ $# -gt 0 ]]; then versions=("$@"); else versions=(12.22 13.23 14.25 15.20 16.16 17.12 18.7 19.0); fi
for version in "${versions[@]}"; do
  if [[ -x "$cache/$version/install/bin/postgres" ]]; then continue; fi
  mkdir -p "$cache/$version"
  curl -fsSL --retry 3 "https://ftp.postgresql.org/pub/source/v$version/postgresql-$version.tar.bz2" -o "$cache/$version/source.tar.bz2"
  tar -xjf "$cache/$version/source.tar.bz2" -C "$cache/$version"
  (
    cd "$cache/$version/postgresql-$version"
    ./configure --prefix="$cache/$version/install" --without-readline --without-icu --without-llvm > ../configure.log 2>&1
    make -j"${PG_BUILD_JOBS:-8}" > ../build.log 2>&1
    make install > ../install.log 2>&1
    make -C contrib/pg_stat_statements install >> ../install.log 2>&1
  )
  echo "Built PostgreSQL $version"
done
