-- File 9: the Buzz chat archive, as sent by the archiver's authors (hippo_schema.sql), unchanged below this note
-- except that a person's name is left out of the first comment (this repo is public).
-- Run it as the database owner (postgres), NOT as hippo_admin: tables hippo_admin creates are readable by
-- hippo_read and writable by hippo_write (file 6 default rights), and hippo_admin may not create roles.
--   psql "$HIPPO_DB" -X -v ON_ERROR_STOP=1 -1 -f 9_buzz.sql
-- Then the archiver login and the readers, and 9_buzz_check.sql (README, file 9).
-- As postgres, look only in pg_catalog: hippo_admin may create a schema named postgres, which comes first in a
-- postgres session's search path. A re-run waits at most 2 s for the archiver's locks, then gives up.
SET search_path = pg_catalog, pg_temp;
SET lock_timeout = '2s';

-- Hippo schema `buzz`: the Taraz Buzz chat archive.
--
-- Applied once by a Hippo owner. The archiver never changes table
-- structure; it only writes rows. Run as a role that may create schemas:
--   psql "$HIPPO_ADMIN_URL" -v ON_ERROR_STOP=1 -f hippo_schema.sql
-- Then create the login the archiver uses and the people/agents who may read:
--   CREATE ROLE buzz_archiver LOGIN PASSWORD '...' IN ROLE buzz_writer;
--   GRANT buzz_reader TO <someone>;
--
-- Scope (set in the archiver, not here): open and private channels and forums.
-- DMs are left out. A message deleted in Buzz keeps its row here with
-- content NULL; a channel deleted, expired or taken out of scope is removed.

CREATE SCHEMA IF NOT EXISTS buzz;

DO $$ BEGIN
    CREATE ROLE buzz_writer NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE ROLE buzz_reader NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- One row per channel in scope.
CREATE TABLE IF NOT EXISTS buzz.channels (
    id            UUID PRIMARY KEY,
    name          TEXT NOT NULL,
    channel_type  TEXT NOT NULL,            -- stream | forum
    visibility    TEXT NOT NULL,            -- open | private
    description   TEXT,
    created_at    TIMESTAMPTZ NOT NULL,
    archived_at   TIMESTAMPTZ,
    synced_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Everyone who has written a message, with their Buzz display name.
CREATE TABLE IF NOT EXISTS buzz.people (
    pubkey        TEXT PRIMARY KEY,         -- hex
    display_name  TEXT,
    nip05         TEXT,
    is_agent      BOOLEAN NOT NULL DEFAULT false,
    synced_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Channel messages, forum posts and comments, and diffs.
CREATE TABLE IF NOT EXISTS buzz.messages (
    event_id       TEXT PRIMARY KEY,        -- hex Nostr event id
    channel_id     UUID NOT NULL,
    kind           INT NOT NULL,            -- 9 chat, 40002 old chat, 40008 diff, 45001 forum post, 45003 forum comment
    author_pubkey  TEXT NOT NULL,
    content        TEXT,                    -- latest text; NULL once deleted in Buzz
    thread_root_id TEXT,                    -- NULL for a top-level message
    parent_id      TEXT,
    mentions       TEXT[] NOT NULL DEFAULT '{}',
    tags           JSONB NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL,
    edited_at      TIMESTAMPTZ,
    deleted_at     TIMESTAMPTZ,
    archived_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_channel_created ON buzz.messages (channel_id, created_at);
CREATE INDEX IF NOT EXISTS messages_thread ON buzz.messages (thread_root_id, created_at)
    WHERE thread_root_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_author ON buzz.messages (author_pubkey, created_at);

-- Every edit (kind 40003), oldest first; messages.content holds the newest.
CREATE TABLE IF NOT EXISTS buzz.message_edits (
    edit_event_id  TEXT PRIMARY KEY,
    message_id     TEXT NOT NULL REFERENCES buzz.messages (event_id) ON DELETE CASCADE,
    content        TEXT,
    created_at     TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS message_edits_message ON buzz.message_edits (message_id, created_at);

-- Where the archiver has read up to, and its health.
CREATE TABLE IF NOT EXISTS buzz.sync_state (
    name             TEXT PRIMARY KEY,
    received_at      TIMESTAMPTZ,
    event_id         TEXT,
    deleted_at       TIMESTAMPTZ,
    deleted_id       TEXT,
    last_success_at  TIMESTAMPTZ,
    last_error_at    TIMESTAMPTZ,
    last_error       TEXT
);

GRANT USAGE ON SCHEMA buzz TO buzz_writer, buzz_reader;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA buzz TO buzz_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA buzz TO buzz_reader;
