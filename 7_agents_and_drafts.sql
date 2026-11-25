-- =====================================================================
-- Hippo - which agent made a change, and which agents may change a schema   (file 7, after file 6;
-- safe to run again). Also: Draft BOMs.
--
-- Several agents can share one person's sign-in, so the person alone does not say who changed what.
-- The connectors now ask every change for the name of the agent making it (Blue, Flow, BOMTree page
-- ...) and keep it in the history: bomtree.audit_log.agent and hippo.change_log.agent.
--
-- hippo.writers lists the agents that may change a schema's tables; a schema with no rows there is
-- open to every agent. It is not a lock (agents name themselves): it stops honest mistakes, such as an
-- agent saving BOMTree data only in Hippo while the Google Sheets are still the source of truth.
-- Changes made without an agent name are not checked: psql, scripts and the People page. The
-- connectors and the BOMTree app always give one.
--
-- A BOM may now be a Draft (new, not fully worked out yet), next to Active, Under review and Archived.
--
-- Run as the database owner, as one query, so its locks last a moment:
--   psql $env:BOMTREE_DB -X -c (Get-Content 7_agents_and_drafts.sql -Raw)
-- Keep this file free of double quotes: Windows PowerShell 5.1 splits the text at them, and psql then
-- runs only the first comment lines and still exits 0. Afterwards check that it took (README, file 7).
-- =====================================================================

BEGIN;
-- below the server's deadlock_timeout (1s): if a page save holds a table, this gives up, not the save
SET LOCAL lock_timeout = '500ms';

-- ---------------------------------------------------------------------
-- 1. The agent in the history. Two steps, so rows logged before this file keep an empty agent.
-- ---------------------------------------------------------------------

ALTER TABLE bomtree.audit_log ADD COLUMN IF NOT EXISTS agent text;
ALTER TABLE bomtree.audit_log ALTER COLUMN agent SET DEFAULT nullif(current_setting('hippo.agent', true), '');
ALTER TABLE hippo.change_log ADD COLUMN IF NOT EXISTS agent text;
ALTER TABLE hippo.change_log ALTER COLUMN agent SET DEFAULT nullif(current_setting('hippo.agent', true), '');

-- ---------------------------------------------------------------------
-- 2. Which agents may change each schema
-- ---------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS hippo.writers (
  schema_name text NOT NULL,
  agent       text NOT NULL CHECK (agent = btrim(agent) AND agent <> ''),   -- matched without regard to case
  PRIMARY KEY (schema_name, agent)
);
GRANT SELECT ON hippo.writers TO hippo_read, hippo_write, hippo_admin, bomtree_app, bomtree_readonly;
GRANT INSERT, UPDATE, DELETE ON hippo.writers TO hippo_admin;

-- Once per statement on every table of a guarded schema. Not checked: changes made with no agent name,
-- and statements run by another table's trigger (an audit row, a cascade), because the statement that
-- fired that trigger was checked on its own table already.
CREATE OR REPLACE FUNCTION hippo.check_writer() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, hippo AS $$
DECLARE
  v_agent text := nullif(btrim(current_setting('hippo.agent', true)), '');
  v_writers text;
BEGIN
  IF v_agent IS NULL OR pg_trigger_depth() > 1 THEN RETURN NULL; END IF;
  SELECT string_agg(agent, ', ' ORDER BY agent) INTO v_writers FROM hippo.writers WHERE schema_name = TG_TABLE_SCHEMA;
  IF v_writers IS NOT NULL AND NOT EXISTS (SELECT 1 FROM hippo.writers
                                           WHERE schema_name = TG_TABLE_SCHEMA AND lower(agent) = lower(v_agent)) THEN
    RAISE EXCEPTION '% may not change %.%: only % change the % tables. Ask one of them; reading is open to all.',
      v_agent, TG_TABLE_SCHEMA, TG_TABLE_NAME, v_writers, TG_TABLE_SCHEMA USING ERRCODE = 'BT403';
  END IF;
  RETURN NULL;
END $$;

-- Puts the check on every table of a schema that does not have it yet; returns how many tables got it.
-- Run it again after adding a table to a schema listed in hippo.writers.
-- ponytail: by hand; an event trigger on CREATE TABLE could do it if tables get added often.
CREATE OR REPLACE FUNCTION hippo.guard_schema(p_schema text) RETURNS integer LANGUAGE plpgsql
SET search_path = pg_catalog, hippo AS $$
DECLARE t regclass; n integer := 0;
BEGIN
  FOR t IN SELECT c.oid::regclass FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace
           WHERE s.nspname = p_schema AND c.relkind IN ('r', 'p') AND NOT c.relispartition
             AND NOT EXISTS (SELECT 1 FROM pg_trigger g WHERE g.tgrelid = c.oid AND g.tgname = 'hippo_writers')
  LOOP
    EXECUTE format('CREATE TRIGGER hippo_writers BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %s '
                   'FOR EACH STATEMENT EXECUTE FUNCTION hippo.check_writer()', t);
    n := n + 1;
  END LOOP;
  RETURN n;
END $$;

-- BOMTree's data must stay the same as the BOMTree sheets until the switch: only these change it in Hippo.
SELECT hippo.guard_schema('bomtree');
INSERT INTO hippo.writers (schema_name, agent) VALUES
  ('bomtree', 'Blue'), ('bomtree', 'BOMTree page'), ('bomtree', 'BOMTree app')
ON CONFLICT DO NOTHING;

-- ---------------------------------------------------------------------
-- 3. Draft BOMs
-- ---------------------------------------------------------------------

ALTER TABLE bomtree.boms DROP CONSTRAINT IF EXISTS boms_status_check;
ALTER TABLE bomtree.boms ADD CONSTRAINT boms_status_check
  CHECK (status IN ('Active', 'Draft', 'Under review', 'Archived'));

COMMIT;
