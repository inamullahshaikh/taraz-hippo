# Hippo API reference

Everything the Hippo server answers, for connecting another app, agent or MCP client. Taken from the code in `api/app/` (`main.py`, `connector.py`, `hippo.py`, `mongo.py`, `storage.py`, `auth/`, `routers/sheets.py`, `sheetwrite.py`) and the SQL files.

## 1. Where

| Service | Base URL | Deploys |
|---|---|---|
| **Hippo** | `https://hippo-production-76cdc1ed.up.railway.app` | from GitHub `main` (root `api/`) on every push |
| **bomtree-app** | `https://bomtree-app-production.up.railway.app` | by hand only |

Both run the same code, so both answer every endpoint below. Each has its own `SECRET_KEY`, so a token from one service doesn't work on the other. Use **Hippo** for new integrations.

| Path | What it is | Auth |
|---|---|---|
| `/hippo/mcp` | **Hippo connector** (MCP): SQL over the whole database, MongoDB and the object store | OAuth bearer token |
| `/mcp` | **BOMTree connector** (MCP): BOMTree as Google-Sheets-shaped tabs, plus SQL | OAuth bearer token |
| `/oauth/*`, `/.well-known/*` | OAuth 2.1 server for both connectors and for apps (section 12) | none |
| `/api/v1/mongo/...` | **MongoDB** REST API (section 10) | OAuth bearer token or session cookie |
| `/api/v1/storage/...` | **Object store** REST API (section 11) | OAuth bearer token or session cookie |
| `/api/v1/...` (the rest) | REST used by the web pages | session cookie |
| `/admin` | People page (Hippo admins) | session cookie |
| `/signin`, `/` | sign-in page; `/` goes to `/admin` on Hippo | none |
| `/health` | `{"ok": true}` when the database answers | none |

The files `routers/catalog.py`, `ops.py`, `parts.py`, `versions.py`, `work.py` and `blue.py` are in the repo but **not mounted**. Their paths (`/api/v1/items`, `/api/v1/versions/...` and so on) return 404.

## 2. Ways in

1. **MCP + OAuth** (recommended). A person signs in once with Google (or Microsoft) and the client then acts as that person, with that person's rights. Any MCP client that supports remote HTTP servers with OAuth works.
2. **REST with a session cookie.** Only usable from a browser on the same site (the cookie is `SameSite=Lax`). It's meant for Hippo's own pages. The MongoDB and object store APIs (sections 10 and 11) also take the OAuth bearer token from section 3, so apps and scripts that sign in themselves can use them. Agents that reach Hippo through the Hippo connector use its `mongo` and `storage` tools instead (section 5).
3. **A dedicated Postgres login.** For machine-to-machine work with no person, such as the Buzz archiver (`buzz_archiver`, file 9). The database owner creates the login and grants it a schema. There are no API keys.
4. **An app** (section 12). A separate service, such as the Uyumsoft connector, that people sign in to with Hippo's OAuth. It uses the MongoDB and object store APIs for that person, limited to its own data.

## 3. Sign-in (OAuth 2.1)

Standard MCP authorization: public clients, dynamic client registration and PKCE S256. Nothing is stored server-side: clients, codes and tokens are all signed with `SECRET_KEY`.

**Discovery**

```
GET /.well-known/oauth-protected-resource/hippo/mcp   -> {"resource": ".../hippo/mcp", "authorization_servers": [base], ...}
GET /.well-known/oauth-protected-resource             -> the same, for /mcp
GET /.well-known/oauth-authorization-server           -> issuer, authorize/token/register endpoints, S256, scope "bomtree"
```

A call without a token gets `401` with `WWW-Authenticate: Bearer resource_metadata="<base>/.well-known/oauth-protected-resource/hippo/mcp"`.

**1. Register:** `POST /oauth/register` (JSON)

```json
{"client_name": "My app", "redirect_uris": ["http://localhost:8765/callback"]}
```

Returns `201` with a `client_id` (a signed string) and `token_endpoint_auth_method: "none"`.

> **Allowed `redirect_uris`.** Only these are accepted:
> - `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`
> - `https://buzz.taraztechnologies.com/hub/connect/callback`
> - any `http://localhost:*` or `http://127.0.0.1:*` address (CLIs, desktop apps, local scripts)
>
> A web app hosted anywhere else needs its callback added to `CALLBACKS` in `api/app/connector.py`. Push to `main` and Hippo redeploys; bomtree-app needs a hand deploy. Any other address gets `400 invalid_redirect_uri`.

**2. Authorize:** send the person's browser to

