#!/usr/bin/env bash
set -euo pipefail
cd /extension
output=${1:-/output}
mkdir -p "$output"
work=''
cleanup() {
 if [[ -n "$work" ]]; then runuser -u postgres -- pg_ctl -D "$work/data" -m immediate -w stop >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT
# Build/package first; install exactly that binary before starting PostgreSQL.
python3 scripts/package-release.py --pg-config /opt/pg/bin/pg_config --output "$output" > "$output/package-build.log" 2>&1
make install PG_CONFIG=/opt/pg/bin/pg_config > "$output/install.log" 2>&1
sha256sum pg_dml_guard.so > "$output/tested-binary.sha256"
python3 scripts/elf_requirements.py pg_dml_guard.so --max-glibc 2.35 > "$output/elf-requirements.json"
for order in timescaledb,pg_dml_guard,pg_stat_statements timescaledb,pg_stat_statements,pg_dml_guard; do
 index=${order//,/-}
 work=$(mktemp -d /tmp/guard-timescale-XXXXXX)
 chown postgres "$work"
 runuser -u postgres -- initdb -D "$work/data" -U postgres -A trust --no-locale --encoding=UTF8 > "$output/init-$index.log"
 runuser -u postgres -- pg_ctl -D "$work/data" -l "$work/server.log" -o "-p 5643 -k $work -c listen_addresses='' -c shared_preload_libraries=$order" -w start >/dev/null
 export PG_GUARD_DSN="host=$work port=5643 user=postgres dbname=postgres"
 python3 tests/timescale/integration.py > "$output/timescale-$index.log" 2>&1 || { cat "$output/timescale-$index.log"; install -m 644 "$work/server.log" "$output/server-$index.log"; exit 1; }
 python3 tests/integration.py > "$output/native-$index.log" 2>&1 || { cat "$output/native-$index.log"; exit 1; }
 python3 tests/upgrade.py > "$output/upgrade-$index.log" 2>&1
 python3 - "$output/runtime-$index.json" <<'PY'
import ctypes,hashlib,json,os,pathlib,subprocess,sys
import psycopg
libc=ctypes.CDLL('libc.so.6');libc.gnu_get_libc_version.restype=ctypes.c_char_p
actual=libc.gnu_get_libc_version().decode()
assert actual=='2.35',actual
binary=pathlib.Path('/opt/pg/lib/postgresql/pg_dml_guard.so')
assert binary.read_bytes()==pathlib.Path('pg_dml_guard.so').read_bytes()
with psycopg.connect(os.environ['PG_GUARD_DSN'],autocommit=True) as conn:
    assert conn.info.server_version==160002
    pid=conn.execute('SELECT pg_backend_pid()').fetchone()[0]
    mappings=subprocess.check_output(['runuser','-u','postgres','--','cat',f'/proc/{pid}/maps'],text=True)
    assert str(binary) in mappings and str(binary)+' (deleted)' not in mappings
    loaded=conn.execute("SELECT extname,extversion FROM pg_extension WHERE extname IN ('timescaledb','pg_dml_guard','pg_stat_statements') ORDER BY extname").fetchall()
    assert dict(loaded)['timescaledb']=='2.14.2'
    data={'postgres':conn.execute('SELECT version()').fetchone()[0],'postgres_version_num':conn.info.server_version,'runtime_glibc':actual,'extensions':dict(loaded),'preload_order':conn.execute('SHOW shared_preload_libraries').fetchone()[0],'loaded_library':str(binary),'loaded_library_sha256':hashlib.sha256(binary.read_bytes()).hexdigest(),'actual_backend_mapping_verified':True}
pathlib.Path(sys.argv[1]).write_text(json.dumps(data,indent=2)+'\n')
PY
 # Exercise uninstall on a database that contains real hypertables and chunks.
 psql "$PG_GUARD_DSN" -X -v ON_ERROR_STOP=1 -c 'DROP EXTENSION pg_dml_guard CASCADE' -c "DO \$\$ BEGIN IF NOT EXISTS(SELECT FROM timescaledb_information.hypertables WHERE hypertable_schema='ts_existing' AND hypertable_name='metrics') OR EXISTS(SELECT FROM pg_trigger WHERE tgname LIKE 'pg_dml_guard_%') THEN RAISE EXCEPTION 'Timescale uninstall validation failed'; END IF; END \$\$" > "$output/uninstall-$index.log" 2>&1
 install -m 644 "$work/server.log" "$output/server-$index.log"
 cleanup
 rm -rf "$work"
 work=''
 echo "TimescaleDB regression passed: $order"
done
python3 - "$output" <<'PY'
import hashlib,json,pathlib,re,sys
out=pathlib.Path(sys.argv[1]);runs=[]
for p in sorted(out.glob('runtime-*.json')):
    data=json.loads(p.read_text());suffix=p.stem.removeprefix('runtime-')
    for label in ('timescale','native'):
        text=(out/f'{label}-{suffix}.log').read_text()
        assert '\nOK\n' in text and 'FAILED' not in text
        data[f'{label}_tests_passed']=int(re.search(r'Ran (\d+) tests',text)[1])
    runs.append(data)
assert len(runs)==2
report={'status':'passed','runs':runs,'elf_requirements':json.loads((out/'elf-requirements.json').read_text()),'binary_sha256':hashlib.sha256(pathlib.Path('pg_dml_guard.so').read_bytes()).hexdigest()}
(out/'timescale-compatibility.json').write_text(json.dumps(report,indent=2)+'\n')
PY
# Do not rebuild after verification: the release includes the exact tested ELF.
python3 scripts/package-release.py --pg-config /opt/pg/bin/pg_config --skip-build --compatibility-report "$output/timescale-compatibility.json" --output "$output"
python3 - "$output" <<'PY'
import hashlib,json,pathlib,sys,tarfile
out=pathlib.Path(sys.argv[1]);report=json.loads((out/'timescale-compatibility.json').read_text())
archive=next(out.glob('pg_dml_guard-*-pg16-linux-x86_64.tar.gz'))
with tarfile.open(archive) as tar:
    root=archive.name[:-7]
    data=tar.extractfile(root+'/lib/pg_dml_guard.so').read()
    assert hashlib.sha256(data).hexdigest()==report['binary_sha256']
print('Packaged PG16 binary matches the actual loaded/tested binary:',report['binary_sha256'])
PY
