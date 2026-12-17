-- =====================================================================
-- File 11: BOMapp, the BOMTree app, as a service of its own: its own database login (bomapp), its own schema
-- (bomapp) and only the rights its code needs. Safe to run again: it only adds what is missing.
--
-- Run it once as the database owner (postgres), NOT as hippo_admin: what hippo_admin creates is readable by every
-- Hippo reader (file 6), and BOMapp's sessions and sign-in links must stay BOMapp's; hippo_admin may not create
-- roles either. One transaction: nothing is left half done. Send it as one query, so its locks (bomtree.items
-- above all) last a moment:
--   psql $env:BOMTREE_DB -X -v ON_ERROR_STOP=1 -c (Get-Content 11_bomapp.sql -Raw)
-- No double quotes in this file (see file 7).
-- Then the login, once (logins are server-wide), in psql as postgres; \password sends only a SCRAM verifier, never
-- the password:
--   CREATE ROLE bomapp LOGIN CONNECTION LIMIT 20 IN ROLE bomapp_app;
--   \password bomapp
--   ALTER ROLE bomapp SET statement_timeout = '60s';
--   ALTER ROLE bomapp SET lock_timeout = '2s';
--   ALTER ROLE bomapp SET idle_in_transaction_session_timeout = '60s';
-- and then 11_bomapp_check.sql, connected as bomapp (its header says why). BOMapp connects as
-- postgresql://bomapp:<password>@<host:port>/<database>, with sslmode=require over the public TCP proxy, or
-- postgres.railway.internal:5432 inside Hippo's Railway project.
--
-- What BOMapp may do: read the BOMTree tables it shows, change them through the bomtree functions (they run as
-- the caller, so the grants below include every table those functions and their triggers touch) and its own
-- plain writes, always as agent BOMTree app (already in hippo.writers for bomtree, file 7). Of people it may add
-- one (email, name) and rename one, nothing else: switching someone off everywhere stays on the People page. It
-- never reads Hippo levels (hippo.access), the change log, processing, buzz or uyumsoft, may not TRUNCATE or
-- REFERENCE anything, and may CREATE in no schema and not on the database. Temporary tables: PUBLIC may make them
-- in this database, so bomapp can too; BOMapp makes none (BOMapp's docs/HIPPO.md, section 9). BOMapp keeps a copy
-- of this file (backend/app/db/sql/hippo/): change it here, then copy it there. Later changes go in new numbered
-- files.
-- =====================================================================

BEGIN;
-- as postgres, look only in pg_catalog (hippo_admin may create a schema named postgres, which comes first in a
-- postgres session's search path); wait at most 2 s for anyone's locks, then give up (run it again later)
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '2s';

-- ---------------------------------------------------------------------
-- 1. Items: the Index sheet's Tracking and Tracking in Odoo. First, so that the lock on bomtree.items is taken
--    once, at the start; the whole file takes well under a second.
-- ---------------------------------------------------------------------

ALTER TABLE bomtree.items
  ADD COLUMN IF NOT EXISTS tracking text CONSTRAINT items_tracking_check CHECK (tracking IN ('None', 'Lot', 'Serial')),
  ADD COLUMN IF NOT EXISTS tracking_odoo text;

-- ---------------------------------------------------------------------
-- 2. BOMapp's own tables, in its own schema. Owned by postgres: hippo_admin's default rights (file 6) do not
--    reach them, so no Hippo level reads them.
-- ---------------------------------------------------------------------

DO $$ BEGIN
    CREATE ROLE bomapp_app NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE SCHEMA IF NOT EXISTS bomapp;

CREATE OR REPLACE FUNCTION bomapp.trg_touch() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;

-- A Google or Microsoft account linked to a person (Google: sub; Microsoft: tid:oid), and their last sign-in with it.
CREATE TABLE IF NOT EXISTS bomapp.identities (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id       bigint NOT NULL REFERENCES hippo.users,
  provider      text   NOT NULL CHECK (provider IN ('google', 'microsoft')),
  subject       text   NOT NULL,
  email         text   NOT NULL,
  tenant_id     text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_used_at  timestamptz,
  last_login_at timestamptz,
  UNIQUE (provider, subject)
);
CREATE INDEX IF NOT EXISTS identities_user_idx ON bomapp.identities (user_id);

-- Server-side sessions: the cookie holds a random token, the database only its SHA-256.
CREATE TABLE IF NOT EXISTS bomapp.sessions (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  token_hash   bytea  NOT NULL UNIQUE CHECK (length(token_hash) = 32),
  user_id      bigint NOT NULL REFERENCES hippo.users,
  csrf_token   text   NOT NULL,
  provider     text   NOT NULL CHECK (provider IN ('google', 'microsoft', 'dev')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  ip           text,
  user_agent   text,
  revoked_at   timestamptz
);
CREATE INDEX IF NOT EXISTS sessions_user_idx ON bomapp.sessions (user_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS bomapp.user_prefs (
  user_id    bigint PRIMARY KEY REFERENCES hippo.users,
  prefs      jsonb  NOT NULL DEFAULT '{}'::jsonb,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Release policy per family: false = Save BOM releases directly.
CREATE TABLE IF NOT EXISTS bomapp.family_settings (
  family_id      bigint PRIMARY KEY REFERENCES bomtree.families,
  require_review boolean NOT NULL DEFAULT false,
  updated_at     timestamptz NOT NULL DEFAULT now(),
  updated_by     bigint REFERENCES hippo.users
);

CREATE TABLE IF NOT EXISTS bomapp.settings (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  updated_by bigint REFERENCES hippo.users
);

-- Uploaded source files (DipTrace CSV/XML, DigiKey CSV ...), always kept.
CREATE TABLE IF NOT EXISTS bomapp.files (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind         text   NOT NULL,
  name         text   NOT NULL,
  content_type text   NOT NULL,
  size         bigint NOT NULL CHECK (size >= 0),
  sha256       text   NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  data         bytea  NOT NULL,
  family_id    bigint REFERENCES bomtree.families,
  item_id      bigint REFERENCES bomtree.items,
  created_by   bigint NOT NULL REFERENCES hippo.users,
  created_at   timestamptz NOT NULL DEFAULT now(),
  CHECK (size = length(data))
);
CREATE INDEX IF NOT EXISTS files_item_idx   ON bomapp.files (item_id)   WHERE item_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS files_family_idx ON bomapp.files (family_id) WHERE family_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS files_sha256_idx ON bomapp.files (sha256);

-- Odoo reads cached server-side. An image row without data means: Odoo has no picture.
CREATE TABLE IF NOT EXISTS bomapp.odoo_cache (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  fetched_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS bomapp.odoo_images (
  code         text    NOT NULL,
  size         integer NOT NULL CHECK (size > 0),
  content_type text,
  data         bytea,
  fetched_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (code, size),
  CHECK ((data IS NULL) = (content_type IS NULL))
);

-- PNP: the Odoo base BOM chosen per board, remembered for the next load.
CREATE TABLE IF NOT EXISTS bomapp.pnp_sources (
  board       text PRIMARY KEY,
  base_bom_id bigint NOT NULL,
  chosen_by   bigint REFERENCES hippo.users,
  chosen_at   timestamptz NOT NULL DEFAULT now()
);

-- When a comment was last edited (bomtree.comments has no column for it); a removed comment takes its row along.
CREATE TABLE IF NOT EXISTS bomapp.comment_edits (
  comment_id bigint PRIMARY KEY REFERENCES bomtree.comments ON DELETE CASCADE,
  edited_at  timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE TRIGGER touch BEFORE UPDATE ON bomapp.user_prefs      FOR EACH ROW EXECUTE FUNCTION bomapp.trg_touch();
CREATE OR REPLACE TRIGGER touch BEFORE UPDATE ON bomapp.family_settings FOR EACH ROW EXECUTE FUNCTION bomapp.trg_touch();
CREATE OR REPLACE TRIGGER touch BEFORE UPDATE ON bomapp.settings        FOR EACH ROW EXECUTE FUNCTION bomapp.trg_touch();

-- ---------------------------------------------------------------------
-- 3. What bomapp_app may do: what BOMapp's code reads and writes, plus what the bomtree functions it calls touch
--    as the caller, and the triggers those writes fire (audit: an audit_log row; hippo_writers: reads
--    hippo.writers). SELECT ... FOR UPDATE needs UPDATE too. EXECUTE on the bomtree functions is PUBLIC's already;
--    identity columns need no sequence rights.
-- ---------------------------------------------------------------------

GRANT USAGE ON SCHEMA bomtree, hippo, bomapp TO bomapp_app;

-- people: sign-in and sessions check who someone is, begin_action and has_perm read it
GRANT SELECT ON hippo.users TO bomapp_app;
-- adding a person: People page, auto-join, bootstrap admins (never active, is_system, last_login_at)
GRANT INSERT (email, name) ON hippo.users TO bomapp_app;
-- renaming a person (People page); also lets it lock the row it renames (FOR UPDATE). Never the e-mail address.
GRANT UPDATE (name) ON hippo.users TO bomapp_app;
-- hippo.check_writer (the hippo_writers trigger on every bomtree table) reads it as the caller
GRANT SELECT ON hippo.writers TO bomapp_app;

-- rights: the signed-in person's roles (rbac), has_perm; grant_role, auto-join, bootstrap admins add a role;
-- revoke_role and switching someone off in BOMapp remove one
GRANT SELECT, INSERT, DELETE ON bomtree.user_roles TO bomapp_app;
GRANT SELECT ON bomtree.role_permissions TO bomapp_app;          -- rbac, has_perm
GRANT SELECT ON bomtree.roles TO bomapp_app;                     -- People page: role names

-- the history: the audit trigger and save_draft_lines write as the caller; log.write and sign-in rows; history pages
GRANT SELECT, INSERT ON bomtree.audit_log TO bomapp_app;

-- catalogue
GRANT SELECT, INSERT, UPDATE ON bomtree.families TO bomapp_app;  -- admin: add and edit a family (FOR UPDATE)
GRANT SELECT, INSERT, UPDATE, DELETE ON bomtree.blocks TO bomapp_app;   -- admin: blocks (FOR UPDATE)
-- create_item, archive_item (FOR UPDATE); item details, rename, delete (deleted_at), status, Odoo link; the BT no.
-- BOMapp hands out after create_item; tracking
GRANT SELECT, INSERT, UPDATE ON bomtree.items TO bomapp_app;
-- Save BOM and the import add parts picked from Odoo; CMP flags and part renames change them (FOR UPDATE)
GRANT SELECT, INSERT, UPDATE ON bomtree.parts TO bomapp_app;

-- BOMs: create_bom; open_draft, release_direct, release_version (FOR UPDATE); status, default, archive and
-- delete in the BOM page, the import, archive_item, and the status BOMapp sets after release_direct
GRANT SELECT, INSERT, UPDATE ON bomtree.boms TO bomapp_app;
-- versions: create_bom, open_draft (start_draft, restore_version, decide_change_request), save_draft_lines,
-- submit/review/release_version, release_direct (FOR UPDATE); back to Draft on Save BOM; change notes;
-- discarding a draft is a DELETE (the version_rules trigger refuses any other state, BT409)
GRANT SELECT, INSERT, UPDATE, DELETE ON bomtree.bom_versions TO bomapp_app;
-- lines: save_draft_lines deletes and adds a draft's lines, open_draft copies them into the new draft
GRANT SELECT, INSERT, DELETE ON bomtree.bom_lines TO bomapp_app;
GRANT SELECT, INSERT ON bomtree.approvals TO bomapp_app;          -- review_version; history, discarding a draft
-- raise_change_request; decide_change_request (FOR UPDATE) and release_version change the state
GRANT SELECT, INSERT, UPDATE ON bomtree.change_requests TO bomapp_app;
GRANT USAGE ON SEQUENCE bomtree.change_request_no_seq TO bomapp_app;   -- raise_change_request: nextval
GRANT SELECT ON bomtree.odoo_jobs TO bomapp_app;                  -- discarding a draft: no Odoo job points at it
GRANT SELECT ON bomtree.v_where_used TO bomapp_app;               -- archive_item

-- work around the BOMs
GRANT SELECT, INSERT, UPDATE, DELETE ON bomtree.comments TO bomapp_app;   -- comments: add, edit, remove
GRANT SELECT, INSERT, DELETE ON bomtree.attachments TO bomapp_app;        -- attachments: add, remove
GRANT SELECT, INSERT, UPDATE ON bomtree.imports TO bomapp_app;            -- DipTrace import sessions
GRANT SELECT, INSERT, UPDATE ON bomtree.old_tools TO bomapp_app;          -- BOM Tools: archive, restore
GRANT SELECT ON bomtree.legacy_lines TO bomapp_app;                       -- explore, PNP: old lines
GRANT SELECT, UPDATE ON bomtree.conversions TO bomapp_app;                -- item rename follows into it
GRANT SELECT, INSERT, UPDATE ON bomtree.alternates TO bomapp_app;         -- approve and reuse; renames follow
GRANT SELECT, INSERT ON bomtree.alternate_searches TO bomapp_app;         -- approve: the search is logged
GRANT SELECT, INSERT, UPDATE, DELETE ON bomtree.placements TO bomapp_app; -- PNP load replaces a board; renames
-- design map: levels and confirmations; an import replaces a board's rows and nets; part renames follow
GRANT SELECT, INSERT, UPDATE, DELETE ON bomtree.design_refs TO bomapp_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON bomtree.design_nets TO bomapp_app;
GRANT SELECT, INSERT, UPDATE ON bomtree.design_blocks TO bomapp_app;      -- design import: new types, boards
GRANT SELECT, INSERT, UPDATE ON bomtree.design_issues TO bomapp_app;      -- design import: new issues; renames
GRANT SELECT, INSERT, UPDATE ON bomtree.board_library TO bomapp_app;      -- canvas: Library sizes, pictures, ports
GRANT SELECT, INSERT, UPDATE ON bomtree.canvases TO bomapp_app;           -- canvas: save; item renames

-- BOMapp's own tables. Uploaded files are kept: no DELETE on bomapp.files.
GRANT SELECT, INSERT, UPDATE, DELETE ON bomapp.identities, bomapp.sessions, bomapp.user_prefs, bomapp.family_settings,
  bomapp.settings, bomapp.odoo_cache, bomapp.odoo_images, bomapp.pnp_sources, bomapp.comment_edits TO bomapp_app;
GRANT SELECT, INSERT, UPDATE ON bomapp.files TO bomapp_app;

COMMIT;