```
GET /oauth/authorize?response_type=code&client_id=...&redirect_uri=...&state=...&code_challenge=<S256>&code_challenge_method=S256
```

If the person isn't signed in, they go through `/signin` (Google or Microsoft) and come back. They then see a consent screen ("*App* wants to read and change BOMTree and Hippo as *email*") with **Allow** and **Deny**. Allow redirects to `redirect_uri?code=...&state=...`; Deny redirects with `error=access_denied`. The code is valid for 5 minutes.

**3. Token:** `POST /oauth/token` (form-encoded)

```
grant_type=authorization_code&code=...&redirect_uri=...&client_id=...&code_verifier=...
grant_type=refresh_token&refresh_token=...&client_id=...
```

The reply is `{"access_token", "token_type": "Bearer", "expires_in": 3600, "scope": "bomtree", "refresh_token"}`.

- The access token lasts **1 hour** and the refresh token **30 days**. Every refresh issues a new refresh token, so a client that refreshes at least once every 30 days never has to sign in again.
- A token works on `/hippo/mcp`, `/mcp` and the MongoDB and object store APIs of the service that issued it. A sign-in made for an app (`resource`, section 12) is the exception: its token works only in that app's token exchange.
- **Revoking access:** a Hippo admin switches the person off in `/admin`. Every call then fails at once ("Your access was switched off"). There is no per-token revoke. Object store links the person already got keep working until they expire (section 11).
- Only people a Hippo admin added in `/admin` can sign in. A company-domain address must use the company's Google Workspace account.

## 4. MCP transport (both connectors)

- JSON-RPC 2.0 over `POST`, with header `Authorization: Bearer <access_token>`. Replies are plain JSON: no SSE stream, no `Mcp-Session-Id`, so each call stands alone. `GET` returns `405`.
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`. A notification (no `id`) gets `202`. A batch (JSON array) gets an array back. Any other method gets error `-32601`.
- Protocol versions: `2025-11-25` (the default), `2025-06-18`, `2025-03-26`, `2024-11-05`. The server echoes the version the client asks for if it knows it.
- A tool result looks like `{"content": [{"type": "text", "text": "<json>"}], "structuredContent": {...}}`. A result that is a list comes as `{"result": [...]}` in `structuredContent`. Numbers and dates arrive as text, exactly as Postgres has them. A failure is `{"content": [{"type": "text", "text": "<message>"}], "isError": true}` inside a normal JSON-RPC result.
- Tools have no `readOnlyHint`. When a hub asks which tools are read-only, the answer is `query` (Hippo), or `list_tabs`, `get_values` and `query` (BOMTree).

```bash
curl -s -X POST "$HIPPO/hippo/mcp" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"query","arguments":{"sql":"SELECT count(*) FROM bomtree.items"}}}'
```

Claude Code: `claude mcp add --transport http hippo https://hippo-production-76cdc1ed.up.railway.app/hippo/mcp`. It signs in through a localhost callback.

## 5. Hippo connector: `/hippo/mcp`

Server name `Hippo`. You need a Hippo level (`read`, `write` or `admin`; set in `/admin`). Your SQL runs **as the Postgres login for your level**, so Postgres itself enforces what you may do.

| Level | Login | May |
|---|---|---|
| read | `hippo_read` | read every table except `buzz` |
| write | `hippo_write` | also insert, update and delete rows. Not people, rights or the logs. |
| admin | `hippo_admin` (owns the tables) | also change structure (schemas, tables, columns, constraints, indexes, views, functions, triggers, grants) and read `buzz` |

### `query`
Runs one read-only statement.

| Arg | Type | |
|---|---|---|
| `sql` | string, required | one statement |

- **Needs:** `read`.
- **Returns:** `{status, columns, rows: [[...]], truncated}` with at most 500 rows (`truncated: true` when there were more). A statement that returns no rows gives `{status, rowcount}`.
- Runs in a `READ ONLY` transaction as `hippo_read`, so it can't read `buzz`.

### `run_sql`
Changes data or structure with one statement.

| Arg | Type | |
|---|---|---|
| `sql` | string, required | one statement |
| `reason` | string, required | why, in one sentence; goes in the change log |
| `agent` | string, required | your agent name; checked against `hippo.writers` |
| `books_note` | string | the Books note that records the decision |
| `confirm` | boolean | `true` saves; leave it out for a preview |

- **Needs:** `write`. Structure changes need `admin`.
- **Preview** (no `confirm`): the statement runs and returns its result, then everything is rolled back. Reply: `{..., saved: false, note}`. Side effects outside the transaction still happen; for example, sequences advance.
- **Confirm:** the change is saved and a row goes into `hippo.change_log` (person, agent, statement, reason, Books note). Reply: `{..., saved: true}`.
- Because a preview returns rows, admins read `buzz` with an unconfirmed `run_sql`.

