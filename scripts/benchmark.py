"""Destructive only to fresh, uniquely named benchmark databases."""
import argparse
from datetime import datetime, timezone
import platform
import json
import os
import statistics
import time
import psycopg
from psycopg import sql

parser = argparse.ArgumentParser()
parser.add_argument("--rows", type=int, default=20000)
parser.add_argument("--repeats", type=int, default=12)
parser.add_argument("--output")
args = parser.parse_args()
dsn = os.environ.get("PG_GUARD_DSN", "host=/tmp port=5616 user=postgres dbname=postgres")
admin = psycopg.connect(dsn, autocommit=True)
role = f"guard_bench_{os.getpid()}"
databases = []
results = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(), "load_average_at_start": os.getloadavg(), "server": admin.execute("SELECT version()").fetchone()[0], "rows": args.rows, "repeats": args.repeats, "cases": {}}
try:
    admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
    for case in ("no_extension", "no_matching_rule", "allowed", "rejected_at_101"):
        db = f"{role}_{case}"
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
        databases.append(db)
        with psycopg.connect(dsn, dbname=db, autocommit=True) as setup:
            if case != "no_extension":
                setup.execute("CREATE EXTENSION pg_dml_guard")
            setup.execute("CREATE TABLE bench(id int,n int) WITH (autovacuum_enabled=false)")
            setup.execute("INSERT INTO bench SELECT i,0 FROM generate_series(1,%s)i", (args.rows,))
            setup.execute(sql.SQL("GRANT ALL ON bench TO {}").format(sql.Identifier(role)))
            if case in ("allowed", "rejected_at_101"):
                setup.execute("SELECT dml_guard.set_limits(%s::regrole,%s,NULL)", (role, args.rows if case == "allowed" else 100))
        with psycopg.connect(dsn, dbname=db, user=role, autocommit=True) as app:
            timings = []
            start_lsn = admin.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
            for _ in range(args.repeats):
                start = time.perf_counter()
                try:
                    app.execute("UPDATE bench SET n=n+1")
                    if case == "rejected_at_101":
                        raise AssertionError("over-limit statement succeeded")
                except psycopg.errors.ProgramLimitExceeded as error:
                    if case != "rejected_at_101" or "rows: 101" not in str(error):
                        raise
                timings.append((time.perf_counter() - start) * 1000)
            wal = admin.execute("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),%s::pg_lsn)", (start_lsn,)).fetchone()[0]
            total = app.execute("SELECT sum(n) FROM bench").fetchone()[0]
            assert total == (0 if case == "rejected_at_101" else args.rows * args.repeats)
            median = statistics.median(timings)
            results["cases"][case] = {"median_ms": round(median,3), "statements_per_second": round(1000/median,2), "wal_bytes": int(wal), "samples_ms": [round(x,3) for x in timings]}
    output = json.dumps(results, indent=2)
    if args.output:
        with open(args.output,"w") as f:
            f.write(output+"\n")
    print(output)
finally:
    for db in databases:
        admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db)))
    admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    admin.close()
