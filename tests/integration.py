"""Real server contract tests. Run against an isolated, preloaded database."""
import os
import unittest
import psycopg
from psycopg import sql

DSN = os.environ.get("PG_GUARD_DSN", "host=/tmp port=5616 user=postgres dbname=postgres")

class GuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(DSN, autocommit=True)
        cls.admin.execute("CREATE TABLE IF NOT EXISTS public.guard_preexisting(id int)")
        cls.admin.execute("INSERT INTO public.guard_preexisting SELECT generate_series(1,4)")
        cls.admin.execute("CREATE EXTENSION IF NOT EXISTS pg_dml_guard")
        for name in ("guard_app", "guard_group", "guard_tight", "guard_other"):
            if not cls.admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)).fetchone():
                cls.admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(name)))
        cls.admin.execute("GRANT guard_group, guard_tight, guard_other TO guard_app")
        cls.admin.execute("GRANT ALL ON public.guard_preexisting TO guard_app")

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        a = self.admin
        a.execute("DROP SCHEMA IF EXISTS guard_test CASCADE")
        a.execute("CREATE SCHEMA guard_test AUTHORIZATION guard_app")
        for name in ("guard_app", "guard_group", "guard_tight", "guard_other"):
            a.execute("SELECT dml_guard.remove_limits(%s::regrole)", (name,))
        a.execute("SELECT dml_guard.set_limits('guard_app',3,2)")
        a.execute("CREATE TABLE guard_test.t(id int PRIMARY KEY,n int DEFAULT 0)")
        a.execute("INSERT INTO guard_test.t SELECT i,0 FROM generate_series(1,10) i")
        a.execute("ALTER TABLE guard_test.t OWNER TO guard_app")
        self.app = psycopg.connect(DSN, user="guard_app", autocommit=True)
        self.app.execute("SET search_path=guard_test,public")

    def tearDown(self):
        self.app.close()

    def denied(self, query, state="54000"):
        with self.assertRaises(psycopg.Error) as caught:
            self.app.execute(query)
        self.assertEqual(caught.exception.sqlstate, state)
        return str(caught.exception)

    def test_existing_table_is_automatically_protected(self):
        self.denied("UPDATE public.guard_preexisting SET id=id+1")

    def test_exact_limit_and_zero_rows(self):
        self.assertEqual(self.app.execute("UPDATE t SET n=1 WHERE id<=3").rowcount, 3)
        self.assertEqual(self.app.execute("DELETE FROM t WHERE id<0").rowcount, 0)

    def test_excess_rolls_back(self):
        error = self.denied("UPDATE t SET n=1")
        self.assertIn("rows: 4", error)
        self.assertEqual(self.app.execute("SELECT sum(n) FROM t").fetchone()[0], 0)
        self.app.execute("UPDATE t SET n=1 WHERE id<=3")

    def test_delete_rollback(self):
        self.denied("DELETE FROM t")
        self.assertEqual(self.app.execute("SELECT count(*) FROM t").fetchone()[0], 10)
        self.assertEqual(self.app.execute("DELETE FROM t WHERE id<=2 RETURNING id").rowcount, 2)

    def test_update_returning(self):
        self.denied("UPDATE t SET n=1 WHERE id<=4 RETURNING id")

    def test_zero_and_unlimited(self):
        self.admin.execute("SELECT dml_guard.set_limits('guard_app',0,NULL)")
        self.denied("UPDATE t SET n=1 WHERE id=1")
        self.app.execute("DELETE FROM t")

    def test_no_matching_rule(self):
        self.admin.execute("SELECT dml_guard.remove_limits('guard_app')")
        self.assertEqual(self.app.execute("UPDATE t SET n=1").rowcount, 10)

    def test_membership_takes_minimum_per_operation(self):
        self.admin.execute("SELECT dml_guard.set_limits('guard_group',2,NULL)")
        self.admin.execute("SELECT dml_guard.set_limits('guard_tight',NULL,1)")
        self.assertEqual(self.app.execute("SELECT * FROM dml_guard.effective_limits()").fetchone(), (2,1))
        self.denied("UPDATE t SET n=1 WHERE id<=3")
        self.denied("DELETE FROM t WHERE id<=2")

    def test_set_role_cannot_relax_login(self):
        self.app.execute("SET ROLE guard_other")
        self.admin.execute("GRANT USAGE ON SCHEMA guard_test TO guard_other")
        self.admin.execute("GRANT ALL ON guard_test.t TO guard_other")
        self.denied("UPDATE t SET n=1")

    def test_security_definer(self):
        self.admin.execute("CREATE FUNCTION guard_test.definer() RETURNS void SECURITY DEFINER LANGUAGE sql AS 'UPDATE guard_test.t SET n=1'")
        self.denied("SELECT definer()")

    def test_cte_totals(self):
        self.denied("WITH a AS (UPDATE t SET n=1 WHERE id<=2 RETURNING *) UPDATE t SET n=1 WHERE id BETWEEN 3 AND 4")
        self.assertEqual(self.app.execute("SELECT sum(n) FROM t").fetchone()[0],0)

    def test_select_modifying_cte(self):
        self.denied("WITH a AS (DELETE FROM t WHERE id<=3 RETURNING *) SELECT * FROM a")

    def test_trigger_nested_totals(self):
        self.app.execute("CREATE TABLE other AS SELECT * FROM t")
        self.app.execute("CREATE FUNCTION nested() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN UPDATE guard_test.other SET n=1 WHERE id<=3; RETURN NEW; END$$")
        self.app.execute("CREATE TRIGGER nested AFTER UPDATE ON t FOR EACH ROW EXECUTE PROCEDURE nested()")
        self.denied("UPDATE t SET n=1 WHERE id=1")
        self.assertEqual(self.app.execute("SELECT sum(n) FROM other").fetchone()[0],0)

    def test_before_skip_not_counted(self):
        self.app.execute("CREATE FUNCTION skip() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN IF NEW.id>3 THEN RETURN NULL; END IF; RETURN NEW; END$$")
        self.app.execute("CREATE TRIGGER z_skip BEFORE UPDATE ON t FOR EACH ROW EXECUTE PROCEDURE skip()")
        self.assertEqual(self.app.execute("UPDATE t SET n=1").rowcount,3)

    def test_caught_error_still_rejects_outer_statement(self):
        self.app.execute("CREATE FUNCTION swallow() RETURNS void LANGUAGE plpgsql AS $$BEGIN BEGIN UPDATE guard_test.t SET n=1; EXCEPTION WHEN program_limit_exceeded THEN NULL; END; END$$")
        self.denied("SELECT swallow()")
        self.app.execute("UPDATE t SET n=2 WHERE id<=3")

    def test_do_independent_statements(self):
        self.app.execute("DO $$BEGIN UPDATE t SET n=1 WHERE id<=3; UPDATE t SET n=1 WHERE id BETWEEN 4 AND 6; END$$")

    def test_do_cannot_swallow_excess(self):
        self.denied("DO $$BEGIN BEGIN UPDATE t SET n=1; EXCEPTION WHEN program_limit_exceeded THEN NULL; END; END$$")

    def test_temporary_table(self):
        self.app.execute("CREATE TEMP TABLE tmp AS SELECT * FROM t")
        self.denied("UPDATE tmp SET n=1")

    def test_partition_update_and_movement(self):
        self.app.execute("CREATE TABLE p(id int,n int) PARTITION BY RANGE(id)")
        self.app.execute("CREATE TABLE p1 PARTITION OF p FOR VALUES FROM(0) TO(100)")
        self.app.execute("CREATE TABLE p2 PARTITION OF p FOR VALUES FROM(100) TO(200)")
        self.app.execute("INSERT INTO p SELECT i,0 FROM generate_series(1,10)i")
        self.app.execute("UPDATE p SET id=id+100 WHERE id<=3")
        self.denied("UPDATE p SET id=id+100 WHERE id BETWEEN 4 AND 7")
        self.assertEqual(self.app.execute("SELECT count(*) FROM p WHERE id>=100").fetchone()[0],3)
        self.denied("DELETE FROM p WHERE id<100")

    def test_inheritance(self):
        self.app.execute("CREATE TABLE child() INHERITS(t)")
        self.app.execute("INSERT INTO child SELECT i,0 FROM generate_series(11,14)i")
        self.denied("UPDATE t SET n=1 WHERE id>=11")

    def test_cascade(self):
        self.app.execute("CREATE TABLE parent(id int PRIMARY KEY)")
        self.app.execute("CREATE TABLE child(id int REFERENCES parent ON DELETE CASCADE)")
        self.app.execute("INSERT INTO parent VALUES(1)")
        self.app.execute("INSERT INTO child VALUES(1),(1)")
        self.denied("DELETE FROM parent")
        self.assertEqual(self.app.execute("SELECT count(*) FROM child").fetchone()[0],2)

    def test_upsert(self):
        self.denied("INSERT INTO t SELECT i,1 FROM generate_series(1,4)i ON CONFLICT(id) DO UPDATE SET n=1")

    def test_merge(self):
        if self.admin.info.server_version < 150000:
            self.skipTest("MERGE requires PG15")
        self.denied("MERGE INTO t USING (SELECT generate_series(1,4)id)s ON t.id=s.id WHEN MATCHED THEN UPDATE SET n=1")
        self.denied("MERGE INTO t USING (SELECT generate_series(1,3)id)s ON t.id=s.id WHEN MATCHED THEN DELETE")

    def test_merge_skipped_update_does_not_hide_delete(self):
        if self.admin.info.server_version < 150000:
            self.skipTest("MERGE requires PG15")
        self.admin.execute("SELECT dml_guard.set_limits('guard_app',3,0)")
        self.app.execute("CREATE FUNCTION skip() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RETURN NULL; END$$")
        self.app.execute("CREATE TRIGGER z_skip BEFORE UPDATE ON t FOR EACH ROW EXECUTE PROCEDURE skip()")
        self.denied("MERGE INTO t USING (VALUES(1,0),(1,1))s(id,action) ON t.id=s.id WHEN MATCHED AND s.action=0 THEN UPDATE SET n=1 WHEN MATCHED AND s.action=1 THEN DELETE")

    def test_prepared_reuse(self):
        self.app.execute("PREPARE upd(int) AS UPDATE t SET n=1 WHERE id<=$1")
        self.denied("EXECUTE upd(4)")
        self.app.execute("EXECUTE upd(3)")
        self.app.execute("EXECUTE upd(3)")

    def test_savepoint_recovery(self):
        self.app.autocommit=False
        self.app.execute("SAVEPOINT s")
        self.denied("DELETE FROM t")
        self.app.execute("ROLLBACK TO s")
        self.app.execute("DELETE FROM t WHERE id<=2")
        self.app.rollback()

    def test_truncate(self):
        self.denied("TRUNCATE t", "42501")

    def test_trigger_protection(self):
        self.denied("ALTER TABLE t DISABLE TRIGGER USER", "42501")
        self.denied("ALTER TABLE t DISABLE TRIGGER pg_dml_guard_update", "42501")
        self.denied("DROP TRIGGER pg_dml_guard_update ON t", "42501")
        self.denied("ALTER TRIGGER pg_dml_guard_update ON t RENAME TO gone", "42501")
        self.denied("UPDATE t SET n=1")

    def test_replica_role(self):
        self.admin.execute("SET session_replication_role=replica")
        try:
            self.admin.execute("SET ROLE guard_app")
            with self.assertRaises(psycopg.errors.ProgramLimitExceeded):
                self.admin.execute("UPDATE guard_test.t SET n=1")
        finally:
            self.admin.execute("RESET ROLE")
            self.admin.execute("RESET session_replication_role")

    def test_admin_only_configuration(self):
        self.denied("SELECT dml_guard.set_limits('guard_app',1000,1000)", "42501")
        self.denied("DELETE FROM dml_guard.rules", "42501")

    def test_rule_validation(self):
        for args in ((-1,2),(None,None)):
            with self.assertRaises(psycopg.errors.CheckViolation):
                self.admin.execute("SELECT dml_guard.set_limits('guard_app',%s,%s)",args)

    def test_role_dependency_and_rename(self):
        self.admin.execute("CREATE ROLE guard_disposable")
        try:
            self.admin.execute("SELECT dml_guard.set_limits('guard_disposable',1,1)")
            with self.assertRaises(psycopg.errors.DependentObjectsStillExist):
                self.admin.execute("DROP ROLE guard_disposable")
            self.admin.execute("ALTER ROLE guard_disposable RENAME TO guard_renamed")
            self.admin.execute("SELECT dml_guard.remove_limits('guard_renamed')")
            self.admin.execute("DROP ROLE guard_renamed")
        finally:
            self.admin.execute("DROP ROLE IF EXISTS guard_disposable")

    def test_probe_confirms_early_interruption(self):
        self.app.execute("CREATE SEQUENCE probe")
        self.app.execute("CREATE FUNCTION probe() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN PERFORM nextval('guard_test.probe'); RETURN NEW; END$$")
        self.app.execute("CREATE TRIGGER a_probe BEFORE UPDATE ON t FOR EACH ROW EXECUTE PROCEDURE probe()")
        self.denied("UPDATE t SET n=1")
        self.assertEqual(self.app.execute("SELECT last_value FROM probe").fetchone()[0],4)

    def test_explain_only(self):
        self.app.execute("EXPLAIN UPDATE t SET n=1")
        self.denied("EXPLAIN ANALYZE UPDATE t SET n=1")

    def test_foreign_table_rejected_before_fdw(self):
        self.admin.execute("CREATE FOREIGN DATA WRAPPER guard_stub")
        self.admin.execute("CREATE SERVER guard_stub FOREIGN DATA WRAPPER guard_stub")
        try:
            self.admin.execute("CREATE FOREIGN TABLE guard_test.ft(id int) SERVER guard_stub")
            self.admin.execute("GRANT ALL ON guard_test.ft TO guard_app")
            self.denied("DELETE FROM ft", "0A000")
            self.denied("UPDATE ft SET id=2", "0A000")
        finally:
            self.admin.execute("DROP SERVER guard_stub CASCADE")
            self.admin.execute("DROP FOREIGN DATA WRAPPER guard_stub")

    def test_procedure_internal_commit_forbidden(self):
        self.app.execute("CREATE PROCEDURE commits() LANGUAGE plpgsql AS $$BEGIN UPDATE t SET n=1 WHERE id=1; COMMIT; END$$")
        self.denied("CALL commits()", "2D000")
        self.assertEqual(self.app.execute("SELECT sum(n) FROM t").fetchone()[0],0)

    def test_deferred_trigger_enforced_at_commit(self):
        self.app.execute("CREATE FUNCTION deferred() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN UPDATE guard_test.t SET n=n+1 WHERE id<=2; RETURN NEW; END$$")
        self.app.execute("CREATE CONSTRAINT TRIGGER deferred AFTER INSERT ON t DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE PROCEDURE deferred()")
        self.app.autocommit=False
        self.app.execute("INSERT INTO t VALUES(11,0),(12,0)")
        with self.assertRaises(psycopg.errors.ProgramLimitExceeded):
            self.app.commit()
        self.app.rollback()
        self.assertEqual(self.app.execute("SELECT sum(n) FROM t").fetchone()[0],0)

    def test_indirect_noinherit_membership(self):
        self.admin.execute("ALTER ROLE guard_app NOINHERIT")
        self.admin.execute("REVOKE guard_tight FROM guard_app")
        self.admin.execute("GRANT guard_tight TO guard_group")
        try:
            self.admin.execute("SELECT dml_guard.set_limits('guard_tight',1,1)")
            self.denied("UPDATE t SET n=1 WHERE id<=2")
        finally:
            self.admin.execute("ALTER ROLE guard_app INHERIT")
            self.admin.execute("REVOKE guard_tight FROM guard_group")
            self.admin.execute("GRANT guard_tight TO guard_app")

    def test_view_uses_underlying_rows(self):
        self.app.execute("CREATE VIEW v AS SELECT * FROM t")
        self.denied("UPDATE v SET n=1")

    def test_separate_function_calls_share_outer_budget(self):
        self.app.execute("CREATE FUNCTION two(lo int) RETURNS int LANGUAGE plpgsql AS $$BEGIN UPDATE guard_test.t SET n=1 WHERE id BETWEEN lo AND lo+1; RETURN 1; END$$")
        self.denied("SELECT two(1), two(3)")

    def test_equal_value_updates_count(self):
        self.denied("UPDATE t SET n=n WHERE id<=4")

    def test_rule_changes_seen_by_existing_connection(self):
        self.app.execute("UPDATE t SET n=1 WHERE id<=3")
        self.admin.execute("SELECT dml_guard.set_limits('guard_app',1,1)")
        self.denied("UPDATE t SET n=1 WHERE id<=2")

    def test_attached_existing_partition(self):
        self.app.execute("CREATE TABLE p(id int,n int) PARTITION BY RANGE(id)")
        self.app.execute("CREATE TABLE candidate(id int,n int)")
        self.app.execute("INSERT INTO candidate SELECT i,0 FROM generate_series(1,10)i")
        self.app.execute("ALTER TABLE p ATTACH PARTITION candidate FOR VALUES FROM(0) TO(100)")
        self.denied("UPDATE p SET n=1")

    def test_quoted_role_names(self):
        self.admin.execute('CREATE ROLE "Guard Role" LOGIN')
        try:
            self.admin.execute("SELECT dml_guard.set_limits(%s::regrole,1,1)", ('"Guard Role"',))
            self.admin.execute('GRANT USAGE ON SCHEMA guard_test TO "Guard Role"')
            self.admin.execute('GRANT ALL ON guard_test.t TO "Guard Role"')
            with psycopg.connect(DSN, user="Guard Role", autocommit=True) as quoted:
                self.assertEqual(quoted.execute("SELECT * FROM dml_guard.effective_limits()").fetchone(),(1,1))
                self.assertEqual(len(quoted.execute("SELECT * FROM dml_guard.list_limits()").fetchall()),1)
                with self.assertRaises(psycopg.errors.ProgramLimitExceeded):
                    quoted.execute("UPDATE guard_test.t SET n=1 WHERE id<=2")
            self.admin.execute("SELECT dml_guard.remove_limits(%s::regrole)", ('"Guard Role"',))
            self.admin.execute('DROP OWNED BY "Guard Role"')
        finally:
            self.admin.execute('DROP ROLE "Guard Role"')

    def test_drop_owned_keeps_rule_dependency(self):
        self.admin.execute("CREATE ROLE guard_disposable")
        try:
            self.admin.execute("SELECT dml_guard.set_limits('guard_disposable',1,1)")
            self.admin.execute("DROP OWNED BY guard_disposable")
            with self.assertRaises(psycopg.errors.DependentObjectsStillExist):
                self.admin.execute("DROP ROLE guard_disposable")
        finally:
            self.admin.execute("SELECT dml_guard.remove_limits('guard_disposable')")
            self.admin.execute("DROP ROLE guard_disposable")

    def test_pg_stat_statements_hook_chain(self):
        self.admin.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        self.app.execute("UPDATE t SET n=1 WHERE id=1")
        self.assertGreater(self.admin.execute("SELECT count(*) FROM pg_stat_statements WHERE query LIKE 'UPDATE t SET n=%'").fetchone()[0],0)

    def test_copy_insert_is_not_limited(self):
        with self.app.cursor().copy("COPY t(id,n) FROM STDIN") as copy:
            for i in range(11,21):
                copy.write_row((i,0))
        self.assertEqual(self.app.execute("SELECT count(*) FROM t").fetchone()[0],20)

    def test_update_delete_have_independent_budgets(self):
        self.app.execute("WITH a AS (UPDATE t SET n=1 WHERE id<=3 RETURNING id) DELETE FROM t WHERE id BETWEEN 4 AND 5")
        self.assertEqual(self.app.execute("SELECT sum(n),count(*) FROM t").fetchone(),(3,8))

    def test_partition_movement_does_not_consume_delete_budget(self):
        self.admin.execute("SELECT dml_guard.set_limits('guard_app',3,0)")
        self.app.execute("CREATE TABLE p(id int) PARTITION BY RANGE(id)")
        self.app.execute("CREATE TABLE p1 PARTITION OF p FOR VALUES FROM(0) TO(100)")
        self.app.execute("CREATE TABLE p2 PARTITION OF p FOR VALUES FROM(100) TO(200)")
        self.app.execute("INSERT INTO p VALUES(1),(2),(3)")
        self.app.execute("UPDATE p SET id=id+100")
        self.denied("DELETE FROM p WHERE id=101")

    def test_export_rules_uses_role_names(self):
        exported = self.admin.execute("SELECT * FROM dml_guard.export_rules()").fetchall()
        self.assertTrue(any("'guard_app'::regrole, 3, 2" in row[0] for row in exported))

    def test_unprotected_database(self):
        # Hook is cluster-wide, installation is per database.
        self.admin.execute("CREATE DATABASE guard_no_extension")
        try:
            with psycopg.connect(DSN, dbname="guard_no_extension",autocommit=True) as conn:
                self.assertEqual(conn.execute("SELECT 42").fetchone()[0],42)
        finally:
            self.admin.execute("DROP DATABASE guard_no_extension")

if __name__ == "__main__":
    unittest.main(verbosity=2)