**Both SQL tools:**
- One statement per call. A second statement after `;` is refused by Postgres (prepared statement).
- No transaction commands (`BEGIN`, `COMMIT`, `SET`, `LOCK`, ...): each call is one transaction.
- Timeouts: `statement_timeout` 60 s, `lock_timeout` 2 s, connect timeout 5 s.
- Each level's login is limited to 20 connections.
- Always write `schema.table` (no search path is set).

### `mongo` and `storage`
MongoDB (section 10) and the object store (section 11) for connector clients. Each call names an `action`. It runs the REST API's own code, with the same levels, limits and change log.

| Tool | read | write adds | admin adds |
|---|---|---|---|
| `mongo` | `databases`, `collections`, `indexes`, `find`, `get`, `count`, `distinct`, `aggregate` | `insert`, `replace`, `update`, `delete` | `create_collection`, `rename_collection`, `drop_collection`, `drop_database`, `create_index`, `drop_index`, `command`; `aggregate` with `$out`/`$merge` |
| `storage` | `list`, `info`, `read`, `link` (GET), `cors` (read) | `write`, `copy` (`move: true` moves), `delete` (`key` or `keys`), `link` (`method: PUT`) | `delete` with `prefix`; `cors` with `rules` |

- **Arguments** are named as in the REST bodies: `db`, `collection`, `filter`, `projection`, `sort`, `skip`, `limit`, `id`, `document`, `update`, `many`, `upsert`, `pipeline`, `key`, `name`, `options`, `keys`, `command`; for `storage`: `key`, `prefix`, `delimiter`, `text` or `base64`, `content_type`, `method`, `expires`, `source`, `target`, `move`, `keys`, `rules`. `tools/list` describes each one.
- **`id`** (`get`, `replace`) is the `_id` as Extended JSON, of any type: `42`, `"abc"`, `{"$oid": "..."}`.
- **Changes** must name the `agent`, as `run_sql`'s do, and may give `reason` and `books_note`. They are saved at once, with no preview: MongoDB and the bucket can't undo.
- **Files in a call** (`read`, `write`) are at most 1 MB: as `text`, or `base64` when they aren't UTF-8 text. Bigger files go through `link`.
- **Pages:** `find` and `aggregate` give at most 1000 documents and about 1 MB a call (`more: true`: page on with `skip`).
- **`storage` `delete`** takes exactly one of `key`, `keys` or `prefix`.
- **A partly done insert** says how many documents went in before it stopped, so a retry can leave them out.
- **Busy:** each tool runs at most 4 calls at once; past that it answers busy.

## 6. BOMTree connector: `/mcp`

Server name `BOMTree`. It shows BOMTree in the shape of the Google Sheets it replaced and enforces BOMTree **roles** (section 7), not Hippo levels.

| Tool | Args | Needs | Does |
|---|---|---|---|
| `list_tabs` | none | signed in | Lists the Index sheet, each family's sheet and Blueprints, each with its `spreadsheetId` and tab names |
| `get_values` | `spreadsheetId`, `range` | `bom.read_released` | Reads a tab or A1 range, header row first: `{range, values: [[...]]}`. Trailing empty cells are dropped, as in the Sheets API. |
| `update_values` | `spreadsheetId`, `range`, `values`, `agent`, optional `base` | `bom.edit` (family tabs), or edit rights somewhere (Index tabs) | Writes into a range and saves it: `{updatedRange, conflicts}` |
| `append_values` | the same | the same | Adds rows at the end of a tab |
| `query` | `sql` | `bom.read_draft` in every family | One read-only statement over the `bomtree` tables (no schema prefix needed). At most 500 rows, 15 s. |
| `run_sql` | `sql`, `agent` | `admin.manage` (BOMTree admin) | One data-changing statement, 30 s. Saved at once: **no preview**. Use the Hippo connector for structure changes. |

**Ranges:** `'Items'!A:M`, `'Lines'!A1:F20`, `'BOMs'!F12` (a single cell). Quote tab names that contain spaces.

**Tabs:**

| Sheet | Tabs |
|---|---|
| Index | Families, Items, Conversions, Where used, Log, Library, Canvas, Tools, Blocks, Alternates, Alternate searches, Design blocks, Design issues |
| each family | BOMs, Lines, Old lines, PNP, Design, Design nets |
| Blueprints | Parts (column A: custom part codes) |

