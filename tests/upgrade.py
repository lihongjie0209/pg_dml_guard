"""Upgrade from the immutable 0.1.0 SQL objects using the newly loaded library."""
import os
import psycopg

DSN=os.environ['PG_GUARD_DSN']
with psycopg.connect(DSN,autocommit=True) as admin:
    admin.execute('CREATE DATABASE guard_upgrade_check')
    try:
        with psycopg.connect(DSN,dbname='guard_upgrade_check',autocommit=True) as conn:
            conn.execute("CREATE EXTENSION pg_dml_guard VERSION '0.1.0'")
            conn.execute('CREATE TABLE upgrade_rows(id int,n int)')
            conn.execute('INSERT INTO upgrade_rows SELECT i,0 FROM generate_series(1,6)i')
            conn.execute('GRANT ALL ON upgrade_rows TO guard_app')
            conn.execute("SELECT dml_guard.set_limits('guard_app',5,5)")
            conn.execute('ALTER EXTENSION pg_dml_guard UPDATE')
            version=conn.execute("SELECT extversion,default_version FROM pg_extension JOIN pg_available_extensions ON name=extname WHERE extname='pg_dml_guard'").fetchone()
            assert version[0]==version[1] and version[0]!='0.1.0'
            conn.execute('SET ROLE guard_app')
            assert conn.execute('SELECT * FROM dml_guard.effective_limits()').fetchone()==(5,5)
            assert conn.execute('UPDATE upgrade_rows SET n=1 WHERE id<=5').rowcount==5
            try:
                conn.execute('UPDATE upgrade_rows SET n=2')
                raise AssertionError('over-limit update unexpectedly succeeded after upgrade')
            except psycopg.errors.ProgramLimitExceeded:
                pass
            assert conn.execute('SELECT sum(n) FROM upgrade_rows').fetchone()==(5,)
        print('0.1.0 ->',version[0],'upgrade preserves rules and rollback behavior')
    finally:
        admin.execute('DROP DATABASE guard_upgrade_check')
