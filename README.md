# Hippo: Taraz's shared database

Hippo is Taraz's shared database: Postgres, MongoDB and an object store, behind one service (`api/`) that signs people in and lets them and their agents read and change the data. BOMTree's data (items, BOMs with their versions and lines, parts, roles and history) lives in Postgres, in schema `bomtree`. The BOMTree app (the claude.ai page, the BOMTree connector, the website and the Google Sheets loader) was removed on 11 Dec 2026; its code is in the git history, last in commit `3726fa3` (the page itself was never in this repo), and a new BOMTree app will be built on Hippo.

This repository is public, so it holds no internal Taraz data: passwords and keys are Railway variables.

## What is in this repo

| File | What it is | When it runs |
| --- | --- | --- |
| `1_schema.sql` | BOMTree's tables (schema `bomtree`): 32 tables, their rules and 82 indexes | Once, on a new database |
| `2_rules_and_transactions.sql` | BOMTree's safety rules and the functions that change its data | Once, right after file 1 |
| `3_security_and_seed.sql` | BOMTree's 6 roles and 18 permissions, its system users, and the database logins `bomtree_app` and `bomtree_readonly` | Once, after file 2 (safe to run again) |
| `4_test_rules.sql` | 42 automatic tests of BOMTree's rules (leaves no trace) | Optional, and only on a copy: it uses BOMTree's own data |
| `5_page_editing.sql` | Removed items and BOMs keep their rows (`deleted_at`), `release_direct`, more delete rights for `bomtree_app` | Once, after file 3 (safe to run again; if file 6 has already run, run file 6 again afterwards, which gives `release_direct` and `trg_version_rules` back their search path) |
| `6_hippo.sql` | Hippo: shared people, access levels and the change log; the logins `hippo_read`, `hippo_write` and `hippo_admin` | Once, after file 5, as a superuser (safe to run again) |
| `7_agents_and_drafts.sql` | Which agent made each change, which agents may change a schema (`hippo.writers`), Draft BOMs | Once, after file 6 (safe to run again) |
| `8_bt_no.sql` | Each item's permanent number (`items.bt_no`, BT-0001 ...); once set it never changes | Once, after file 7 (safe to run again) |
| `9_buzz.sql`, `9_buzz_check.sql` | The Buzz chat archive (schema `buzz`), and the check of who may read and write it | Once per database, as `postgres` (safe to run again) |
| `10_uyumsoft.sql` | The Uyumsoft e-fatura archive (schema `uyumsoft`) | Once per database, as `postgres` (safe to run again) |
| `11_bomapp.sql`, `11_bomapp_check.sql` | BOMapp, the BOMTree app: its schema `bomapp`, the role `bomapp_app` and its grants; the check, run as the login `bomapp` | Once per database, as `postgres` (safe to run again); the check as `bomapp` |
| `HIPPO_API.md` | Everything the Hippo service answers, for other apps, agents and MCP clients | |
| `api/` | The Hippo service (FastAPI) and its tests | Deployed as the Railway service `Hippo` |

## How the pieces fit together

Hippo runs in one Railway project. It has been live since 17 Nov 2026; MongoDB and the bucket since 2 Dec 2026.

- **`Hippo`** (`https://hippo-production-76cdc1ed.up.railway.app`): the service in `api/`. It deploys from this GitHub repo (branch `main`, root directory `api/`) on every push.
- **`Postgres`**: the database. Schema `bomtree` holds BOMTree, `hippo` holds what is shared (below), and each other area has its own schema.
- **`MongoDB`**: Railway's MongoDB template, private network only.
- **`hippo-files`**: the object store, a Railway bucket (S3-compatible).

The service answers:

| Path | What it is |
| --- | --- |
| `/hippo/mcp` | The Hippo connector (MCP): `query`, `run_sql`, `mongo`, `storage` |
| `/oauth/*`, `/.well-known/*` | Hippo's own OAuth, for the connector and for apps |
| `/admin`, `/api/v1/hippo/people` | The People page |
| `/api/v1/mongo`, `/api/v1/storage` | MongoDB and the object store, as REST APIs |
| `/api/v1/sql` | SQL for apps with their own Postgres login (BOMapp), on port 8001 of the private network |
| `/signin`, `/api/v1/auth/*` | Sign-in with Google (or Microsoft, for the tenants in `MS_TENANT_ID`) |
| `/` | Goes to `/admin` |
| `/health` | `{"ok": true}` when the database answers; `503` when an SQL app is set up but port 8001 is not listening |

