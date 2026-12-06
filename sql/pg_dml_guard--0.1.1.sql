CREATE SCHEMA dml_guard;
REVOKE ALL ON SCHEMA dml_guard FROM PUBLIC;
GRANT USAGE ON SCHEMA dml_guard TO PUBLIC;
CREATE FUNCTION dml_guard.require_preload() RETURNS void
AS 'MODULE_PATHNAME', 'guard_require_preload' LANGUAGE C;
SELECT dml_guard.require_preload();
CREATE TABLE dml_guard.rules (
 role_oid oid PRIMARY KEY,
 max_update_rows bigint CHECK(max_update_rows >= 0),
 max_delete_rows bigint CHECK(max_delete_rows >= 0),
 CHECK(max_update_rows IS NOT NULL OR max_delete_rows IS NOT NULL)
);
-- Export policies by role name through list_limits(); see README backup instructions.
CREATE FUNCTION dml_guard.is_member(oid,oid) RETURNS boolean
AS 'MODULE_PATHNAME', 'guard_is_member' LANGUAGE C STABLE STRICT PARALLEL UNSAFE;
CREATE FUNCTION dml_guard.count_row(integer,oid,tid) RETURNS boolean
AS 'MODULE_PATHNAME', 'guard_count' LANGUAGE C VOLATILE STRICT PARALLEL UNSAFE;
CREATE FUNCTION dml_guard.mark_update() RETURNS trigger
AS 'MODULE_PATHNAME', 'guard_marker' LANGUAGE C;
CREATE FUNCTION dml_guard.noop() RETURNS trigger
AS 'MODULE_PATHNAME', 'guard_noop' LANGUAGE C;

CREATE FUNCTION dml_guard.set_limits(target regrole, max_update_rows bigint DEFAULT NULL, max_delete_rows bigint DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname=current_user AND rolsuper) THEN
  RAISE EXCEPTION 'pg_dml_guard: only superusers may manage rules' USING ERRCODE='42501';
 END IF;
 IF target IS NULL OR NOT EXISTS(SELECT FROM pg_roles WHERE oid=target::oid) THEN
  RAISE EXCEPTION 'role does not exist' USING ERRCODE='42704';
 END IF;
 INSERT INTO dml_guard.rules VALUES(target, max_update_rows, max_delete_rows)
 ON CONFLICT(role_oid) DO UPDATE SET max_update_rows=EXCLUDED.max_update_rows, max_delete_rows=EXCLUDED.max_delete_rows;
 -- A real policy provides PostgreSQL-managed cross-database role dependencies.
 -- RLS remains disabled; this policy does not grant data access.
 IF NOT EXISTS(SELECT FROM pg_policy WHERE polrelid='dml_guard.rules'::regclass AND polname='role_'||target::oid::text) THEN
  EXECUTE format('CREATE POLICY %I ON dml_guard.rules TO %I USING (false)', 'role_'||target::oid::text, pg_get_userbyid(target::oid));
 END IF;
END$$;
CREATE FUNCTION dml_guard.remove_limits(target regrole) RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname=current_user AND rolsuper) THEN
  RAISE EXCEPTION 'pg_dml_guard: only superusers may manage rules' USING ERRCODE='42501';
 END IF;
 DELETE FROM dml_guard.rules WHERE role_oid=target::oid;
 EXECUTE format('DROP POLICY IF EXISTS %I ON dml_guard.rules','role_'||target::oid::text);
END$$;
REVOKE ALL ON FUNCTION dml_guard.set_limits(regrole,bigint,bigint), dml_guard.remove_limits(regrole) FROM PUBLIC;
GRANT SELECT ON dml_guard.rules TO PUBLIC;
CREATE FUNCTION dml_guard.list_limits()
RETURNS TABLE(role_name regrole, max_update_rows bigint, max_delete_rows bigint)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
 SELECT role_oid::regrole,max_update_rows,max_delete_rows FROM dml_guard.rules
 WHERE EXISTS(SELECT FROM pg_roles WHERE rolname=current_user AND rolsuper)
    OR dml_guard.is_member((SELECT oid FROM pg_roles WHERE rolname=session_user),role_oid)
    OR dml_guard.is_member((SELECT oid FROM pg_roles WHERE rolname=current_user),role_oid)
$$;
CREATE FUNCTION dml_guard.effective_limits()
RETURNS TABLE(max_update_rows bigint,max_delete_rows bigint)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
 SELECT min(max_update_rows),min(max_delete_rows) FROM dml_guard.rules
 WHERE dml_guard.is_member((SELECT oid FROM pg_roles WHERE rolname=session_user),role_oid)
    OR dml_guard.is_member((SELECT oid FROM pg_roles WHERE rolname=current_user),role_oid)
$$;

CREATE FUNCTION dml_guard.export_rules() RETURNS SETOF text
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
 SELECT format('SELECT dml_guard.set_limits(%L::regrole, %s, %s);',
 role_oid::regrole::text,coalesce(max_update_rows::text,'NULL'),coalesce(max_delete_rows::text,'NULL'))
 FROM dml_guard.rules ORDER BY role_oid
$$;
REVOKE ALL ON FUNCTION dml_guard.export_rules() FROM PUBLIC;

CREATE FUNCTION dml_guard.ensure_always(regclass,text) RETURNS void
AS 'MODULE_PATHNAME', 'guard_ensure_always' LANGUAGE C STRICT;
REVOKE ALL ON FUNCTION dml_guard.ensure_always(regclass,text) FROM PUBLIC;

CREATE FUNCTION dml_guard.install_triggers() RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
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

CREATE FUNCTION dml_guard.prepare_attach(target regclass) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE t record; BEGIN
 FOR t IN SELECT oid,tgname FROM pg_trigger WHERE tgrelid=target
  AND tgname IN ('pg_dml_guard_update','pg_dml_guard_delete','pg_dml_guard_insert')
 LOOP
  IF EXISTS(SELECT FROM pg_depend d JOIN pg_extension e ON e.oid=d.refobjid
    WHERE d.classid='pg_trigger'::regclass AND d.objid=t.oid AND d.refclassid='pg_extension'::regclass AND e.extname='pg_dml_guard' AND d.deptype='e') THEN
   EXECUTE format('ALTER EXTENSION pg_dml_guard DROP TRIGGER %I ON %s', t.tgname,target);
  END IF;
  EXECUTE format('DROP TRIGGER %I ON %s',t.tgname,target);
 END LOOP;
END$$;
REVOKE ALL ON FUNCTION dml_guard.prepare_attach(regclass) FROM PUBLIC;

CREATE FUNCTION dml_guard.ddl() RETURNS event_trigger
AS 'MODULE_PATHNAME', 'guard_ddl' LANGUAGE C SECURITY DEFINER SET search_path=pg_catalog;
REVOKE ALL ON FUNCTION dml_guard.ddl() FROM PUBLIC;
CREATE EVENT TRIGGER pg_dml_guard_ddl ON ddl_command_end
WHEN TAG IN ('CREATE TABLE','CREATE TABLE AS','SELECT INTO','ALTER TABLE','CREATE TRIGGER','ALTER TRIGGER','DROP TRIGGER','IMPORT FOREIGN SCHEMA','DROP OWNED')
EXECUTE PROCEDURE dml_guard.ddl();
SELECT dml_guard.install_triggers();
