"""Real TimescaleDB 2.14.2 / PostgreSQL 16.2 row-budget contract tests."""
import os
import unittest
import psycopg
from psycopg import sql

DSN = os.environ['PG_GUARD_DSN']
GUARDS = ['pg_dml_guard_mark', 'pg_dml_guard_update', 'pg_dml_guard_delete', 'pg_dml_guard_insert']

class TimescaleGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(DSN, autocommit=True)
        assert cls.admin.info.server_version == 160002
        cls.admin.execute('CREATE EXTENSION IF NOT EXISTS timescaledb')
        cls.admin.execute('CREATE EXTENSION IF NOT EXISTS pg_stat_statements')
        assert cls.admin.execute("SELECT extversion FROM pg_extension WHERE extname='timescaledb'").fetchone()[0] == '2.14.2'
        cls.admin.execute('CREATE ROLE ts_guard_app LOGIN')
        cls.admin.execute('CREATE SCHEMA ts_existing AUTHORIZATION ts_guard_app')
        with psycopg.connect(DSN, user='ts_guard_app', autocommit=True) as app:
            app.execute('CREATE TABLE ts_existing.metrics(ts timestamptz NOT NULL,id int,n int,PRIMARY KEY(ts,id))')
            app.execute("SELECT create_hypertable('ts_existing.metrics','ts',chunk_time_interval=>INTERVAL '1 day')")
            cls.seed(app,'ts_existing.metrics')
        # The hypertable and two chunks predate our extension installation.
        cls.admin.execute('CREATE EXTENSION pg_dml_guard')
        assert cls.admin.execute("SELECT extversion FROM pg_extension WHERE extname='pg_dml_guard'").fetchone()[0]=='0.1.1'

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    @staticmethod
    def seed(conn,table):
        conn.execute(sql.SQL("INSERT INTO {} SELECT '2024-01-01 UTC'::timestamptz + ((i-1)/6)*INTERVAL '1 day' + ((i-1)%6)*INTERVAL '1 hour', i, 0 FROM generate_series(1,12)i").format(sql.Identifier(*table.split('.'))))

    def setUp(self):
        self.admin.execute('DROP SCHEMA IF EXISTS ts_case CASCADE')
        self.admin.execute('CREATE SCHEMA ts_case AUTHORIZATION ts_guard_app')
        self.admin.execute("SELECT dml_guard.set_limits('ts_guard_app',5,5)")
        self.admin.execute('DELETE FROM ts_existing.metrics')
        self.seed(self.admin,'ts_existing.metrics')
        self.app=psycopg.connect(DSN,user='ts_guard_app',autocommit=True)
        self.app.execute('CREATE TABLE ts_case.side(id int PRIMARY KEY,n int)')
        self.app.execute('INSERT INTO ts_case.side SELECT i,0 FROM generate_series(1,12)i')

    def tearDown(self):
        self.app.close()

    def denied(self,statement,states=('54000',)):
        with self.assertRaises(psycopg.Error) as caught:
            self.app.execute(statement)
        self.assertIn(caught.exception.sqlstate,states)
        return str(caught.exception)

    def snapshot(self,table='ts_existing.metrics'):
        return self.admin.execute(sql.SQL('SELECT * FROM {} ORDER BY ts,id').format(sql.Identifier(*table.split('.')))).fetchall()

    def chunks(self,table='ts_existing.metrics'):
        return [r[0] for r in self.admin.execute("SELECT show_chunks(%s::regclass)::text",(table,)).fetchall()]

    def assert_protected(self,table):
        names=self.admin.execute("SELECT tgname,tgenabled FROM pg_trigger WHERE tgrelid=%s::regclass AND tgname=ANY(%s) ORDER BY tgname",(table,GUARDS)).fetchall()
        self.assertEqual(names,[(name,'A') for name in sorted(GUARDS)],table)

    def create_hyper(self):
        self.app.execute('CREATE TABLE ts_case.metrics(ts timestamptz NOT NULL,id int,n int,PRIMARY KEY(ts,id))')
        self.app.execute("SELECT create_hypertable('ts_case.metrics','ts',chunk_time_interval=>INTERVAL '1 day')")
        self.seed(self.app,'ts_case.metrics')
        return 'ts_case.metrics'

    def test_existing_hypertable_and_chunks_always_enabled(self):
        self.assert_protected('ts_existing.metrics')
        self.assertEqual(len(self.chunks()),2)
        for chunk in self.chunks(): self.assert_protected(chunk)

    def test_new_hypertable_and_internal_chunk_creation(self):
        table=self.create_hyper()
        self.assert_protected(table)
        for chunk in self.chunks(table): self.assert_protected(chunk)
        # This INSERT creates a future chunk without user-level CREATE TABLE.
        self.app.execute("INSERT INTO ts_case.metrics VALUES('2024-02-01 UTC',100,0)")
        self.assertEqual(len(self.chunks(table)),3)
        for chunk in self.chunks(table): self.assert_protected(chunk)
        self.denied('UPDATE ts_case.metrics SET n=1 WHERE id<=6')
        self.assertEqual(self.admin.execute('SELECT sum(n) FROM ts_case.metrics').fetchone()[0],0)

    def test_existing_update_exact_five(self):
        self.assertEqual(self.app.execute('UPDATE ts_existing.metrics SET n=1 WHERE id<=5').rowcount,5)

    def test_existing_update_six_rolls_back(self):
        before=self.snapshot()
        self.assertIn('rows: 6',self.denied('UPDATE ts_existing.metrics SET n=1 WHERE id<=6'))
        self.assertEqual(self.snapshot(),before)

    def test_existing_delete_exact_five(self):
        self.assertEqual(self.app.execute('DELETE FROM ts_existing.metrics WHERE id<=5').rowcount,5)

    def test_existing_delete_six_rolls_back(self):
        before=self.snapshot()
        self.denied('DELETE FROM ts_existing.metrics WHERE id<=6')
        self.assertEqual(self.snapshot(),before)

    def test_new_update_and_delete_boundaries(self):
        self.create_hyper()
        self.assertEqual(self.app.execute('UPDATE ts_case.metrics SET n=1 WHERE id<=5').rowcount,5)
        before=self.snapshot('ts_case.metrics')
        self.denied('UPDATE ts_case.metrics SET n=2 WHERE id<=6')
        self.assertEqual(self.snapshot('ts_case.metrics'),before)
        self.denied('DELETE FROM ts_case.metrics WHERE id<=6')
        self.assertEqual(self.snapshot('ts_case.metrics'),before)
        self.assertEqual(self.app.execute('DELETE FROM ts_case.metrics WHERE id<=5').rowcount,5)

    def test_direct_chunk_update_and_delete(self):
        chunk=self.chunks()[0]
        quoted=sql.Identifier(*chunk.split('.')).as_string(self.app)
        self.assertEqual(self.app.execute(f'UPDATE {quoted} SET n=1 WHERE id<=5').rowcount,5)
        before=self.snapshot()
        self.denied(f'UPDATE {quoted} SET n=2')
        self.assertEqual(self.snapshot(),before)
        self.denied(f'DELETE FROM {quoted}')
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.app.execute(f'DELETE FROM {quoted} WHERE id<=5').rowcount,5)

    def test_ordinary_table_update_delete(self):
        self.assert_protected('ts_case.side')
        self.assertEqual(self.app.execute('UPDATE ts_case.side SET n=1 WHERE id<=5').rowcount,5)
        before=self.admin.execute('SELECT * FROM ts_case.side ORDER BY id').fetchall()
        self.denied('UPDATE ts_case.side SET n=2 WHERE id<=6')
        self.assertEqual(self.admin.execute('SELECT * FROM ts_case.side ORDER BY id').fetchall(),before)
        self.denied('DELETE FROM ts_case.side WHERE id<=6')
        self.assertEqual(self.admin.execute('SELECT * FROM ts_case.side ORDER BY id').fetchall(),before)
        self.assertEqual(self.app.execute('DELETE FROM ts_case.side WHERE id<=5').rowcount,5)

    def test_cross_chunk_update_budget(self):
        self.assertEqual(self.app.execute('UPDATE ts_existing.metrics SET n=1 WHERE id IN (1,2,7,8,9)').rowcount,5)
        before=self.snapshot()
        self.denied('UPDATE ts_existing.metrics SET n=2 WHERE id IN (1,2,3,7,8,9)')
        self.assertEqual(self.snapshot(),before)

    def test_cross_chunk_delete_budget(self):
        before=self.snapshot()
        self.denied('DELETE FROM ts_existing.metrics WHERE id IN (1,2,3,7,8,9)')
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.app.execute('DELETE FROM ts_existing.metrics WHERE id IN (1,2,7,8,9)').rowcount,5)

    def test_cte_cross_chunk_update_total(self):
        before=self.snapshot()
        self.denied('WITH a AS (UPDATE ts_existing.metrics SET n=1 WHERE id IN (1,2,7) RETURNING id) UPDATE ts_existing.metrics SET n=1 WHERE id IN (3,8,9)')
        self.assertEqual(self.snapshot(),before)

    def test_cte_cross_chunk_delete_total(self):
        before=self.snapshot()
        self.denied('WITH a AS (DELETE FROM ts_existing.metrics WHERE id IN (1,2,7) RETURNING id) DELETE FROM ts_existing.metrics WHERE id IN (3,8,9)')
        self.assertEqual(self.snapshot(),before)

    def install_side_trigger(self,operation,count):
        if operation=='UPDATE':
            body=f'UPDATE ts_case.side SET n=n+1 WHERE id<={count};'
        else:
            body=f'DELETE FROM ts_case.side WHERE id<={count};'
        self.app.execute(f'CREATE FUNCTION ts_case.side_effect() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN {body} RETURN NULL; END$$')
        self.app.execute(f'CREATE TRIGGER side_effect AFTER {operation} ON ts_existing.metrics FOR EACH ROW EXECUTE PROCEDURE ts_case.side_effect()')

    def test_update_trigger_five_combined(self):
        self.install_side_trigger('UPDATE',4)
        self.app.execute('UPDATE ts_existing.metrics SET n=1 WHERE id=1')
        self.assertEqual(self.admin.execute('SELECT sum(n) FROM ts_case.side').fetchone()[0],4)

    def test_update_trigger_six_combined_rolls_back(self):
        self.install_side_trigger('UPDATE',5)
        before=self.snapshot()
        self.denied('UPDATE ts_existing.metrics SET n=1 WHERE id=1')
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.admin.execute('SELECT sum(n) FROM ts_case.side').fetchone()[0],0)

    def test_delete_trigger_five_combined(self):
        self.install_side_trigger('DELETE',4)
        self.app.execute('DELETE FROM ts_existing.metrics WHERE id=1')
        self.assertEqual(self.admin.execute('SELECT count(*) FROM ts_case.side').fetchone()[0],8)

    def test_delete_trigger_six_combined_rolls_back(self):
        self.install_side_trigger('DELETE',5)
        before=self.snapshot()
        self.denied('DELETE FROM ts_existing.metrics WHERE id=1')
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.admin.execute('SELECT count(*) FROM ts_case.side').fetchone()[0],12)

    def test_cannot_disable_drop_or_replace_guards(self):
        tables=['ts_existing.metrics',self.chunks()[0],'ts_case.side']
        for table in tables:
            quoted=sql.Identifier(*table.split('.')).as_string(self.app)
            for command in [f'ALTER TABLE {quoted} DISABLE TRIGGER pg_dml_guard_update',f'ALTER TABLE {quoted} DISABLE TRIGGER USER',f'ALTER TABLE {quoted} DISABLE TRIGGER ALL',f'ALTER TABLE {quoted} ENABLE REPLICA TRIGGER pg_dml_guard_update',f'DROP TRIGGER pg_dml_guard_update ON {quoted}']:
                self.denied(command,('42501','0A000'))
            self.assert_protected(table)
        self.denied('UPDATE ts_existing.metrics SET n=1 WHERE id<=6')
        self.denied("SELECT dml_guard.ensure_always('ts_existing.metrics','pg_dml_guard_update')",('42501',))

    def test_replica_mode_still_guarded(self):
        self.admin.execute('SET session_replication_role=replica')
        self.admin.execute('SET ROLE ts_guard_app')
        try:
            with self.assertRaises(psycopg.errors.ProgramLimitExceeded):
                self.admin.execute('UPDATE ts_existing.metrics SET n=1 WHERE id<=6')
        finally:
            self.admin.execute('RESET ROLE');self.admin.execute('RESET session_replication_role')
        self.assertEqual(self.admin.execute('SELECT sum(n) FROM ts_existing.metrics').fetchone()[0],0)

    def test_compressed_chunk_update_delete_are_guarded(self):
        table=self.create_hyper()
        self.app.execute("ALTER TABLE ts_case.metrics SET (timescaledb.compress,timescaledb.compress_segmentby='id')")
        for chunk in self.chunks(table):
            self.app.execute("SELECT compress_chunk(%s::regclass)",(chunk,))
        before=self.snapshot(table)
        self.denied('UPDATE ts_case.metrics SET n=1 WHERE id<=6')
        self.assertEqual(self.snapshot(table),before)
        self.assertEqual(self.app.execute('UPDATE ts_case.metrics SET n=1 WHERE id<=5').rowcount,5)
        before=self.snapshot(table)
        self.denied('DELETE FROM ts_case.metrics WHERE id<=6')
        self.assertEqual(self.snapshot(table),before)
        self.assertEqual(self.app.execute('DELETE FROM ts_case.metrics WHERE id<=5').rowcount,5)

    def test_timescale_metadata_not_business_rows(self):
        count=self.admin.execute("SELECT count(*) FROM pg_trigger t JOIN pg_depend d ON d.classid='pg_class'::regclass AND d.objid=t.tgrelid JOIN pg_extension e ON e.oid=d.refobjid WHERE d.refclassid='pg_extension'::regclass AND d.deptype='e' AND e.extname='timescaledb' AND t.tgname=ANY(%s)",(GUARDS,)).fetchone()[0]
        self.assertEqual(count,0)

    def test_pg_stat_statements_chain(self):
        self.app.execute('UPDATE ts_existing.metrics SET n=1 WHERE id=1')
        self.assertGreater(self.admin.execute("SELECT count(*) FROM pg_stat_statements WHERE query LIKE 'UPDATE ts_existing.metrics SET n=%'").fetchone()[0],0)

if __name__=='__main__':
    unittest.main(verbosity=2)