**How writes are saved:**
- The tab is rebuilt with your change and compared row by row with what was there, by key: Items by Item, BOMs by BOM, Lines by BOM (all of a BOM's lines together), Blocks by block. Other tabs are saved whole.
- A changed BOM becomes a new released version; the history is kept.
- You can't change the header row. Writes to `Families` and `Parts` are refused (admins change those in the database). Writes to `Where used` are ignored: the database works it out.
- `base` (optional) is the tab's data rows as you saw them. A row that changed in the database since then isn't overwritten; it comes back in `conflicts`. Leave `base` out to write over the current data.
- `Items` column M (`BT no.`) can only be filled when it is empty, with `BT-####`. Changing a number that is set, or giving a number another item has, is refused (`422`).
- BOM status values: Active, Draft, To review / Under review, Archived.

## 7. Rights

**BOMTree roles** (in `bomtree.user_roles`, set in `/admin`; each for one family or all families):

| Role | Permissions |
|---|---|
| admin | everything, including `admin.manage` |
| family_owner | everything except `admin.manage` |
| designer | read + `item.create`, `bom.edit`, `import.run`, `bom.submit`, `version.restore` |
| reviewer | read + `version.approve` |
| planner | read (drafts in every family) |
| viewer | `bom.read_released` only |

"Read" means `bom.read_released`, `bom.read_draft`, `cost.read`, `export.create`, `comment.create` and `cr.create`. Check a person with `SELECT bomtree.has_perm(<user id>, '<perm>', <family id or NULL>)`.

**Agent names (`hippo.writers`):** every change through either connector must name its `agent`. The name is kept in `bomtree.audit_log.agent` and `hippo.change_log.agent`.
- `hippo.writers` lists which agents may change a schema's tables. A schema with no rows there is open to every agent.
- **`bomtree` is limited to `Blue`, `BOMTree page` and `BOMTree app`.** A new integration that must write BOMTree needs a Hippo admin to run `INSERT INTO hippo.writers VALUES ('bomtree', '<agent>')` (with `run_sql`). Otherwise its writes fail with `BT403`.
- The check is not a lock (agents name themselves); it stops honest mistakes.
- After adding a table to a listed schema, an admin runs `SELECT hippo.guard_schema('<schema>')`.

## 8. What's in the database

Find tables and columns:

```sql
SELECT table_schema, table_name FROM information_schema.tables
WHERE table_schema NOT IN ('pg_catalog', 'information_schema');
```

| Schema | Holds |
|---|---|
| `hippo` | `users`, `access` (levels), `writers`, `change_log` (append-only; every change through Hippo, and every structure change however it was made) |
| `bomtree` | `families`, `items` (with `bt_no`), `parts`, `boms`, `bom_versions`, `bom_lines`, `blocks`, `alternates`, `alternate_searches`, `placements`, `design_refs`, `design_nets`, `design_blocks`, `design_issues`, `board_library`, `canvases`, `conversions`, `legacy_lines`, `old_tools`, `change_requests`, `approvals`, `comments`, `attachments`, `imports`, `odoo_jobs`, `audit_log`, `roles`, `permissions`, `role_permissions`, `user_roles`, `migration_runs`. Views: `v_current_lines`, `v_where_used`. |
| `processing` | Blue's processing data; points at BOMTree's items, BOMs and parts by ID |
| `buzz` | Buzz chat archive (`channels`, `people`, `messages`, `message_edits`, `sync_state`); Hippo admins only |

**BOMTree functions** (call them with `run_sql`; they check rights and write the audit log). `p_user` is the person's `hippo.users.id`.

| Reads | Changes |
|---|---|
| `explode(item_code, qty = 1, option = NULL)` gives the full tree with level, path, component, code, qty_each, qty_total, ref_des | `create_item(p_user, code, prefix, family_code, level, description, built_by, odoo_code, notes)` |
| `parts_needed(item_code, qty = 1)` gives a flat parts list (code, component, qty_total) | `create_bom(p_user, item_id, option = 'Standard', is_default, when_to_use, notes)` |
| `item_descendants(item_id)` | `start_draft(p_user, bom_id)` and `open_draft(p_user, bom_id, change_request_id, ...)` |
| `has_perm(user_id, perm, family_id)` | `save_draft_lines(p_user, version_id, expected_lock, lines jsonb)` |
| | `submit_version`, `review_version(p_user, version_id, decision, comment)`, `release_version`, `release_direct`, `restore_version` |
| | `set_default_bom`, `archive_item`, `raise_change_request(p_user, bom_id, reason, impact, priority)`, `decide_change_request(p_user, cr_id, approve)` |
| | `grant_role` and `revoke_role`; prefer the People page |

## 9. REST endpoints (session cookie)

The cookie is called `bomtree` and lasts 12 hours. Errors look like `{"detail": {"code", "message"}}` or `{"detail": "<text>"}`.

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/v1/auth/config` | | `{google, microsoft, dev_login}`: which sign-ins are on |
| `GET /api/v1/auth/login?provider=google\|microsoft&next=/path` | | redirects to the provider |
| `GET /api/v1/auth/callback` | | provider callback; sets the session, then redirects to `next` |
| `POST /api/v1/auth/logout` | | `{ok: true}` |
| `GET /api/v1/me` | | `{user: {id, email, name}, roles: [{role, family}]}` |
| `POST /api/v1/sheets/get_values` | `{spreadsheetId, range}` | same as the `get_values` tool |
| `POST /api/v1/sheets/update_values` | `{spreadsheetId, range, values, base?}` | `{updatedRange, conflicts}`; agent is always `BOMTree app` |
| `POST /api/v1/sheets/append_values` | the same | the same |
| `GET /api/v1/hippo/people` | | Hippo admins: `{me, people: [{id, email, name, active, last_login_at, access, roles}], roles, families}` |
| `POST /api/v1/hippo/people` | `{id?, email, name, active, access: read\|write\|admin\|null, roles: [{role, family?}]}` | Hippo admins: adds (no `id`) or updates a person, sets their level and **exactly** these roles, and returns the new listing. Refused if no active admin would be left (`409`). |

## 10. MongoDB: `/api/v1/mongo`

REST over Hippo's MongoDB. Sign in with the OAuth token (`Authorization: Bearer <access_token>`, section 3) or the session cookie. Your Hippo level decides what you may do:

| Level | May |
|---|---|
| read | list databases, collections and indexes; read documents (find, count, distinct, aggregate) |
| write | also insert, replace, update and delete documents, in collections that already exist |
| admin | also create, rename and drop collections and databases; create and drop indexes; aggregate with `$out` or `$merge`; run any database command |

- **Extended JSON.** Documents go both ways as MongoDB Extended JSON (relaxed): `{"$oid": "..."}`, `{"$date": "2026-12-01T00:00:00Z"}`, `{"$numberDecimal": "1.50"}`. Plain numbers, strings, arrays and objects are themselves. Whatever comes out can go back in as it is: UUIDs come as `{"$binary": {..., "subType": "04"}}` (or `"03"` from older drivers), and `{"$uuid": "..."}` is accepted too.
- **Document ids in paths.** `{id}` may hold `/`. By default (`id_type=auto`) it is an ObjectId when it is 24 hex digits, otherwise a string. Say what it is for anything else: `?id_type=string` (24 hex digits that are a string), `?id_type=number` (`/documents/42`), or `?id_type=json` for Extended JSON (`/documents/{"$numberLong":"7"}`, percent-encoded).
- **MongoDB's own data.** The `admin`, `config` and `local` databases and `system.*` collections can only be reached with an admin's `command`.
- **Limits.** Reads and changes stop after 60 s (`504`). A page holds at most 1000 documents and about 32 MB. `more: true` means there are more; page with `skip`, or filter on a sorted field. At most 8 calls run at once; past that, `503` with `Retry-After`.
- **Aggregation below admin.** Read and write levels can't use `$out` or `$merge`. `$lookup`, `$graphLookup` and `$unionWith` must name a collection in the same database: `from` is a name, not `{db, coll}`.
- **Change log.** Every change goes in `hippo.change_log` before it runs: who, `mongo insert 3`, `mongo update many` and so on, the namespace, and the filter, update or documents. Filters and updates go in whole; documents' contents are cut at 4000 characters after their `_id`s; passwords are blanked. A second row follows when the outcome says more (`mongo update many: 3 changed`, `...: changed nothing`) or when the change failed: then part of it may have happened, since a many-document update stops at the first document it can't change. The second row's statement names the first (`outcome of change_log #1234`). If the log can't be written, the call stops before its next step (`503`, saying which steps already ran). Admins' read-only commands (`ping`, `dbStats`, `find` ...) aren't logged. Say who and why with the headers `X-Hippo-Agent: <agent name>` (default `API`), `X-Hippo-Reason: <why>` and `X-Hippo-Books-Note: <the Books note>`. Percent-encode text that isn't plain ASCII.

Paths start with `/api/v1/mongo`. Below, `…` stands for `/databases/{db}/collections/{coll}`.

| Method and path | Body | Level | Returns |
|---|---|---|---|
| `GET /databases` | | read | `[{name, sizeOnDisk, empty}]` |
| `DELETE /databases/{db}` | | admin | `{dropped}` |
| `POST /databases/{db}/command` | a command, its name first: `{"collMod": "runs", "validator": {...}}` | admin | MongoDB's reply |
| `GET /databases/{db}/collections` | | read | `[{name, type, options}]` |
| `POST /databases/{db}/collections` | `{name, options?}`, options as for MongoDB's `create` (validator, capped, timeseries, viewOn + pipeline ...) | admin | `201 {created}`; `409` if it exists |
| `PATCH …` | `{name, drop_target?}` | admin | `{renamed}` |
| `DELETE …` | | admin | `{dropped}` |
| `GET …/indexes` | | read | MongoDB's index list |
| `POST …/indexes` | `{keys: {"code": 1}, options?: {unique, name, expireAfterSeconds, partialFilterExpression ...}}` | admin | `201 {created: <name>}` |
| `DELETE …/indexes/{name}` | | admin | `{dropped}` |
| `GET …/documents?filter=&projection=&sort=&skip=&limit=` | filter, projection and sort as JSON | read | `{documents, more}` |
| `POST …/find` | `{filter?, projection?, sort?, skip?, limit?}` (limit 1–1000, default 100) | read | `{documents, more}` |
| `POST …/count` | `{filter?}` | read | `{count}` |
| `POST …/distinct` | `{key, filter?}` | read | `{values}` |
| `POST …/aggregate` | `{pipeline, allow_disk_use?}` | read; `$out`/`$merge`: admin | `{documents, more}` |
| `GET …/documents/{id}?id_type=` | | read | the document |
| `POST …/documents` | a document, or an array of them. Nothing goes in if one holds a value MongoDB can't store. | write | `201 {inserted_id}` or `{inserted_ids}` |
| `PUT …/documents/{id}?id_type=&upsert=` | the whole document | write | replaces it: `{_id, created: false}`. With `upsert=true`, adds it with that `_id` if there is none (`201`); without, `404`. |
| `PATCH …/documents/{id}?id_type=` | `{"$set": ..., "$inc": ...}`; plain fields mean `$set`; an array is an update pipeline | write | `{matched, modified}` |
| `DELETE …/documents/{id}?id_type=` | | write | `{deleted: 1}` |
| `POST …/update` | `{filter, update, many?, upsert?, array_filters?}`; `filter` is required (`{}` means every document) | write | `{matched, modified, upserted_id}` |
| `POST …/delete` | `{filter, many?}`; `filter` is required | write | `{deleted}` |

```bash
H="Authorization: Bearer $TOKEN"; J='Content-Type: application/json'
curl -s -X POST "$HIPPO/api/v1/mongo/databases/plans/collections" -H "$H" -H "$J" -d '{"name": "runs"}'            # admin
curl -s -X POST "$HIPPO/api/v1/mongo/databases/plans/collections/runs/documents" -H "$H" -H "$J" -H 'X-Hippo-Agent: Flow' \
  -d '{"line": "L2", "started": {"$date": "2026-12-02T08:00:00Z"}, "qty": 40}'
curl -s -G "$HIPPO/api/v1/mongo/databases/plans/collections/runs/documents" -H "$H" \
  --data-urlencode 'filter={"line": "L2"}' --data-urlencode 'sort={"started": -1}'
```

## 11. Object store: `/api/v1/storage`

One private, S3-compatible bucket (a Railway bucket). Sign-in is the same as for MongoDB:

| Level | May |
|---|---|
| read | list objects, read their details, download them, get download links |
| write | also upload, copy, move and delete objects; get upload links |
| admin | also delete everything under a prefix; set the bucket's CORS rules |

| Method and path | Body | Level | Returns |
|---|---|---|---|
| `GET /objects?prefix=&delimiter=&limit=&token=` | | read | `{objects: [{key, size, modified, etag}], folders, next}`, at most 1000 per page in key order. `delimiter=/` lists one folder level; pass `next` as `token` for the next page. |
| `HEAD /objects/{key}` | | read | the object's headers |
| `GET /objects/{key}` | | read | the file, always as an attachment |
| `PUT /objects/{key}` | the file itself (`curl -T`), at most 100 MB (`413` past it, at once if `Content-Length` says so), arriving within 15 minutes (`408`); its `Content-Type` is kept | write | `{key, size, content_type, replaced}`: `201`, or `200` when it replaced a file at the key |
| `DELETE /objects/{key}` | | write | `{deleted}`; `404` if there is none |
| `POST /copy` | `{source, target, move?}` | write | `{copied}` or `{moved}`, and `replaced` |
| `POST /delete` | `{keys: [...]}`, or `{prefix}` (admin) | write | `{deleted, failed}` |
| `POST /presign` | `{key, method?: GET\|PUT, expires?, content_type?}`. `expires` is in seconds: 3600 by default, at most 86400 for GET and 3600 for PUT. | GET: read; PUT: write | `{url, method, expires_in, headers}` |
| `GET /cors` | | read | `{rules}` |
| `PUT /cors` | `{rules: [{AllowedOrigins, AllowedMethods, AllowedHeaders?, ExposeHeaders?, MaxAgeSeconds?}]}`; `[]` removes them | admin | `{rules}` |

- **Keys.** A key goes in the path as it is, `/` included. Percent-encode spaces and other special characters.
- **Big files: use links.** A presigned link goes straight to the bucket and needs no sign-in until it expires. Files sent with `PUT /objects` pass through Hippo, 100 MB at most. An upload link works only with the `headers` it came with: its `Content-Type` is signed in (`content_type`, or the type the key's extension implies). A browser uploading or downloading through links needs a CORS rule for its origin.
- **Links outlive access.** A link keeps working until it expires, even after its person is switched off; only new bucket keys stop every link at once. So download links last a day at most and upload links an hour. Uploads made through a link are not logged one by one (getting the link is).
- **Downloads.** A download, through Hippo or a link, is always an attachment, so an uploaded web page never opens as a page; through Hippo it also comes with a sandbox policy.
- **Change log.** Every change goes in `hippo.change_log` before it runs: `storage put`, `storage replace` (with the old size and ETag), `storage delete 3` (every key), `storage copy`, `storage upload link`, `storage cors`. A change that fails, or deletes only some keys, gets a second row saying so. `X-Hippo-Agent`, `X-Hippo-Reason` and `X-Hippo-Books-Note` work as for MongoDB. Downloads and download links aren't logged.
- **Busy.** At most 8 calls run at once (`503` with `Retry-After` past that). A download counts only while it reads from the bucket, and an upload only once its file has arrived, so a slow client holds nothing. At most 8 uploads may be arriving at once (`503` past that).
- **No undo.** The bucket has no versioning and no backups, so a deleted or replaced object is gone.

```bash
curl -s -T report.pdf "$HIPPO/api/v1/storage/objects/reports/2026/report.pdf" -H "$H" -H 'Content-Type: application/pdf'
curl -s "$HIPPO/api/v1/storage/objects?prefix=reports/&delimiter=/" -H "$H"
curl -s -X POST "$HIPPO/api/v1/storage/presign" -H "$H" -H "$J" -d '{"key": "reports/2026/report.pdf", "expires": 86400}'
```

**Server settings.** These are Railway variables on the Hippo service. Without them, the API answers `503`.
- `MONGO_URL`: a reference to the MongoDB service's `MONGO_URL`.
- `AWS_ENDPOINT_URL`, `AWS_S3_BUCKET_NAME`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_DEFAULT_REGION`: references to the bucket's `ENDPOINT`, `BUCKET`, `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY` and `REGION`.

## 12. Apps

An app is a separate service that uses the MongoDB and object store APIs (sections 10 and 11) for one signed-in person at a time, limited to its own data. People use it from claude.ai, Claude Code or the Buzz app hub, and sign in at Hippo. The first app is the Uyumsoft connector (`https://uyumsoft-connector-production.up.railway.app/mcp`).

**Registry.** Apps are listed in `APPS` in `api/app/connector.py`, next to `CALLBACKS`:

| Field | |
|---|---|
| the key | the app's name, its `client_id` in the token exchange: `uyumsoft` |
| `title` | shown on the consent screen and in the change log: `Uyumsoft connector` |
| `resource` | the app's MCP address |
| `mongo` | the MongoDB databases it reaches: `("uyumsoft",)` |
| `prefix` | the start of every bucket key it reaches: `uyumsoft/` |
| `secret_sha256` | the SHA-256 of its client secret, in hex. The secret itself is only in the app's own settings (`HIPPO_CLIENT_SECRET` for the Uyumsoft connector). |

**1. Sign-in for an app (RFC 8707).** The MCP client signs in as in section 3 and sends `resource=<the app's address>` to `/oauth/authorize` and `/oauth/token`. Hippo reads it like this:
- No `resource`, or any address on Hippo's own origin (`PUBLIC_URL`): a token for all of Hippo, as in section 3.
- An app's `resource`, or its origin alone (scheme and host compared in lower case, a trailing `/` ignored): a token for that app.
- Anything else, or several `resource` values that name different targets (a token is for one): `invalid_target`. `/oauth/authorize` sends it back to the client's `redirect_uri`; `/oauth/token` answers `400`.

The consent screen names the app and what it reaches. Its access token works only as the `subject_token` of the app's token exchange, and its refresh token only in a refresh (`grant_type=refresh_token`), which keeps the app. `/hippo/mcp`, `/mcp` and the REST APIs answer `401` to both. A `resource` on a refresh or a code redemption that names another app, or Hippo itself, gets `invalid_target`.

**2. Token exchange (RFC 8693).** Before it calls Hippo, the app swaps the person's token for its own at `POST /oauth/token` (form-encoded):

```
grant_type=urn:ietf:params:oauth:grant-type:token-exchange&client_id=uyumsoft&client_secret=<secret>
&subject_token=<the person's token>&subject_token_type=urn:ietf:params:oauth:token-type:access_token
```

The reply is `{"access_token", "issued_token_type": "urn:ietf:params:oauth:token-type:access_token", "token_type": "Bearer", "expires_in": 900, "scope": "uyumsoft"}`. The app's token lasts 15 minutes and has no refresh token; the app exchanges again.

| Error | When |
|---|---|
| `401 invalid_client` | unknown app, or wrong secret |
| `400 invalid_request` | no `subject_token`, or a `subject_token_type` other than `access_token` |
| `400 invalid_grant` | the token is wrong or expired, was not made for this app, or its person was switched off |

Hippo answers `invalid_grant` here, not RFC 8693's `invalid_request`, so an app can tell "sign in again" from a malformed request: on `invalid_grant` an app answers its own client `401`.

**3. What the app's token reaches.** The MongoDB and object store APIs only, as its person, limited to the app. `/hippo/mcp` and `/mcp` answer `401`.
- **Level:** `admin` on the app's own data when the person's Hippo level is `write` or `admin`, so the app creates, renames and drops its collections, indexes and databases, and deletes whole folders. A `read` person's app only reads. Three admin calls stay `403` for apps, because they reach past the app's data: `POST …/command`, `$out`/`$merge` in an aggregation, and `PUT /cors`. A view the app creates follows the same pipeline rules as a reader's aggregation (no `system.*`, no other database).
- **MongoDB:** `{db}` must be one of the app's databases (`403` otherwise). `GET /databases` lists only those.
- **Object store:** every key must start with the app's prefix and have no empty, `.` or `..` part (`403` otherwise). That covers keys in the path (get, head, put, delete), the body (copy `source` and `target`, `keys` of `POST /delete`, presign `key`) and a listing's `prefix`, which may end in `/`. The bucket's CORS rules (`GET /cors`) are no app's: `403`.
- **Change log:** the agent is `<title>: <X-Hippo-Agent>`, or the title alone without the header, so an app can't pose as another agent.

**Adding an app.**
1. Make a long random secret and keep it only in the app's own settings. Its hash: `printf %s "$SECRET" | sha256sum`.
2. Add the app to `APPS`: name, `title`, `resource`, `mongo`, `prefix` and `secret_sha256`. Push to `main`; Hippo redeploys (bomtree-app only by hand).
3. The app creates its own collections and indexes when it needs them (`POST /api/v1/mongo/databases/<db>/collections`, `POST …/indexes`), signed in as any person with write or admin level.
4. The app serves protected-resource metadata that names Hippo as its authorization server, answers `401` with `WWW-Authenticate: Bearer resource_metadata=...` when there is no token, and calls Hippo only with the token it got from the exchange.
5. People who use the app need a Hippo level (section 5).

## 13. Errors

| HTTP | When |
|---|---|
| 401 | no token, an expired token, or the person was switched off; a sign-in made for an app, used anywhere but its token exchange |
| 403 | missing role or level, or the agent is not in `hippo.writers` (`BT403`); for an app, data outside its databases or prefix |
| 404 | unknown tab, sheet, tool, collection, document or object, or a database rule says not found (`BT404`) |
| 409 | a conflict in a database rule (`BT409`), a duplicate person, a MongoDB duplicate key, or a collection that already exists |
| 422 | bad input, a check or unique violation, or another database rule (`BT4xx`); for MongoDB, anything it refused |
| 408 | an upload through Hippo took over 15 minutes to arrive (use an upload link) |
| 413 | an upload through Hippo over 100 MB (use an upload link) |
| 502 | the object store refused for its own reasons |
| 503 | Hippo logins not set on the server (`HIPPO_*_URL`); MongoDB or the object store not set up or not reachable; or busy (8 calls already running, see `Retry-After`) |
| 504 | MongoDB took longer than 60 s; if it was a change, part of it may have happened (the change log says what was tried) |

In MCP, all of these come back as `isError: true` with the message text, not as HTTP errors. The exception is `401`, which happens before the tool runs.
