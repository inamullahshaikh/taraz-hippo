-- File 10: the Uyumsoft e-fatura archive, as kept in the Uyumsoft job's folder (hippo.sql), unchanged below this note.
-- Run it as the database owner (postgres), like file 9; then the uyumsoft_sync login (README, file 10).

-- Hippo schema `uyumsoft`: every e-fatura that arrives in Taraz Teknolojileri's Uyumsoft inbox, copied here once a day by
-- the Uyumsoft job (its list fields, UBL and PDF). Odoo bills are booked from these rows, by hand from chat.
--
-- Run it once as the database owner (postgres), NOT as hippo_admin: what hippo_admin creates is writable by every Hippo
-- writer (file 6), and bills are booked from these rows, so only the job may change them. Every Hippo reader reads them.
--   psql "$HIPPO_DB" -X -v ON_ERROR_STOP=1 -1 -f hippo.sql
-- Then the job's login, once (logins are server-wide), in psql as postgres; \password sends only a SCRAM verifier, never the password:
--   CREATE ROLE uyumsoft_sync LOGIN CONNECTION LIMIT 2 IN ROLE uyumsoft_writer;
--   \password uyumsoft_sync
-- and the job's variable HIPPO_URL=postgresql://uyumsoft_sync:<password>@<DATABASE_PUBLIC_URL host:port>/<database>?sslmode=no-verify
-- (no-verify: TLS without checking Railway's self-signed certificate, as libpq's sslmode=require)
SET search_path = pg_catalog, pg_temp;
SET lock_timeout = '2s';

CREATE SCHEMA IF NOT EXISTS uyumsoft;
DO $$ BEGIN
    CREATE ROLE uyumsoft_writer NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- One row per e-fatura. Added the first time the job sees it; its status is refreshed every run while it is in the job's
-- window (7 days). The UBL and PDF are fetched once (an e-fatura never changes); NULL until Uyumsoft gave them.
CREATE TABLE IF NOT EXISTS uyumsoft.invoices (
    ettn         TEXT PRIMARY KEY,         -- Uyumsoft's DocumentId
    invoice_no   TEXT NOT NULL,            -- the e-fatura number (Uyumsoft's InvoiceId), e.g. FXA2026000606494
    vkn          TEXT,                     -- the supplier's VKN, or TCKN for a person
    supplier     TEXT,
    issue_date   DATE,
    arrived_at   TIMESTAMPTZ,              -- when it reached Uyumsoft
    status       TEXT,                     -- as Uyumsoft writes it: Approved, WaitingForAprovement, Declined, Canceled, ...
    currency     TEXT,
    payable      NUMERIC,
    list_item    JSONB NOT NULL,           -- every field of Uyumsoft's invoice list, as text
    ubl          TEXT,                     -- the e-fatura itself (UBL-TR XML), from GetInboxInvoice
    pdf          BYTEA,                    -- its PDF, from GetInboxInvoicePdf
    stored_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

GRANT USAGE ON SCHEMA uyumsoft TO uyumsoft_writer, hippo_read, hippo_write, hippo_admin;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA uyumsoft TO uyumsoft_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA uyumsoft TO hippo_read, hippo_write, hippo_admin;
