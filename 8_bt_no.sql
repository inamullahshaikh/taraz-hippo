-- =====================================================================
-- BOMTree - each item's permanent number, BT-0001 ...   (file 8, after file 7; safe to run again)
--
-- The Index sheet keeps it in Items, column BT no. It never changes, also when an item is renamed,
-- so other consoles (Flow ...) link to an item by it. Removed items keep theirs, so a number is
-- never given out twice.
--
-- Until the switch the sheet hands the numbers out (the BOMTree page gives a new item the next free
-- one), so the database takes them from there and makes up none: an item added here without one has
-- none until the sheet's number is written in. At the switch the database takes this over.
--
-- Run as the database owner, as one query:
--   psql $env:BOMTREE_DB -X -c (Get-Content 8_bt_no.sql -Raw)
-- No double quotes in this file (see file 7). Then copy the existing items' numbers in from the sheet.
-- =====================================================================

BEGIN;
SET LOCAL lock_timeout = '500ms';

ALTER TABLE bomtree.items ADD COLUMN IF NOT EXISTS bt_no text UNIQUE CHECK (bt_no ~ '^BT-[0-9]{4,}$');

CREATE OR REPLACE FUNCTION bomtree.items_bt_no() RETURNS trigger LANGUAGE plpgsql
SET search_path = bomtree, hippo, public AS $$
BEGIN
  IF OLD.bt_no IS NOT NULL AND NEW.bt_no IS DISTINCT FROM OLD.bt_no THEN
    RAISE EXCEPTION 'Item %: % is its permanent number and can''t be changed', OLD.code, OLD.bt_no;
  END IF;
  RETURN NEW;
END $$;
ALTER FUNCTION bomtree.items_bt_no() OWNER TO hippo_admin;

DROP TRIGGER IF EXISTS bt_no ON bomtree.items;
CREATE TRIGGER bt_no BEFORE UPDATE ON bomtree.items FOR EACH ROW EXECUTE FUNCTION bomtree.items_bt_no();

COMMIT;
