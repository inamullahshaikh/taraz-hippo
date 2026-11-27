-- =====================================================================
-- Checks for file 9 (the Buzz chat archive). Run as the database owner after 9_buzz.sql,
-- the buzz_archiver login and GRANT buzz_reader TO hippo_admin:
--   psql "$HIPPO_DB" -X -v ON_ERROR_STOP=1 -f 9_buzz_check.sql
-- It changes nothing (one transaction, rolled back). It ends with "buzz checks passed",
-- or stops at the first broken rule.
-- The rule today: the archiver writes buzz and nothing else; only Hippo admins read it.
-- When more readers are agreed, change the lists in 1 and 3.
-- =====================================================================
BEGIN;
-- run as postgres, so look only in pg_catalog (hippo_admin may create a schema named postgres); never wait on the archiver
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '2s';

DO $$
DECLARE bad text;
BEGIN
  IF (SELECT count(*) FROM pg_class WHERE relnamespace = 'buzz'::regnamespace AND relkind = 'r') <> 5 THEN
    RAISE EXCEPTION 'buzz should have 5 tables';
  END IF;

  -- 1. who may do what on the buzz tables
  WITH r(role) AS (VALUES ('buzz_archiver'), ('buzz_writer'), ('buzz_reader'), ('hippo_admin'),
                          ('hippo_write'), ('hippo_read'), ('bomtree_app'), ('bomtree_readonly')),
       p(priv) AS (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')),
       t AS (SELECT oid, relname FROM pg_class WHERE relnamespace = 'buzz'::regnamespace AND relkind = 'r')
  SELECT string_agg(format('%s %s %s', role, priv, relname), ', ') INTO bad
  FROM (SELECT role, priv, relname,
               has_schema_privilege(role, 'buzz', 'USAGE') AND has_table_privilege(role, t.oid, priv) AS allowed,
               CASE WHEN role IN ('buzz_archiver', 'buzz_writer') THEN priv <> 'TRUNCATE'
                    WHEN role IN ('buzz_reader', 'hippo_admin') THEN priv = 'SELECT'
                    ELSE false END AS wanted
        FROM r, p, t) x
  WHERE allowed <> wanted;
  IF bad IS NOT NULL THEN RAISE EXCEPTION 'buzz rights are wrong (allowed or refused against the rule): %', bad; END IF;

  -- 2. the archiver reaches no table outside buzz, may create nothing, and is a plain login
  SELECT string_agg(c.oid::regclass::text, ', ') INTO bad
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname NOT IN ('buzz', 'information_schema') AND n.nspname !~ '^pg_' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
    AND has_schema_privilege('buzz_archiver', n.oid, 'USAGE')
    AND (has_table_privilege('buzz_archiver', c.oid, 'SELECT') OR has_table_privilege('buzz_archiver', c.oid, 'INSERT')
         OR has_table_privilege('buzz_archiver', c.oid, 'UPDATE') OR has_table_privilege('buzz_archiver', c.oid, 'DELETE'));
  IF bad IS NOT NULL THEN RAISE EXCEPTION 'buzz_archiver reaches tables outside buzz: %', bad; END IF;
  SELECT string_agg(nspname, ', ') INTO bad FROM pg_namespace WHERE has_schema_privilege('buzz_archiver', oid, 'CREATE');
  IF bad IS NOT NULL OR has_database_privilege('buzz_archiver', current_database(), 'CREATE') THEN
    RAISE EXCEPTION 'buzz_archiver may create objects in: %', coalesce(bad, 'the database');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'buzz_archiver' AND rolcanlogin AND rolconnlimit BETWEEN 1 AND 20
                 AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN
    RAISE EXCEPTION 'buzz_archiver should be a plain login with a connection limit';
  END IF;

  -- 3. memberships: the archiver is only a writer, only hippo_admin reads, and nobody inherits through hippo_admin
  SELECT string_agg(format('%s in %s', u.rolname, g.rolname), ', ') INTO bad
  FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
  WHERE (g.rolname IN ('buzz_writer', 'buzz_reader', 'hippo_admin') OR u.rolname = 'buzz_archiver')
    AND (g.rolname, u.rolname) NOT IN (('buzz_writer', 'buzz_archiver'), ('buzz_reader', 'hippo_admin'));
  IF bad IS NOT NULL THEN RAISE EXCEPTION 'unexpected memberships: %', bad; END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('buzz_writer', 'buzz_reader') AND rolcanlogin) THEN
    RAISE EXCEPTION 'buzz_writer and buzz_reader must not log in';
  END IF;

  -- 4. the archiver's failed statements never copy chat text into the server log (Railway's logs)
  IF NOT EXISTS (SELECT 1 FROM pg_db_role_setting WHERE setrole = 'buzz_archiver'::regrole AND setdatabase = 0
                 AND setconfig @> ARRAY['log_min_error_statement=panic', 'log_error_verbosity=terse']) THEN
    RAISE EXCEPTION 'buzz_archiver log settings are missing';
  END IF;
END $$;

-- 5. the same, done for real
SET LOCAL ROLE buzz_archiver;
INSERT INTO buzz.channels (id, name, channel_type, visibility, created_at)
  VALUES ('00000000-0000-0000-0000-00000000c4ec', '__check__', 'stream', 'open', now());
INSERT INTO buzz.people (pubkey) VALUES ('__check__');
INSERT INTO buzz.messages (event_id, channel_id, kind, author_pubkey, content, tags, created_at)
  VALUES ('__check__', '00000000-0000-0000-0000-00000000c4ec', 9, '__check__', 'hello', '[]', now());
INSERT INTO buzz.message_edits (edit_event_id, message_id, content, created_at) VALUES ('__check__', '__check__', 'hello again', now());
INSERT INTO buzz.sync_state (name) VALUES ('__check__');
UPDATE buzz.messages SET content = NULL, deleted_at = now() WHERE event_id = '__check__';
DELETE FROM buzz.messages WHERE event_id = '__check__';
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM buzz.message_edits WHERE edit_event_id = '__check__') THEN
    RAISE EXCEPTION 'edits did not go with their message';
  END IF;
  BEGIN CREATE TABLE buzz.check_t (); RAISE EXCEPTION 'buzz_archiver created a table';
  EXCEPTION WHEN insufficient_privilege THEN NULL; END;
END $$;
RESET ROLE;

SET LOCAL ROLE hippo_admin;
DO $$ BEGIN
  PERFORM 1 FROM buzz.messages WHERE false;
  BEGIN DELETE FROM buzz.messages WHERE false; RAISE EXCEPTION 'hippo_admin may change buzz';
  EXCEPTION WHEN insufficient_privilege THEN NULL; END;
END $$;
RESET ROLE;

SET LOCAL ROLE hippo_read;
DO $$ BEGIN
  BEGIN PERFORM 1 FROM buzz.messages WHERE false; RAISE EXCEPTION 'hippo_read may read buzz';
  EXCEPTION WHEN insufficient_privilege THEN NULL; END;
END $$;
RESET ROLE;

\echo buzz checks passed
ROLLBACK;
