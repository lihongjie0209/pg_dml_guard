# pg_dml_guard

**English** | [简体中文](README.zh-CN.md)

A PostgreSQL extension with a Rust core that limits how many rows a user or role can UPDATE or DELETE in a single statement. Supports **PostgreSQL 12–19**, with a separate build and test target for every major version, including 12, 13, 14, 15, and 16.

When a limit is exceeded, execution stops with SQLSTATE `54000` and PostgreSQL rolls back the statement. The extension does not truncate the operation to the first N rows. It automatically protects local tables; no per-table registration is needed.

[Releases](https://github.com/lihongjie0209/pg_dml_guard/releases) · [CI](https://github.com/lihongjie0209/pg_dml_guard/actions) · [Validation and performance](https://github.com/lihongjie0209/pg_dml_guard/blob/v0.1.x/artifacts/VALIDATION.md)

## Installation

### Option 1: Release package

Binary packages are built on **Ubuntu 22.04 / Linux x86_64**, separately for each PostgreSQL major version. For other distributions or architectures, build from source. `BUILD.json` records its environment, commit, and actual required GLIBC symbol versions (checked against a 2.35 ceiling). The PG16 package is built against PG16.2 and regression-tested by actually loading the packaged ELF on glibc 2.35 with TimescaleDB 2.14.2 and pg_stat_statements.

For PostgreSQL 16:

```sh
release_version=0.1.1
pg_major=16
package="pg_dml_guard-${release_version}-pg${pg_major}-linux-x86_64"
base_url="https://github.com/lihongjie0209/pg_dml_guard/releases/download/${release_version}"

curl -fLO "${base_url}/${package}.tar.gz"
curl -fLO "${base_url}/SHA256SUMS"
sha256sum --ignore-missing --check SHA256SUMS
tar -xzf "${package}.tar.gz"
cd "${package}"
sudo ./install.sh "/usr/lib/postgresql/${pg_major}/bin/pg_config"
```

Adjust the version, major, and `pg_config` path for your installation. Check that the selected package passes checksum verification before extracting it. The installer refuses a different PostgreSQL major. A `.so` built for PG 12 cannot be used with PG 16.

### Option 2: Build from source

Requires Linux/WSL, Rust 1.85+, a C compiler, make, and the target PostgreSQL server development headers. Use the `pg_config` belonging to the server you want to protect.

```sh
git clone --branch v0.1.x https://github.com/lihongjie0209/pg_dml_guard.git
cd pg_dml_guard
make PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config
sudo make install PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config
```

### Preload and enable

Add the library to `postgresql.conf`, **preserving any existing preload entries**, then restart PostgreSQL:

```conf
shared_preload_libraries = 'pg_dml_guard'
```

A reload alone is insufficient. As a SQL superuser, enable the extension in **each database** you want to protect:

```sql
CREATE EXTENSION pg_dml_guard;
```

The library and extension are named `pg_dml_guard`; SQL management functions live in the `dml_guard` schema. Installation without preloading fails. Databases without the extension are unaffected.

Installation adds triggers to existing local tables and takes DDL locks, so schedule it in a maintenance window. New tables, CTAS, temporary tables, partitions, ATTACH/DETACH operations, and inheritance tables are maintained automatically.

## Quick start: see a statement roll back

Run this example in a disposable database with the extension enabled, as a SQL superuser in `psql` with its default autocommit. The names below must be unused. Only the demo schema and role are created.

```sql
CREATE ROLE dml_guard_demo_user NOLOGIN;
CREATE SCHEMA dml_guard_demo;
CREATE TABLE dml_guard_demo.orders (
    id integer PRIMARY KEY,
    status text NOT NULL
);
INSERT INTO dml_guard_demo.orders
SELECT id, 'pending' FROM generate_series(1, 10) AS id;
GRANT USAGE ON SCHEMA dml_guard_demo TO dml_guard_demo_user;
GRANT SELECT, UPDATE, DELETE ON dml_guard_demo.orders TO dml_guard_demo_user;

SELECT dml_guard.set_limits('dml_guard_demo_user', 3, 2);
SET ROLE dml_guard_demo_user;
```

Updating exactly 3 rows succeeds:

```sql
UPDATE dml_guard_demo.orders SET status = 'reviewed' WHERE id <= 3;
```

The following statement attempts 4 updates and fails on row 4, including rows whose value would not change:

```sql
UPDATE dml_guard_demo.orders SET status = 'archived' WHERE id <= 4;
```

```text
ERROR:  pg_dml_guard: UPDATE row limit exceeded
```

No row is archived. The previous successful statement remains committed:

```sql
SELECT status, count(*) FROM dml_guard_demo.orders GROUP BY status ORDER BY status;
```

```text
 status   | count
----------+-------
 pending  |     7
 reviewed |     3
```

Deleting 3 rows exceeds the separate DELETE limit of 2. Run the SELECT after the expected error; it still returns 10:

```sql
DELETE FROM dml_guard_demo.orders WHERE id <= 3;
```

```sql
SELECT count(*) FROM dml_guard_demo.orders;
RESET ROLE;
```

These errors are intentional; SQL clients configured to stop on an error will stop at them. Explicit transaction handling is shown below. `SET ROLE` demonstrates effective-role matching; real application logins are also protected through their login identity.

## Rule management

Only SQL superusers can set, remove, or export rules. The functions do not grant table privileges; normal PostgreSQL permissions still apply. The roles used in the configuration examples must already exist, unless a `CREATE ROLE` statement is shown.

| Value | Meaning |
| --- | --- |
| Positive integer | Maximum affected rows for that operation per statement; equality is allowed |
| `0` | No rows may be affected; a statement affecting zero rows can still succeed |
| `NULL` | No limit for that operation **in this rule** |

Negative values and a rule with both limits set to `NULL` are invalid. Use `remove_limits()` to delete a rule.

**`set_limits()` replaces both values.** An omitted argument defaults to `NULL`; it does not preserve the previous setting.

### Common use cases

#### 1. Limit an application login

Allow up to 100 updates and 20 deletions per statement:

```sql
SELECT dml_guard.set_limits('app_writer',
    max_update_rows => 100,
    max_delete_rows => 20);
```

#### 2. Apply one policy to a group of users

Create a group role and grant membership to existing application users:

```sql
CREATE ROLE limited_writers NOLOGIN;
GRANT limited_writers TO app_writer;
SELECT dml_guard.set_limits('limited_writers', 500, 50);
```

Both direct and indirect members are matched, regardless of `NOINHERIT` or PG 16+ membership inheritance options. Each operation takes the **smallest non-NULL limit** across matching rules. With the preceding login rule, `app_writer` is still limited to 100 updates and 20 deletions, not 500 and 50.

Matching includes the login identity and the statement's entry effective role. `SET ROLE` does not remove a login's restriction, and internal `SECURITY DEFINER` or trigger elevation cannot relax the outer SQL statement's limits. Superuser status alone does not count as membership in every role; explicit matching rules still apply to superusers.

#### 3. Allow bounded updates but forbid deletions

```sql
SELECT dml_guard.set_limits('app_writer', 100, 0);
```

To leave UPDATE unlimited in this rule while forbidding DELETE:

```sql
SELECT dml_guard.set_limits('app_writer', NULL, 0);
```

A matching group rule may still impose an UPDATE limit. To forbid both operations from affecting rows:

```sql
SELECT dml_guard.set_limits('support_user', 0, 0);
```

This does not make the account read-only: INSERT and DDL permissions are managed separately.

#### 4. Process larger jobs in small batches

Using the quick-start demo, update at most 3 pending orders per statement:

```sql
SET ROLE dml_guard_demo_user;
WITH batch AS (
    SELECT id FROM dml_guard_demo.orders
    WHERE status = 'pending'
    ORDER BY id LIMIT 3
)
UPDATE dml_guard_demo.orders AS orders
SET status = 'reviewed'
FROM batch
WHERE orders.id = batch.id AND orders.status = 'pending';
RESET ROLE;
```

Similarly, delete at most 2 reviewed orders:

```sql
SET ROLE dml_guard_demo_user;
WITH batch AS (
    SELECT id FROM dml_guard_demo.orders
    WHERE status = 'reviewed'
    ORDER BY id LIMIT 2
)
DELETE FROM dml_guard_demo.orders AS orders
USING batch
WHERE orders.id = batch.id AND orders.status = 'reviewed';
RESET ROLE;
```

Repeat each statement until it affects zero rows. Use autocommit, or commit between batches, to release locks. Trigger and cascade effects share the same budget, so a batch may need to be smaller than the configured limit.

#### 5. Recover from an error inside a transaction

Start from a fresh ten-row demo; recreate it if you have already deleted its rows. In an explicit transaction, an error leaves the transaction aborted until you roll back. An external savepoint lets you recover and run a smaller statement:

```sql
SET ROLE dml_guard_demo_user;
BEGIN;
SAVEPOINT before_delete;
DELETE FROM dml_guard_demo.orders;
```

After the expected limit error, execute:

```sql
ROLLBACK TO SAVEPOINT before_delete;
DELETE FROM dml_guard_demo.orders WHERE id IN (1, 2);
COMMIT;
RESET ROLE;
```

Catching the error inside a function or DO block does not make an over-limit outer statement succeed.

#### 6. Inspect, change, or remove limits

```sql
SELECT * FROM dml_guard.list_limits();
SELECT * FROM dml_guard.effective_limits();
```

`list_limits()` shows the caller's matching rules, or all rules for a superuser. `effective_limits()` returns the minimum UPDATE and DELETE limits for the caller. Run it as the application role to inspect that role's limits. The underlying rules table is readable, but ordinary users cannot modify it.

As a superuser, replace or remove a direct rule:

```sql
SELECT dml_guard.set_limits('app_writer', 200, 30);
SELECT dml_guard.remove_limits('app_writer');
```

Removing the direct rule does not remove limits inherited from matching group roles. Existing connections see committed rule changes on their next statement; a running statement keeps its initial snapshot. Renaming a role preserves its rule. Before dropping a role referenced by a rule, remove that rule first.

### Clean up the demo

Run as the original superuser, after leaving any failed transaction:

```sql
RESET ROLE;
SELECT dml_guard.remove_limits('dml_guard_demo_user');
DROP SCHEMA dml_guard_demo CASCADE;
DROP ROLE dml_guard_demo_user;
```

## Counting and transaction behavior

- UPDATE and DELETE are counted separately. CTEs, functions called by a SQL statement, synchronous triggers, and foreign-key cascades share the outer statement's budgets.
- Completed row operations count. Updating a value to itself counts; repeated changes to the same row count separately. Rows skipped by BEFORE triggers do not count.
- A cross-partition UPDATE counts as one update, not an additional delete. Normal INSERT row counts are unlimited, but UPSERT, MERGE, and INSERT triggers that perform updates or deletions are guarded. MERGE requires PG 15+.
- Views are counted through modifications to their underlying local tables, without an extra view-row count.
- Independent SQL statements inside DO/CALL have separate budgets. Restricted DO/CALL executes atomically; internal COMMIT/ROLLBACK is rejected with `2D000`.
- Deferred constraint triggers use a separate budget at commit, shared by modifications during that commit phase rather than added back to finished statements. Explicit COMMIT captures the committer's identity; implicit commit uses the last statement's identity snapshot.
- A limit violation remains sticky for the outer statement/procedure, even if an inner exception handler catches it. A new statement can run after recovering to an external savepoint.
- Restricted users cannot TRUNCATE or UPDATE/DELETE foreign tables. A target containing foreign partitions or foreign inheritance children is conservatively rejected too. Checks run before planning and again before execution, including prepared statements.

The extension evaluates a VOLATILE AFTER ROW trigger `WHEN` condition immediately after each modification, raising an error at N+1. Ordinary AFTER trigger functions alone run too late to stop the modification loop early. BEFORE UPDATE markers and AFTER INSERT checks identify partition moves. Protection triggers use `ENABLE ALWAYS`; ordinary users cannot drop, rename, replace, or disable them, including through `DISABLE TRIGGER USER/ALL`. The `pg_dml_guard_` trigger-name prefix is reserved.

Superusers are trusted administrators. DDL table deletion, INSERT row counts, sequences, large-object APIs, and external network/file side effects are outside the row-count and rollback guarantees. Row-level protection adds execution and WAL overhead; evaluate it with your workload.

## TimescaleDB compatibility

Version 0.1.1 adds real regression coverage for TimescaleDB **2.14.2 / PostgreSQL 16.2 / Ubuntu 22.04 / glibc 2.35**. Existing/new hypertables and their chunks remain protected, including 5-row success, 6-row statement rollback, cross-chunk/CTE/trigger totals, and both pg_stat_statements hook orders. TimescaleDB-owned metadata tables are excluded from business-row quotas; this is not a namespace-wide exclusion of chunks.

TimescaleDB 2.14.2 rejects hypertable `ALTER TABLE ... ENABLE TRIGGER`, even without `ONLY`. The extension uses scoped transactional PostgreSQL catalog/relcache updates for its own triggers and an object-creation hook to protect chunks created through TimescaleDB's internal API. It does not turn off or skip hypertable protection.

The PG16 release package embeds `verified_compatibility` and `elf_requirements` in `BUILD.json`. The report records the loaded library's SHA256, actual runtime libc, PostgreSQL/TimescaleDB versions, and test counts. CI verifies that the packaged ELF is byte-for-byte identical to the one loaded and tested. No Coal production service is accessed by these tests.

## Docker

```sh
docker build --build-arg PG_MAJOR=16 --build-arg PG_VERSION=16.16 -t pg-dml-guard:16 .
docker run --rm --name guarded-pg -e POSTGRES_PASSWORD=dev-password \
    -p 127.0.0.1:55432:5432 pg-dml-guard:16
docker exec -it guarded-pg psql -U postgres
```

The image preloads the library. Run `CREATE EXTENSION pg_dml_guard;` in the desired database after startup. For a different PG major, set both build arguments to matching versions. The password above is for the local demo; choose your own credentials for other deployments.

## Backup, upgrades, and removal

Rules store role OIDs. Export management SQL by role name when moving between clusters:

```sh
psql -XAt -d app -c 'SELECT * FROM dml_guard.export_rules()' > guard-rules.sql
psql -X -v ON_ERROR_STOP=1 -d app -f guard-rules.sql
```

The first command runs on the source cluster as a superuser. Run the second on the destination after creating the roles and enabling the extension. Ordinary `pg_dump` does not save the extension's rule-table contents; keep this export separately.

To upgrade from 0.1.0, install the new library and all SQL files, restart PostgreSQL, then run in each installed database:

```sql
ALTER EXTENSION pg_dml_guard UPDATE TO '0.1.1';
```

If the original TimescaleDB installation failed and rolled back, there is no extension to upgrade: use `CREATE EXTENSION pg_dml_guard;` after installing the new files and restarting the test server. Rules are preserved by the upgrade. Versioned SQL upgrade scripts are included; do not overwrite database SQL objects manually.

To remove protection, first export rules, then as a superuser:

```sql
DROP EXTENSION pg_dml_guard CASCADE;
```

Review the dependency list: CASCADE removes automatically installed protection triggers and may remove your own dependent objects. Removing a protection trigger does not remove its user table. Remove the library from `shared_preload_libraries` and restart PostgreSQL afterward.

## Development and verification

The default and maintenance branch is **`v0.1.x`**. Version tags use `0.1.N`, without a `v` prefix. Do not move published tags.

```sh
cargo fmt --check
cargo test --locked
cargo clippy --all-targets --locked -- -D warnings
```

Build isolated PostgreSQL installations from official source archives and run real database tests:

```sh
python3 -m venv /tmp/guard-venv
/tmp/guard-venv/bin/pip install 'psycopg[binary]>=3.2,<4'
scripts/build-postgres-matrix.sh 12.22 13.23 14.25 15.20 16.16
PG_GUARD_PYTHON=/tmp/guard-venv/bin/python \
    scripts/test-installed.sh /tmp/pg-dml-guard-matrix/12.22/install/bin/pg_config
```

Repeat the last command for other versions. With no arguments, the build script builds PG 12–19; CI tests each major independently. The test script installs the extension and creates/cleans a temporary cluster. A root invocation uses the local `postgres` OS account; a non-root invocation needs write access to the PG installation. The installation must include `contrib/pg_stat_statements`.

The 51 integration scenarios include rollback, N+1 interruption, roles, CTEs, triggers, savepoints, partitions, temporary tables, foreign-table rejection, deferred triggers, UPSERT/MERGE, prepared statements, rule changes, uninstall, preload checks, and Hook chaining. PG 12–14 skip the two MERGE scenarios.

For performance measurements, use an isolated preloaded PG instance. The script creates uniquely named temporary databases and a role, then removes them:

```sh
PG_GUARD_DSN='host=/tmp port=5616 user=postgres dbname=postgres' \
    /tmp/guard-venv/bin/python scripts/benchmark.py --output /tmp/benchmark.json
```

It compares a database without the extension, no matching rule, an allowed operation, and rejection at row 101, reporting latency, throughput, and WAL.

### Automated releases

On `v0.1.x`, update the Cargo version, control default version, versioned SQL (including upgrade scripts for existing installations), and `docs/releases/0.1.N.md`. Wait for branch CI to pass, then push an annotated tag:

```sh
git tag -a 0.1.N -m 'Release 0.1.N'
git push origin 0.1.N
```

The tag must match the code version and reference a commit on `v0.1.x`. The workflow runs Rust checks and the PG 12–19 test matrix before publishing 8 binary packages, a source package, and SHA256 checksums. It uses `GITHUB_TOKEN` without an extra personal token. Published releases are not overwritten; failed draft uploads can be retried by rerunning that tag's workflow.

## License

[MIT](LICENSE)
