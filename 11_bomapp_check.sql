-- =====================================================================
-- Checks for file 11 (BOMapp). Run after 11_bomapp.sql and the bomapp login (its header), connected as that login
-- (bomapp and the password you gave it), NOT as postgres, as one query:
--   psql $env:BOMAPP_DB -X -v ON_ERROR_STOP=1 -c (Get-Content 11_bomapp_check.sql -Raw)
-- Why not as postgres: part 5 writes BOMTree tables, whose trigger functions and bomtree functions hippo_admin owns
-- and may rewrite, and those run as whoever fires them. A rewritten one could RESET ROLE in a postgres session and act
-- as superuser, which no ROLLBACK undoes. As bomapp it can do no more than BOMapp itself. Run as anyone else, it stops
-- at once. No double quotes in this file (see file 7).
-- It keeps nothing (one transaction, rolled back); like any rolled-back insert it uses up a few id numbers.
-- It prints PASS or FAIL for each check and ends with: bomapp checks passed. Any FAIL stops it with an error.
-- The rule: bomapp may do exactly what 11_bomapp.sql grants bomapp_app. When a later file changes that, change 2 and
-- 3 here.
-- =====================================================================
BEGIN;
-- look only in pg_catalog; never wait long
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '2s';

DO $$
DECLARE bad text; fails int := 0;
BEGIN
  -- the login that signed in (pg_stat_activity keeps it through SET ROLE and SET SESSION AUTHORIZATION)
  SELECT usename INTO bad FROM pg_stat_activity WHERE pid = pg_backend_pid();
  IF current_user <> 'bomapp' OR bad IS DISTINCT FROM 'bomapp' THEN
    RAISE EXCEPTION 'FAIL  run this file connected as the bomapp login, not as % (see its header)', bad;
  END IF;
  IF to_regnamespace('bomapp') IS NULL OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bomapp_app') THEN
    RAISE EXCEPTION 'FAIL  run 11_bomapp.sql first';
  END IF;

  -- 1. the roles: bomapp_app never logs in; bomapp is a plain login with a connection limit and the timeouts,
  --    and holds nothing but bomapp_app
  SELECT string_agg(rolname, ', ') INTO bad FROM pg_roles
  WHERE rolname IN ('bomapp', 'bomapp_app')
    AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls OR rolcanlogin <> (rolname = 'bomapp')
         OR (rolname = 'bomapp' AND NOT (rolinherit AND rolconnlimit BETWEEN 1 AND 20)));
  IF bad IS NULL THEN RAISE NOTICE 'PASS  bomapp_app never logs in; bomapp is a plain login with a connection limit';
  ELSE RAISE NOTICE 'FAIL  not plain, or the wrong login or limit: %', bad; fails := fails + 1; END IF;

  IF EXISTS (SELECT 1 FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole
             WHERE r.rolname = 'bomapp' AND s.setdatabase = 0
               AND s.setconfig @> ARRAY['statement_timeout=60s', 'lock_timeout=2s', 'idle_in_transaction_session_timeout=60s'])
  THEN RAISE NOTICE 'PASS  bomapp has the timeouts';
  ELSE RAISE NOTICE 'FAIL  bomapp lacks a timeout: ALTER ROLE bomapp SET ... (header of 11_bomapp.sql)'; fails := fails + 1;
  END IF;

  SELECT string_agg(format('%s in %s', u.rolname, g.rolname), ', ') INTO bad
  FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
  WHERE (g.rolname IN ('bomapp', 'bomapp_app') OR u.rolname IN ('bomapp', 'bomapp_app'))
    AND (g.rolname, u.rolname) <> ('bomapp_app', 'bomapp');
  IF bad IS NULL AND NOT (SELECT pg_has_role(oid, 'bomapp_app', 'USAGE') FROM pg_roles WHERE rolname = 'bomapp') THEN
    bad := 'bomapp is not IN ROLE bomapp_app';
  END IF;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  bomapp holds bomapp_app and nothing else; nobody else holds either';
  ELSE RAISE NOTICE 'FAIL  memberships: %', bad; fails := fails + 1; END IF;

  -- 2. BOMapp's schema and its 10 tables belong to postgres, so hippo_admin's default rights (file 6) never reach
  --    them, and no one but bomapp_app (and its login) may even look inside
  SELECT string_agg(problem, ', ') INTO bad FROM (
    SELECT 'schema bomapp belongs to ' || nspowner::regrole::text AS problem
    FROM pg_namespace WHERE nspname = 'bomapp' AND nspowner <> 'postgres'::regrole
    UNION ALL
    SELECT oid::regclass::text || ' belongs to ' || relowner::regrole::text
    FROM pg_class WHERE relnamespace = 'bomapp'::regnamespace AND relowner <> 'postgres'::regrole
    UNION ALL
    SELECT format('%s tables in bomapp, not 10', count(*))
    FROM pg_class WHERE relnamespace = 'bomapp'::regnamespace AND relkind = 'r' HAVING count(*) <> 10) s;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  schema bomapp and its 10 tables belong to postgres';
  ELSE RAISE NOTICE 'FAIL  %', bad; fails := fails + 1; END IF;

  SELECT string_agg(r, ', ') INTO bad
  FROM (SELECT rolname::text AS r FROM pg_roles
        WHERE NOT rolsuper AND rolname !~ '^pg_' AND NOT pg_has_role(oid, 'bomapp_app', 'USAGE')
        UNION ALL SELECT 'public') x
  WHERE has_schema_privilege(r, 'bomapp', 'USAGE');
  IF bad IS NULL THEN RAISE NOTICE 'PASS  no Hippo level, bomtree_app or PUBLIC can look into schema bomapp';
  ELSE RAISE NOTICE 'FAIL  these may look into schema bomapp: %', bad; fails := fails + 1; END IF;

  -- 3. what bomapp_app may do, and its login bomapp (which must hold nothing beyond bomapp_app), on every table and
  --    view of the database (anything not listed: nothing)
  WITH wanted(rel, privs) AS (VALUES
         ('bomtree.alternate_searches', 'SELECT INSERT'),
         ('bomtree.alternates',         'SELECT INSERT UPDATE'),
         ('bomtree.approvals',          'SELECT INSERT'),
         ('bomtree.attachments',        'SELECT INSERT DELETE'),
         ('bomtree.audit_log',          'SELECT INSERT'),
         ('bomtree.blocks',             'SELECT INSERT UPDATE DELETE'),
         ('bomtree.board_library',      'SELECT INSERT UPDATE'),
         ('bomtree.bom_lines',          'SELECT INSERT DELETE'),
         ('bomtree.bom_versions',       'SELECT INSERT UPDATE DELETE'),
         ('bomtree.boms',               'SELECT INSERT UPDATE'),
         ('bomtree.canvases',           'SELECT INSERT UPDATE'),
         ('bomtree.change_requests',    'SELECT INSERT UPDATE'),
         ('bomtree.comments',           'SELECT INSERT UPDATE DELETE'),
         ('bomtree.conversions',        'SELECT UPDATE'),
         ('bomtree.design_blocks',      'SELECT INSERT UPDATE'),
         ('bomtree.design_issues',      'SELECT INSERT UPDATE'),
         ('bomtree.design_nets',        'SELECT INSERT UPDATE DELETE'),
         ('bomtree.design_refs',        'SELECT INSERT UPDATE DELETE'),
         ('bomtree.families',           'SELECT INSERT UPDATE'),
         ('bomtree.imports',            'SELECT INSERT UPDATE'),
         ('bomtree.items',              'SELECT INSERT UPDATE'),
         ('bomtree.legacy_lines',       'SELECT'),
         ('bomtree.odoo_jobs',          'SELECT'),
         ('bomtree.old_tools',          'SELECT INSERT UPDATE'),
         ('bomtree.parts',              'SELECT INSERT UPDATE'),
         ('bomtree.placements',         'SELECT INSERT UPDATE DELETE'),
         ('bomtree.role_permissions',   'SELECT'),
         ('bomtree.roles',              'SELECT'),
         ('bomtree.user_roles',         'SELECT INSERT DELETE'),
         ('bomtree.v_where_used',       'SELECT'),
         ('hippo.users',                'SELECT INSERT UPDATE'),     -- INSERT and UPDATE of some columns only, see below
         ('hippo.writers',              'SELECT'),
         ('bomapp.comment_edits',       'SELECT INSERT UPDATE DELETE'),
         ('bomapp.family_settings',     'SELECT INSERT UPDATE DELETE'),
         ('bomapp.files',               'SELECT INSERT UPDATE'),
         ('bomapp.identities',          'SELECT INSERT UPDATE DELETE'),
         ('bomapp.odoo_cache',          'SELECT INSERT UPDATE DELETE'),
         ('bomapp.odoo_images',         'SELECT INSERT UPDATE DELETE'),
         ('bomapp.pnp_sources',         'SELECT INSERT UPDATE DELETE'),
         ('bomapp.sessions',            'SELECT INSERT UPDATE DELETE'),
         ('bomapp.settings',            'SELECT INSERT UPDATE DELETE'),
         ('bomapp.user_prefs',          'SELECT INSERT UPDATE DELETE')),
       p(priv) AS (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE'), ('REFERENCES'), ('TRIGGER'),
                          ('MAINTAIN')),
       who(rolname) AS (VALUES ('bomapp_app'), ('bomapp')),
       rels AS (SELECT c.oid, c.oid::regclass::text AS rel, c.relnamespace AS nsp
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'),
       x AS (SELECT who.rolname, r.rel, p.priv, coalesce(p.priv = ANY (string_to_array(w.privs, ' ')), false) AS wanted,
                    has_schema_privilege(who.rolname, r.nsp, 'USAGE')
                    AND CASE WHEN p.priv IN ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES')
                             THEN has_any_column_privilege(who.rolname, r.oid, p.priv)
                             ELSE has_table_privilege(who.rolname, r.oid, p.priv) END AS allowed
             FROM rels r CROSS JOIN p CROSS JOIN who LEFT JOIN wanted w ON w.rel = r.rel)
  SELECT string_agg(problem, ', ') INTO bad FROM (
    SELECT format('%s %s %s to %s', CASE WHEN allowed THEN 'allowed' ELSE 'refused' END, priv, rel, rolname) AS problem
    FROM x WHERE allowed <> wanted
    UNION ALL
    SELECT 'no table ' || rel FROM wanted WHERE to_regclass(rel) IS NULL) s;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  bomapp_app and bomapp have exactly the table rights of 11_bomapp.sql, and none elsewhere';
  ELSE RAISE NOTICE 'FAIL  table rights against the rule: %', bad; fails := fails + 1; END IF;

  -- people: add one (email, name) and rename one; never active, is_system, email or last_login_at
  SELECT string_agg(format('%s %s hippo.users.%s to %s', CASE WHEN allowed THEN 'allowed' ELSE 'refused' END, priv,
                           attname, rolname), ', ')
  INTO bad
  FROM (SELECT who.rolname, a.attname, p.priv, has_column_privilege(who.rolname, a.attrelid, a.attnum, p.priv) AS allowed,
               p.priv = 'SELECT' OR (p.priv = 'INSERT' AND a.attname IN ('email', 'name'))
               OR (p.priv = 'UPDATE' AND a.attname = 'name') AS wanted
        FROM pg_attribute a CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')) p(priv)
        CROSS JOIN (VALUES ('bomapp_app'), ('bomapp')) who(rolname)
        WHERE a.attrelid = 'hippo.users'::regclass AND a.attnum > 0 AND NOT a.attisdropped) x
  WHERE allowed <> wanted;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  hippo.users: reads all, adds (email, name), renames (name), nothing else';
  ELSE RAISE NOTICE 'FAIL  hippo.users column rights: %', bad; fails := fails + 1; END IF;

  SELECT string_agg(format('%s %s %s to %s', CASE WHEN allowed THEN 'allowed' ELSE 'refused' END, priv, seq, rolname),
                    ', ') INTO bad
  FROM (SELECT who.rolname, c.oid::regclass::text AS seq, p.priv,
               has_schema_privilege(who.rolname, c.relnamespace, 'USAGE')
               AND has_sequence_privilege(who.rolname, c.oid, p.priv) AS allowed,
               c.oid = 'bomtree.change_request_no_seq'::regclass AND p.priv = 'USAGE' AS wanted
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN (VALUES ('USAGE'), ('SELECT'), ('UPDATE')) p(priv)
        CROSS JOIN (VALUES ('bomapp_app'), ('bomapp')) who(rolname)
        WHERE c.relkind = 'S' AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') x
  WHERE allowed <> wanted;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  sequences: only USAGE on bomtree.change_request_no_seq';
  ELSE RAISE NOTICE 'FAIL  sequence rights: %', bad; fails := fails + 1; END IF;

  -- schemas: USAGE on bomtree, hippo and bomapp (public is everyone's); CREATE in no schema and not on the database
  SELECT string_agg(problem, ', ') INTO bad FROM (
    SELECT format('CREATE in schema %s to %s', n.nspname, who.rolname) AS problem
    FROM pg_namespace n CROSS JOIN (VALUES ('bomapp_app'), ('bomapp')) who(rolname)
    WHERE has_schema_privilege(who.rolname, n.oid, 'CREATE')
    UNION ALL
    SELECT format('%s on %s to %s', CASE WHEN has_schema_privilege(who.rolname, n.oid, 'USAGE') THEN 'USAGE'
                                         ELSE 'no USAGE' END, n.nspname, who.rolname)
    FROM pg_namespace n CROSS JOIN (VALUES ('bomapp_app'), ('bomapp')) who(rolname)
    WHERE n.nspname !~ '^pg_' AND n.nspname NOT IN ('information_schema', 'public')
      AND has_schema_privilege(who.rolname, n.oid, 'USAGE') <> (n.nspname IN ('bomtree', 'hippo', 'bomapp'))
    UNION ALL
    SELECT 'CREATE on the database to ' || who.rolname FROM (VALUES ('bomapp_app'), ('bomapp')) who(rolname)
    WHERE has_database_privilege(who.rolname, current_database(), 'CREATE')) s;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  schemas: USAGE on bomtree, hippo, bomapp only; CREATE in none, nor on the database';
  ELSE RAISE NOTICE 'FAIL  schema rights: %', bad; fails := fails + 1; END IF;
  IF has_database_privilege('bomapp', current_database(), 'TEMP') THEN
    RAISE NOTICE 'NOTE  bomapp may create temporary tables here (on Hippo through PUBLIC''s TEMP right); BOMapp makes none. Taking TEMP from PUBLIC: BOMapp''s docs/HIPPO.md, section 9';
  END IF;

  -- 4. what BOMapp counts on being there
  SELECT string_agg(problem, ', ') INTO bad FROM (
    SELECT 'no column bomtree.items.' || c AS problem FROM unnest(ARRAY['tracking', 'tracking_odoo']) c
    WHERE NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'bomtree.items'::regclass AND attname = c AND NOT attisdropped)
    UNION ALL
    SELECT 'no items_tracking_check' WHERE NOT EXISTS (SELECT 1 FROM pg_constraint
                                                       WHERE conrelid = 'bomtree.items'::regclass AND conname = 'items_tracking_check')
    UNION ALL
    SELECT 'BOMTree app is not in hippo.writers for bomtree'
    WHERE NOT EXISTS (SELECT 1 FROM hippo.writers WHERE schema_name = 'bomtree' AND lower(agent) = 'bomtree app')) s;
  IF bad IS NULL THEN RAISE NOTICE 'PASS  items.tracking and tracking_odoo with their check; BOMTree app may write bomtree';
  ELSE RAISE NOTICE 'FAIL  %', bad; fails := fails + 1; END IF;

  IF fails > 0 THEN RAISE EXCEPTION 'FAIL  % check(s) above failed', fails; END IF;
END $$;

-- 5. the same, done for real, as bomapp: BOMapp's own paths through the bomtree functions, then what it must not do
DO $$
DECLARE
  step text; fails int := 0; t text; probe record;
  v_person bigint; v_family bigint; v_item bigint; v_bom bigint; v_v1 bigint; v_v2 bigint; v_part bigint; v_comment bigint;
BEGIN
  BEGIN
    step := 'read every table and view it may read';
    FOR t IN SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname IN ('bomtree', 'hippo', 'bomapp') AND c.relkind IN ('r', 'v') AND has_table_privilege(c.oid, 'SELECT')
    LOOP
      EXECUTE format('SELECT 1 FROM %s LIMIT 1', t);
    END LOOP;
    RAISE NOTICE 'PASS  %', step;

    step := 'add a person (hippo.users: email, name) with a BOMTree role, as auto-join and bootstrap admins do';
    PERFORM set_config('bomtree.user_id', '', true), set_config('bomtree.source', 'Admin', true),
            set_config('hippo.agent', 'BOMTree app', true);
    INSERT INTO hippo.users (email, name) VALUES ('bomapp-check@bomapp.invalid', 'BOMapp check')
      ON CONFLICT (email) DO NOTHING RETURNING id INTO v_person;
    INSERT INTO bomtree.user_roles (user_id, role_code, family_id) VALUES (v_person, 'admin', NULL);
    UPDATE hippo.users SET name = 'BOMapp check, renamed' WHERE id = v_person;
    RAISE NOTICE 'PASS  % (and rename them)', step;

    step := 'act (begin_action and the agent BOMTree app), then add a family';
    PERFORM bomtree.begin_action(v_person, 'App'), set_config('hippo.agent', 'BOMTree app', true);
    INSERT INTO bomtree.families (code, name) VALUES ('BOMAPP-CHECK', 'BOMapp check') RETURNING id INTO v_family;
    RAISE NOTICE 'PASS  %', step;

    step := 'bomtree.create_item, then the next BT no. (as BOMapp hands them out) and tracking';
    v_item := bomtree.create_item(v_person, 'BOMAPP-CHECK-1', 'FG', 'BOMAPP-CHECK', 'FG');
    PERFORM pg_advisory_xact_lock(hashtext('bomtree.items.bt_no'));
    UPDATE bomtree.items
    SET bt_no = (SELECT 'BT-' || lpad((coalesce(max(substr(bt_no, 4)::int), 0) + 1)::text, 4, '0')
                 FROM bomtree.items WHERE bt_no IS NOT NULL)
    WHERE id = v_item;
    UPDATE bomtree.items SET tracking = 'Lot', tracking_odoo = 'Lots' WHERE id = v_item;
    RAISE NOTICE 'PASS  %', step;

    step := 'bomtree.create_bom, a new part, save_draft_lines and release_direct, then the BOM made Active';
    v_bom := bomtree.create_bom(v_person, v_item, 'Standard', true, NULL);
    SELECT current_version_id INTO v_v1 FROM bomtree.boms WHERE id = v_bom;
    INSERT INTO bomtree.parts (mpn) VALUES ('BOMapp check part') RETURNING id INTO v_part;
    PERFORM bomtree.save_draft_lines(v_person, v_v1, 0, jsonb_build_array(jsonb_build_object('part_id', v_part, 'qty', 2)));
    PERFORM bomtree.release_direct(v_person, v_v1);
    UPDATE bomtree.boms SET status = 'Active' WHERE id = v_bom AND status <> 'Active';
    RAISE NOTICE 'PASS  %', step;

    step := 'bomtree.start_draft (copies the lines), then the draft discarded: a DELETE that takes its lines along';
    v_v2 := bomtree.start_draft(v_person, v_bom);
    IF NOT EXISTS (SELECT 1 FROM bomtree.bom_lines WHERE bom_version_id = v_v2) THEN
      RAISE EXCEPTION 'start_draft copied no lines';
    END IF;
    PERFORM 1 FROM bomtree.approvals WHERE bom_version_id = v_v2;
    PERFORM 1 FROM bomtree.odoo_jobs WHERE bom_version_id = v_v2;
    PERFORM 1 FROM bomtree.bom_versions WHERE restored_from_id = v_v2;
    DELETE FROM bomtree.bom_versions WHERE id = v_v2;
    IF EXISTS (SELECT 1 FROM bomtree.bom_lines WHERE bom_version_id = v_v2) THEN
      RAISE EXCEPTION 'the lines of the discarded draft are still there';
    END IF;
    RAISE NOTICE 'PASS  %', step;

    step := 'bomtree.grant_role and bomtree.revoke_role';
    PERFORM bomtree.grant_role(v_person, v_person, 'viewer', 'BOMAPP-CHECK');
    PERFORM bomtree.revoke_role(v_person, v_person, 'viewer', 'BOMAPP-CHECK');
    RAISE NOTICE 'PASS  %', step;

    step := 'a comment and its edit time (bomapp.comment_edits), removed together';
    INSERT INTO bomtree.comments (entity_type, entity_id, user_id, body) VALUES ('item', v_item, v_person, 'check')
      RETURNING id INTO v_comment;
    UPDATE bomtree.comments SET body = 'check, edited' WHERE id = v_comment;
    INSERT INTO bomapp.comment_edits (comment_id) VALUES (v_comment)
      ON CONFLICT (comment_id) DO UPDATE SET edited_at = now();
    DELETE FROM bomtree.comments WHERE id = v_comment;
    IF EXISTS (SELECT 1 FROM bomapp.comment_edits WHERE comment_id = v_comment) THEN
      RAISE EXCEPTION 'the edit time stayed behind';
    END IF;
    RAISE NOTICE 'PASS  %', step;

    step := 'sign-in: a session, the sign-in link with its last sign-in, a log line (log.write)';
    INSERT INTO bomapp.sessions (token_hash, user_id, csrf_token, provider, expires_at)
      VALUES (sha256('bomapp check'::bytea), v_person, 'check', 'dev', now() + interval '1 hour');
    UPDATE bomapp.sessions SET last_seen_at = now(), revoked_at = now() WHERE user_id = v_person;
    INSERT INTO bomapp.identities (user_id, provider, subject, email, last_used_at, last_login_at)
      VALUES (v_person, 'google', 'bomapp-check', 'bomapp-check@bomapp.invalid', now(), now())
      ON CONFLICT (provider, subject) DO UPDATE SET last_used_at = now(), last_login_at = now();
    INSERT INTO bomtree.audit_log (user_id, actor_label, source, action, entity_type, entity_label, detail)
    SELECT u.id, u.name, bomtree.current_source(), 'BOMapp check', 'sheet log', 'check', 'check'
    FROM hippo.users u WHERE u.id = bomtree.current_actor();
    DELETE FROM bomapp.sessions WHERE user_id = v_person;
    DELETE FROM bomapp.identities WHERE user_id = v_person;
    RAISE NOTICE 'PASS  %', step;

    step := 'a setting (touch trigger) and a kept file';
    INSERT INTO bomapp.settings (key, value, updated_by) VALUES ('bomapp-check', '{}', v_person);
    UPDATE bomapp.settings SET value = '[]' WHERE key = 'bomapp-check';
    DELETE FROM bomapp.settings WHERE key = 'bomapp-check';
    INSERT INTO bomapp.files (kind, name, content_type, size, sha256, data, created_by, family_id, item_id)
      VALUES ('check', 'check.txt', 'text/plain', 5, encode(sha256('check'::bytea), 'hex'), 'check'::bytea, v_person,
              v_family, v_item);
    RAISE NOTICE 'PASS  %', step;

    step := 'bomtree.archive_item (reads v_where_used)';
    PERFORM bomtree.archive_item(v_person, v_item);
    RAISE NOTICE 'PASS  %', step;
  EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'FAIL  %: % (SQLSTATE %)', step, SQLERRM, SQLSTATE;
  END;

  -- what it must not do: each must fail with the given SQLSTATE (42501: no right)
  FOR probe IN
    SELECT * FROM (VALUES
      ('switch a person off (hippo.users.active)', format('UPDATE hippo.users SET active = false WHERE id = %s', v_person), '42501'),
      ('change an e-mail address', format('UPDATE hippo.users SET email = %L WHERE id = %s', 'x@bomapp.invalid', v_person), '42501'),
      ('record a Hippo sign-in (hippo.users.last_login_at)', 'UPDATE hippo.users SET last_login_at = now() WHERE false', '42501'),
      ('add a switched-off or system person', 'INSERT INTO hippo.users (email, name, active, is_system) SELECT ''x'', ''x'', false, true WHERE false', '42501'),
      ('remove a person', 'DELETE FROM hippo.users WHERE false', '42501'),
      ('read Hippo levels (hippo.access)', 'SELECT 1 FROM hippo.access WHERE false', '42501'),
      ('read the change log', 'SELECT 1 FROM hippo.change_log WHERE false', '42501'),
      ('write the change log', 'INSERT INTO hippo.change_log (who, command, statement) SELECT ''x'', ''x'', ''x'' WHERE false', '42501'),
      ('change hippo.writers', 'DELETE FROM hippo.writers WHERE false', '42501'),
      ('change what a role may do', 'DELETE FROM bomtree.role_permissions WHERE false', '42501'),
      ('delete an item (items are archived or marked deleted)', 'DELETE FROM bomtree.items WHERE false', '42501'),
      ('change the audit log', 'UPDATE bomtree.audit_log SET detail = detail WHERE false', '42501'),
      ('TRUNCATE a bomtree table', 'TRUNCATE bomtree.audit_log', '42501'),
      ('TRUNCATE a bomapp table', 'TRUNCATE bomapp.sessions', '42501'),
      ('delete a kept file (bomapp.files)', 'DELETE FROM bomapp.files WHERE false', '42501'),
      ('CREATE TABLE in bomtree', 'CREATE TABLE bomtree.bomapp_check ()', '42501'),
      ('CREATE TABLE in public', 'CREATE TABLE public.bomapp_check ()', '42501'),
      ('CREATE TABLE in bomapp', 'CREATE TABLE bomapp.bomapp_check ()', '42501'),
      ('CREATE SCHEMA', 'CREATE SCHEMA bomapp_check', '42501'),
      ('delete a Released version (version_rules trigger)', format('DELETE FROM bomtree.bom_versions WHERE id = %s', v_v1), 'BT409'),
      ('change a BT no. once given (bt_no trigger)', format('UPDATE bomtree.items SET bt_no = %L WHERE id = %s', 'BT-99999999', v_item), 'P0001'),
      ('a tracking value other than None, Lot, Serial', format('UPDATE bomtree.items SET tracking = %L WHERE id = %s', 'Each', v_item), '23514')
    ) AS x(what, stmt, code)
    UNION ALL   -- nothing outside bomtree, hippo and bomapp: processing, buzz, uyumsoft ... (none on a fresh build)
    SELECT 'read ' || c.oid::regclass::text, format('SELECT 1 FROM %s WHERE false', c.oid::regclass), '42501'
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname !~ '^pg_'
      AND n.nspname NOT IN ('bomtree', 'hippo', 'bomapp', 'public', 'information_schema')
  LOOP
    BEGIN
      EXECUTE probe.stmt;
      RAISE NOTICE 'FAIL  allowed: %', probe.what; fails := fails + 1;
    EXCEPTION WHEN OTHERS THEN
      IF SQLSTATE = probe.code THEN RAISE NOTICE 'PASS  refused: % (%)', probe.what, SQLSTATE;
      ELSE RAISE NOTICE 'FAIL  % gave % (%), not %', probe.what, SQLSTATE, SQLERRM, probe.code; fails := fails + 1;
      END IF;
    END;
  END LOOP;

  BEGIN
    PERFORM set_config('hippo.agent', 'Not a BOMTree writer', true);
    UPDATE bomtree.items SET notes = notes WHERE false;
    RAISE NOTICE 'FAIL  allowed: a bomtree write by an agent not in hippo.writers'; fails := fails + 1;
  EXCEPTION WHEN OTHERS THEN
    IF SQLSTATE = 'BT403' THEN RAISE NOTICE 'PASS  refused: a bomtree write by an agent not in hippo.writers (BT403)';
    ELSE RAISE NOTICE 'FAIL  an unlisted agent gave % (%), not BT403', SQLSTATE, SQLERRM; fails := fails + 1;
    END IF;
  END;

  IF fails > 0 THEN RAISE EXCEPTION 'FAIL  % check(s) above failed', fails; END IF;
END $$;

DO $$ BEGIN RAISE NOTICE 'bomapp checks passed'; END $$;
ROLLBACK;
