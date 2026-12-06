-- Install the 0.1.1 shared library and restart PostgreSQL before this upgrade.
CREATE FUNCTION dml_guard.ensure_always(regclass,text) RETURNS void
AS 'MODULE_PATHNAME', 'guard_ensure_always' LANGUAGE C STRICT;
REVOKE ALL ON FUNCTION dml_guard.ensure_always(regclass,text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION dml_guard.install_triggers() RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE r record; spec record; BEGIN
 FOR r IN SELECT role_oid FROM dml_guard.rules LOOP
  IF NOT EXISTS(SELECT FROM pg_policy WHERE polrelid='dml_guard.rules'::regclass AND polname='role_'||r.role_oid::text) THEN
   EXECUTE format('CREATE POLICY %I ON dml_guard.rules TO %I USING (false)', 'role_'||r.role_oid::text, pg_get_userbyid(r.role_oid));
  END IF;
 END LOOP;
 FOR r IN
  SELECT c.oid, c.relkind, n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE c.relkind IN ('r','p')
    AND n.nspname NOT IN ('pg_catalog','information_schema','dml_guard')
    AND n.nspname NOT LIKE 'pg_toast%' AND NOT pg_is_other_temp_schema(n.oid)
    AND NOT EXISTS (SELECT FROM pg_depend d JOIN pg_extension e ON e.oid=d.refobjid
      WHERE d.classid='pg_class'::regclass AND d.objid=c.oid
        AND d.refclassid='pg_extension'::regclass AND d.deptype='e' AND e.extname='timescaledb')
  ORDER BY (c.relkind='p') DESC,c.oid
 LOOP
  FOR spec IN SELECT * FROM (VALUES
   ('pg_dml_guard_mark','BEFORE UPDATE','dml_guard.mark_update()',''),
   ('pg_dml_guard_update','AFTER UPDATE','dml_guard.noop()','WHEN (dml_guard.count_row(0, OLD.tableoid, OLD.ctid))'),
   ('pg_dml_guard_delete','AFTER DELETE','dml_guard.noop()','WHEN (dml_guard.count_row(1, OLD.tableoid, OLD.ctid))'),
   ('pg_dml_guard_insert','AFTER INSERT','dml_guard.noop()','WHEN (dml_guard.count_row(2, NEW.tableoid, NEW.ctid))')
  ) AS s(name,event,fn,cond)
  LOOP
   IF spec.name='pg_dml_guard_mark' AND r.relkind='p' THEN CONTINUE; END IF;
   IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid=r.oid AND tgname=spec.name) THEN
    EXECUTE format('CREATE TRIGGER %I %s ON %I.%I FOR EACH ROW %s EXECUTE PROCEDURE %s',spec.name,spec.event,r.nspname,r.relname,spec.cond,spec.fn);
   END IF;
  END LOOP;
 END LOOP;
 -- Repair each physical trigger, including chunks, without unsupported hypertable ALTER TABLE.
 FOR r IN SELECT c.oid,t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE t.tgname IN ('pg_dml_guard_mark','pg_dml_guard_update','pg_dml_guard_delete','pg_dml_guard_insert')
   AND t.tgenabled <> 'A' AND NOT pg_is_other_temp_schema(n.oid)
 LOOP
  PERFORM dml_guard.ensure_always(r.oid::regclass,r.tgname::text);
 END LOOP;
END$$;
REVOKE ALL ON FUNCTION dml_guard.install_triggers() FROM PUBLIC;


SELECT dml_guard.install_triggers();