The code is in `api/app/`: `main.py` puts the parts together, `auth/` signs people in, `connector.py` is Hippo's OAuth (with `CALLBACKS`, the return addresses it accepts, and `APPS`, the apps) and the MCP plumbing, `hippo.py` is the Hippo connector and the People page, `mongo.py` and `storage.py` are the MongoDB and object store APIs and the connector's tools for them, `sql.py` and `sqlwire.py` are SQL for apps (with `SQL_APPS`, the apps), `db.py` is the service's own connection pool, and `settings.py` reads every setting from the environment. HIPPO_API.md describes every endpoint.

Some names are from before Hippo. The OAuth scope and the session cookie are still called `bomtree`, so existing connectors and sessions keep working. The service's own database login (`DATABASE_URL`) is still `bomtree_app`: it looks people up and records sign-ins, while each person's SQL runs as the login of their Hippo level (below).

## Hippo

Hippo's Postgres is one database. BOMTree is one part of it, the `bomtree` schema. What is shared lives in the `hippo` schema: people (`hippo.users`), each person's Hippo level (`hippo.access`), which agents may change which schema (`hippo.writers`) and the change log (`hippo.change_log`). Each new area (costs, stock, lead times ...) gets its own schema; so far `processing` (Blue's processing data), `buzz` (file 9) and `uyumsoft` (file 10).

| Level | May do | Runs as |
| --- | --- | --- |
| read | read every table | `hippo_read` |
| write | also add, change and remove rows (not people, rights or the log) | `hippo_write` |
| admin | also change structure (schemas, tables, columns, constraints, indexes, views, functions, triggers, grants) and manage people | `hippo_admin`, which owns the tables |

- **Who gets in:** only people a Hippo admin added in the People page. A company address must use the company's Google Workspace account; Microsoft sign-in only for the tenants in `MS_TENANT_ID`. Someone with BOMTree roles and no Hippo level can sign in, but reaches nothing: BOMTree roles are only what BOMTree's database functions check.
- **Hippo connector** (`<PUBLIC_URL>/hippo/mcp`), signed in with Hippo's own OAuth. `query` reads. `run_sql` changes: the first call is a preview that is undone; `confirm: true` saves it. One statement per call, and Postgres itself refuses a second one. Each person's SQL runs as the login of their level, so Postgres, not the service, decides what they may do. Its `mongo` and `storage` tools reach MongoDB and the object store (below).
- **People page** (`<PUBLIC_URL>/admin`, Hippo admins only): add people, switch them off, set their Hippo level and BOMTree roles. Hippo always keeps one active admin. People are switched off, not deleted, because history points at them.
- **Change log.** Every change saved through the connector or the People page is in `hippo.change_log`, with the person, the agent, the reason and the Books note. Structure changes made any other way (psql, scripts) get there by an event trigger. No level can change or remove its rows.
- **Agents** (file 7). Several agents can share one person's sign-in, so every change made through the connector names its agent (`agent`). The name is kept in `bomtree.audit_log.agent` and `hippo.change_log.agent`. `hippo.writers` lists which agents may change a schema's tables; a schema with no rows there is open to every agent. `bomtree` lists `Blue`, `BOMTree page` and `BOMTree app` (the last two are the names the removed app used). It is not a lock (agents name themselves); it stops honest mistakes. Changes made without an agent name (psql, scripts, the People page) are not checked. A Hippo admin changes the list with `run_sql` (`INSERT INTO hippo.writers VALUES ('<schema>', '<agent>')`), and after adding a table to a listed schema runs `SELECT hippo.guard_schema('<schema>')` so the new table is checked too.
- **MongoDB and the object store** (`/api/v1/mongo`, `/api/v1/storage`; see HIPPO_API.md). REST APIs, signed in with the connector's OAuth token or the session cookie, by the same levels: read reads; write changes documents and files; admin also changes structure (databases, collections, indexes, any MongoDB command, a whole folder of files, the bucket's CORS rules). MongoDB runs as one login, so Hippo checks the level, not MongoDB. Every change goes in `hippo.change_log` before it runs (if the log can't be written, nothing changes); a change that fails gets a second row, because part of it may have happened. The connector offers the same as its `mongo` and `storage` tools (changes name their agent).
- **Apps** (see HIPPO_API.md). An app is a separate service that people sign in to with Hippo's OAuth; the first is the Uyumsoft connector. The app swaps the person's token for its own (a token exchange) and then reaches only its own MongoDB databases and bucket keys, through the REST APIs. Apps are listed in `APPS` in `api/app/connector.py`.
- **SQL apps** (HIPPO_API.md section 12a). An app with its own Postgres login, such as BOMapp (`bomapp`, file 11), sends its SQL to Hippo, which runs it as that login; only Hippo holds the password. One WebSocket is one transaction, and every statement is checked first. They are listed in `SQL_APPS` in `api/app/sql.py` (see SQL for apps below).
- **Limits.** A call stops after 60 s. A structure change that waits more than 2 s for a busy table gives up, instead of holding up everyone behind it. Each level's login may hold 20 connections. Logins, superuser-only extensions and event triggers stay with `postgres`.
- **Safety.** Sign-in codes go only to the return addresses in `CALLBACKS` (`api/app/connector.py`): claude.ai's connector callback and Taraz's Buzz app hub, through which Buzz agents use Hippo, or an app on the person's own computer (`http://localhost` or `127.0.0.1`), such as Claude Code. The service's own login (`bomtree_app`) may not change people or their Hippo levels, only record sign-ins. So these change only in the People page or through a Hippo admin's `run_sql` (`hippo_admin` owns `hippo.users` and `hippo.access`); the service's login can still change BOMTree roles (`bomtree.user_roles`, file 3). Hippo admins can drop anything, so backups matter (see Backups below).
- **Never wipe and reload BOMTree.** Other schemas (`processing`, since 25 Nov 2026) point at BOMTree's items, BOMs and parts by ID, so BOMTree's rows must always be changed in place, keeping their IDs. Never `TRUNCATE ... CASCADE`: it would empty those schemas too.
- **Maintenance on live** (scripts) runs as `hippo_admin`, which owns the tables, not as `postgres`: admins can rewrite BOMTree's trigger functions, and those run as whoever fires them. Run `4_test_rules.sql` only on a copy. What must run as `postgres` (roles, files 9 and 10) starts with `SET search_path = pg_catalog, pg_temp`: `hippo_admin` may create a schema named `postgres`, which comes first in a `postgres` session's search path, and its functions would then run as superuser.

## BOMTree's data

BOMTree's tables, rules and functions come from files 1–3 and 5–8. A new BOMTree app builds on them.

- **Tables.** Items, BOMs and lines are linked by hidden ID numbers, so renaming an item can never break a tree. The views `v_current_lines` (every BOM's current lines) and `v_where_used` (where each part and item is used) are worked out live.
- **Versions.** A change to a BOM makes a new version (Draft → In review → Approved → Released), and the old released one becomes Superseded. A released version can never be edited, and older ones stay readable. `release_direct` (file 5) releases a draft at once, without review; the removed page saved BOMs that way. BOMs loaded from the sheets have version 1 marked `migrated`.
- **BT no.** (file 8). Each item's permanent number, BT-0001 ... (`items.bt_no`). Other consoles (Flow ...) link to items by it, because it never changes, also when the item is renamed (a rename changes `items.code`; the number stays). An empty number may be filled in; a number once set can't be changed, and no two items share one (removed items keep theirs, so no number is given out twice). The database hands out none: an item added without one has none until its number is written in.
- **Removed and archived.** Removed items and BOMs keep their rows, with `deleted_at` set (file 5), for history and for the BOMs that used them. `archive_item` sets `archived_at` on an item and its BOMs.
- **Safety rules inside the database.** These hold however a row is changed:
  - qty must be above 0
  - a line is a part or a sub-assembly, never both
  - a BOM can never contain itself
  - one default BOM per item
  - the person who made a version cannot approve it
  - released versions are frozen
  - the audit log can only grow
- **Functions.** Each function does one whole job, for example "save this draft" or "release this version": it checks the person's rights, checks the rules, makes the change and writes the history, together. If any part fails, nothing is saved. Rights are checked only inside the functions; the rules above hold however a row is changed.
- **Rights (RBAC).** There are 6 roles: Admin, Family owner, Designer, Reviewer, Planner and Viewer. A role can be given for all families or for one family only. The full matrix is in file 3. Roles are given in the People page, and `has_perm` checks them.

Every change is one short transaction:

```
BEGIN;
SELECT bomtree.begin_action(<user id>, 'App');                                    -- who is acting
SELECT bomtree.save_draft_lines(<user id>, <version id>, <lock number>, '<lines as JSON>');
COMMIT;
```

`<user id>` is the person's `hippo.users.id`. To record the agent and check it against `hippo.writers` (file 7), set it first, in the same transaction: `SELECT set_config('hippo.agent', '<agent>', true)`.

| Function | What it does | Permission it checks |
| --- | --- | --- |
| `create_item` | New item in a family | item.create |
| `create_bom` | New BOM option; starts as an empty v1 draft | bom.edit |
| `start_draft` | Next draft of a released BOM, with its lines copied | bom.edit |
| `save_draft_lines` | Saves a draft's full line list. Refused if someone else saved first (lock number) | bom.edit |
| `submit_version` | Draft → In review | bom.submit |
| `review_version` | Approve, reject or ask changes; never by the maker | version.approve |
| `release_version` | Approved → Released; the old one becomes Superseded | version.release |
| `release_direct` | Draft → Released at once, no review; the old one becomes Superseded (file 5) | bom.edit |
| `restore_version` | An old version comes back as a new draft | version.restore |
| `set_default_bom` | Makes a BOM the item's default | bom.edit |
| `archive_item` | Archives an item and its BOMs; refused while another BOM uses it | item.archive |
| `raise_change_request` / `decide_change_request` | Change request; approving opens the linked draft | cr.create / cr.approve |
| `add_user` | Adds a person (or switches them back on) with one BOMTree role. It checks no right: it is for the first admin, run as the owner (only `hippo_admin` and the owner may add to `hippo.users`) | none |
| `grant_role` / `revoke_role` | Gives or takes a BOMTree role | admin.manage |
| `explode(item, qty)` / `parts_needed(item, qty)` | Full multi-level BOM, and total parts for a build | read only |

Errors carry a code (their SQLSTATE):

- `BT403` no permission
- `BT404` not found
- `BT409` someone saved first, or the state does not allow it
- `BT422` a rule failed, with the line and the reason

## Where each sheet tab goes

BOMTree's data was loaded from its Google Sheets on 12 Nov 2026: the Index sheet, one sheet per family and the Blueprints sheet. This is where each tab landed.

| Sheet › tab | Table | Notes |
| --- | --- | --- |
| Index › Families | families | Each family's sheet ID is in `legacy_sheet_id` |
| Index › Items | items | "Archived" items got an archive date; BT no. went to `bt_no` later (file 8) |
| Index › Blocks | blocks | |
| Index › Conversions | conversions | New item linked when it exists |
| Index › Log | audit_log | Kept as history, source = Migration |
| Index › Library, Canvas, Tools | board_library, canvases, old_tools | |
| Index › Alternates, Alternate searches | alternates, alternate_searches | |
| Index › Design blocks, Design issues | design_blocks, design_issues | |
| Index › Where used | *(not copied)* | Worked out live by the `v_where_used` view |
| Family › BOMs | boms + bom_versions | Each BOM became version 1. Sheet status → BOM status, version state: Active → Active, Released; Under review → Under review, In review; Archived and Not to be used → Archived, Released; Needs info → Under review, Draft; Draft → Draft, Draft |
| Family › Lines | bom_lines | A component that is an item became a sub-assembly link; otherwise a part, by its Odoo code (by its name when it had none) |
| Family › Old lines | legacy_lines | |
| Family › PNP | placements | |
| Family › Design, Design nets | design_refs, design_nets | |
| Blueprints › Parts | parts.is_cmp | Marks our custom parts |

## Building the database

The live database is built. This is how to build another, empty one (a staging or test database); a copy of the live data comes from a dump (see Backups). The commands are for PowerShell, run from this folder, against the database's public address: in Railway, the Postgres service's `DATABASE_PUBLIC_URL`, which logs in as `postgres`, the owner (`DATABASE_URL` is private to the project). If `psql` is not installed, Docker Desktop can run it, as below. Client version 18 works with Postgres 16, 17 or 18.

```powershell
$env:BOMTREE_DB = "<DATABASE_PUBLIC_URL from Railway>"
function psql { docker run --rm -i -v "${PWD}:/w" -w /w postgres:18 psql @args }
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 1_schema.sql
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 2_rules_and_transactions.sql
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 3_security_and_seed.sql
psql $env:BOMTREE_DB -c "SELECT bomtree.add_user('first.admin@example.com', 'First Admin', 'admin')"
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 5_page_editing.sql
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 6_hippo.sql
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 7_agents_and_drafts.sql
psql $env:BOMTREE_DB -v ON_ERROR_STOP=1 -f 8_bt_no.sql
```

- The first admin is added before file 6, because file 6 makes BOMTree's admins for all families the first Hippo admins. Everyone else is added in the People page.
- File 6 moves people to `hippo`, makes `hippo_admin` the owner of BOMTree's tables and functions, and adds the event trigger that logs structure changes, so it runs as a superuser (`postgres` on Railway).
- After file 7, `SELECT to_regclass('hippo.writers'), (SELECT count(*) FROM pg_trigger WHERE tgname = 'hippo_writers')` must give the table and one trigger per BOMTree table (31 on a new database).
- On a database in use, run files 7 and 8 as one query each, as their headers say, so their locks last a moment: `psql $env:BOMTREE_DB -X -c (Get-Content 7_agents_and_drafts.sql -Raw)`. psql must print `BEGIN` ... `COMMIT`. Windows PowerShell 5.1 splits a command at double quotes inside it, and psql then runs only the first comment lines and still exits 0, so these files have none.

Then give the logins a password (hex, so the URLs need no escaping). Send each on its own:

```powershell
psql $env:BOMTREE_DB -c "ALTER ROLE bomtree_app LOGIN PASSWORD '...'"
psql $env:BOMTREE_DB -c "ALTER ROLE hippo_read LOGIN PASSWORD '...'"
psql $env:BOMTREE_DB -c "ALTER ROLE hippo_write LOGIN PASSWORD '...'"
psql $env:BOMTREE_DB -c "ALTER ROLE hippo_admin LOGIN PASSWORD '...'"
```

`bomtree_app` is the service's own login. It can read and write, but it cannot delete items, BOMs or history. It may only add rows to the audit log (the service records each sign-in there), never change or remove them. `bomtree_readonly` only reads (reports); give it a password the same way if it is used.

### Buzz chat archive (file 9)

A service outside Railway copies Buzz channel messages into `buzz`, as the login `buzz_archiver`; only Hippo admins read them. Live in the production database since 27 Nov 2026.

- Run `9_buzz.sql` as `postgres`, never as `hippo_admin`: what `hippo_admin` creates becomes readable by every reader and writable by every writer (file 6), and it may not create roles. It touches no BOMTree table, so no trigger an admin could rewrite runs as `postgres`. Use `-f` (the file has double quotes): `psql $env:BOMTREE_DB -X -v ON_ERROR_STOP=1 -1 -f 9_buzz.sql`. Both files set their own `search_path` and `lock_timeout`. A re-run briefly locks `buzz.messages` (its `CREATE INDEX IF NOT EXISTS`), so with the archiver running it may give up after 2 s; run it again.
- The archiver must run no structure changes at all, not even `CREATE TEMP TABLE`, and must send one statement per query with parameters: the change log copies the query text of every structure change, chats included, where every reader sees it.
- Logins and roles are server-wide, so this is done once (done 27 Nov 2026): `buzz_archiver` was created with a SCRAM verifier instead of the password (the password never reached the server or its logs), `CONNECTION LIMIT 10`, and `ALTER ROLE buzz_archiver SET log_min_error_statement = 'panic'` and `SET log_error_verbosity = 'terse'`, so a failed write never copies chat text into Railway's logs (tested). Then `GRANT buzz_reader TO hippo_admin`. To change the password: `\password buzz_archiver` in psql as `postgres`.
- Afterwards `psql $env:BOMTREE_DB -X -v ON_ERROR_STOP=1 -f 9_buzz_check.sql` must end with `buzz checks passed`.
- Through the Hippo connector, admins read chats with `run_sql` (its preview returns rows): `query` runs as `hippo_read`, which cannot. An admin can still re-share chats (a view or a copy in a schema they own is readable by every reader), so a Hippo admin is a chat reader.
- Railway's TCP proxy cannot limit who connects by IP, and Postgres sees only the proxy's address, so the limits are the password, TLS (`sslmode=require` on the client) and what the login may do.

### Uyumsoft e-faturas (file 10)

A daily job (Railway, its own project) copies every e-fatura into `uyumsoft.invoices` (Uyumsoft's list fields, the UBL and the PDF). It never touches Odoo: bills are booked from these rows by hand, from chat. It writes as the login `uyumsoft_sync`, which may only read, add and update that table. Every Hippo reader reads it (the Hippo connector's `query`); nobody else writes it, because bills are booked from it.

- Run `10_uyumsoft.sql` as `postgres`, as file 9: `psql $env:BOMTREE_DB -X -v ON_ERROR_STOP=1 -1 -f 10_uyumsoft.sql`.
- Then the login, once, in psql as `postgres`: `CREATE ROLE uyumsoft_sync LOGIN CONNECTION LIMIT 2 IN ROLE uyumsoft_writer;` and `\password uyumsoft_sync`. The job's `HIPPO_URL` is the TCP proxy address with this login, over TLS.

### SQL for apps (BOMapp, file 11)

BOMapp, the BOMTree app, is the Railway service `bomapp` in this project. It never connects to Postgres: its SQL goes to Hippo's SQL route (`/api/v1/sql`, HIPPO_API.md section 12a), which runs it as the login `bomapp`. Only Hippo's variable `BOMAPP_DB_PASSWORD` holds that password; BOMapp holds only its client secret (`HIPPO_CLIENT_SECRET`), whose SHA-256 is Hippo's `BOMAPP_SECRET_SHA256`.

- **File 11** (done on live on 17 Dec 2026) and the login `bomapp`: as the header of `11_bomapp.sql` says, then `11_bomapp_check.sql` as `bomapp`. BOMapp keeps a byte-for-byte copy of file 11 and of `api/app/sqlwire.py`: change them here, then copy them there.
- **Port 8001.** Hippo serves the route for BOMapp on port 8001 (`SQL_PORT`), which only Railway's private network reaches. Never put a domain or a TCP proxy on port 8001. The public domain serves it only to BOMapp on a laptop (`bomapp-dev`), with its own secret. `/health` answers `503` while BOMapp is set up and port 8001 is not listening, so such a deploy never goes live.
- **Deploys.** Every Hippo deploy cuts BOMapp's open transactions (they get "try again"), so deploy outside 06:00-14:00 UTC, when BOMTree is written most.
- **The `bomapp` password.** Set by `postgres` and kept only in Hippo's `BOMAPP_DB_PASSWORD` (and your password manager: the check file needs it). To change it, in a quiet hour:
  1. Make a long random hex password: `$b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); -join ($b | ForEach-Object { $_.ToString('x2') })`.
  2. On Hippo, set `BOMAPP_DB_PASSWORD` to it, without deploying yet.
  3. In psql as `postgres` (`docker run --rm -it postgres:18 psql $env:BOMTREE_DB -X`): `\password bomapp`. Only a SCRAM verifier reaches the server.
  4. Deploy Hippo at once. Open connections stay signed in; until the new deploy is live (a minute or two), BOMapp's transactions that need a new connection get "try again". Then the new deploy's log must say `sql bomapp: the database login bomapp works` (Hippo logs in once at startup; a wrong password shows as `can't log in to the database`, while `/health` stays 200 so Hippo's other apps are not held up).
- **BOMapp's client secret.** `C:\Python314\python.exe -I api\sql_keys.py`, logged in to Railway (`railway login`), makes a new one, sets it on `bomapp` and its SHA-256 on Hippo, and shows neither; then deploy Hippo, then `bomapp` (about a minute of "try again"). For no gap, put both hashes in `BOMAPP_SECRET_SHA256`, comma-separated, until `bomapp` runs with the new secret, then remove the old one.
- **BOMapp on a laptop** (live data): `C:\Python314\python.exe -I api\sql_keys.py dev <file>` sets the SHA-256 of a new secret as Hippo's `BOMAPP_DEV_SECRET_SHA256` and writes the secret into `<file>` (without a file it prints it once). Deploy Hippo. The laptop's `DATABASE_URL` is `postgresql+hippo://bomapp-dev:<that secret>@<Hippo's domain>`; it holds no database password.

## Setting up the Hippo service

1. **MongoDB and the bucket**, in the same Railway project as Postgres: a `MongoDB` service (Railway's MongoDB template, EU West, private network only) and a bucket `hippo-files` (region `ams`). MongoDB has no TLS, so never add Public Access to it.
2. In Railway, a new service from this GitHub repo with root directory `api`, Dockerfile path `Dockerfile`, health check path `/health` (set on the service: Railway no longer reads `railway.json`), a generated domain on port 8000, and these variables:

    ```
    BOMTREE_APP_PASSWORD=<the bomtree_app password>
    DATABASE_URL=postgresql://bomtree_app:${{BOMTREE_APP_PASSWORD}}@${{Postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/${{Postgres.PGDATABASE}}
    ENVIRONMENT=production
    PORT=8000
    PUBLIC_URL=https://<the Hippo service's domain>
    SECRET_KEY=<a long random string>
    GOOGLE_CLIENT_ID=...
    GOOGLE_CLIENT_SECRET=...
    HIPPO_READ_PASSWORD, HIPPO_WRITE_PASSWORD, HIPPO_ADMIN_PASSWORD
    HIPPO_READ_URL=postgresql://hippo_read:${{HIPPO_READ_PASSWORD}}@${{Postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/${{Postgres.PGDATABASE}}
    HIPPO_WRITE_URL=postgresql://hippo_write:${{HIPPO_WRITE_PASSWORD}}@${{Postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/${{Postgres.PGDATABASE}}
    HIPPO_ADMIN_URL=postgresql://hippo_admin:${{HIPPO_ADMIN_PASSWORD}}@${{Postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/${{Postgres.PGDATABASE}}
    MONGO_URL=${{MongoDB.MONGO_URL}}
    AWS_ENDPOINT_URL=${{hippo-files.ENDPOINT}}
    AWS_S3_BUCKET_NAME=${{hippo-files.BUCKET}}
    AWS_ACCESS_KEY_ID=${{hippo-files.ACCESS_KEY_ID}}
    AWS_SECRET_ACCESS_KEY=${{hippo-files.SECRET_ACCESS_KEY}}
    AWS_DEFAULT_REGION=${{hippo-files.REGION}}
    RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30
    BOMAPP_DB_PASSWORD=<the bomapp password: set by postgres with \password, kept only here>
    BOMAPP_DATABASE_URL=postgresql://bomapp:${{BOMAPP_DB_PASSWORD}}@${{Postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/${{Postgres.PGDATABASE}}
    BOMAPP_SECRET_SHA256, BOMAPP_DEV_SECRET_SHA256    (set by api/sql_keys.py)
    ```

    Without the `HIPPO_*` ones the connector and the People page stay off; without `MONGO_URL` and the `AWS_*` ones, the MongoDB and object store APIs answer 503; without the `BOMAPP_*` ones, BOMapp's SQL is refused (see SQL for apps). Leave `SQL_PORT` unset (8001), and never put a domain or a TCP proxy on port 8001. In production the service won't start with an unsafe setting: a short or default `SECRET_KEY`, `DEV_LOGIN=1`, no sign-in provider, `MS_CLIENT_ID` without `MS_TENANT_ID`, or a `BOMAPP_DATABASE_URL` that does not log in as `bomapp`. The other settings (Microsoft sign-in: `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_ID`; `COMPANY_DOMAINS`, `SESSION_HOURS`, `AWS_S3_URL_STYLE`) are in `api/app/settings.py`.

    Don't change `PUBLIC_URL` once connectors use it, nor serve Hippo on a second domain: clients send their Hippo address as `resource` on every refresh (see Apps in HIPPO_API.md), Hippo answers `invalid_target` to any other origin, and each existing connector then has to be added again.
3. In Google Cloud, add `<PUBLIC_URL>/api/v1/auth/callback` to the OAuth client's authorized redirect URIs.
4. In claude.ai, an organization owner adds a custom connector named **Hippo** with the URL `<PUBLIC_URL>/hippo/mcp`.

## Tests

The tests are in `api/tests/`. They need Python 3.12 (the versions in `api/requirements.txt` are the ones they passed with), a Postgres 15 or newer you may create databases on, and, for the MongoDB tests, a MongoDB. Both can run in Docker (see the top of `api/tests/conftest.py` and `api/tests/test_mongo.py`):

```bash
docker run -d --name bt-testdb -e POSTGRES_PASSWORD=x -p 55432:5432 postgres:18
docker run -d --name ht-mongo -e MONGO_INITDB_ROOT_USERNAME=mongo -e MONGO_INITDB_ROOT_PASSWORD=x -p 27017:27017 mongo:8.0
pip install -r api/requirements-dev.txt
cd api
DATABASE_URL=postgresql://postgres:x@localhost:55432/postgres MONGO_URL=mongodb://mongo:x@localhost:27017/?authSource=admin python -m pytest
```

- Every run drops and rebuilds the database `bomtree_test` from files 1–3 and 5–8, and gives the logins `hippo_read`, `hippo_write` and `hippo_admin` the password `x`. Logins are server-wide, so use a Postgres of your own, never Hippo's.
- Without `MONGO_URL` the MongoDB tests are skipped. The object store tests run against moto, a local S3 from `requirements-dev.txt`.
- `conftest.py` sets `SQL_PORT=0`, so the test app opens no SQL port. `test_sql.py` runs file 11 on `bomtree_test` and makes the login `bomapp` with the password `x` (a server-wide login: one more reason to use your own Postgres). Its listener test opens a free port and checks `[::1]` too when IPv6 is on; in Docker, run the tests with `--sysctl net.ipv6.conf.all.disable_ipv6=0`, or that half is skipped.

## Backups

In Railway, open the Postgres service, then its volume's **Backups** tab, and turn on daily backups. Restoring one is done from the same tab. If the plan has no Backups tab, the copy below is the only backup, so run it every day.

Keep a copy outside Railway too: save a dump and put it in Google Drive.

```powershell
docker run --rm -v "${PWD}:/w" -w /w postgres:18 pg_dump $env:BOMTREE_DB --format=custom --file="hippo-$(Get-Date -Format yyyy-MM-dd).dump"
```

Once a month, restore a dump into a throwaway local database, to be sure it works:

```powershell
docker run -d --name hippo-restore-test -e POSTGRES_PASSWORD=test postgres:18
docker cp hippo-<date>.dump hippo-restore-test:/tmp/b.dump
docker exec hippo-restore-test pg_restore -U postgres -d postgres --no-owner --no-privileges /tmp/b.dump
docker rm -f hippo-restore-test
```

Backups taken just before going live (17 Nov 2026; pg_dump, restore tested) are kept outside the repo.

MongoDB: turn on the MongoDB volume's backups in the dashboard (MongoDB › Backups). The bucket has neither backups nor versions: a deleted or replaced file is gone.
