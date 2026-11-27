# Hippo API reference

Everything the Hippo server answers, for connecting another app, agent or MCP client. Taken from the code in `api/app/` (`main.py`, `connector.py`, `hippo.py`, `auth/`, `routers/sheets.py`, `sheetwrite.py`) and the SQL files.

## 1. Where

| Service | Base URL | Deploys |
|---|---|---|
| **Hippo** | `https://hippo-production-76cdc1ed.up.railway.app` | from GitHub `main` (root `api/`) on every push |
| **bomtree-app** | `https://bomtree-app-production.up.railway.app` | by hand only |

Both run the same code, so both answer every endpoint below. Each has its own `SECRET_KEY`, so a token from one service doesn't work on the other. Use **Hippo** for new integrations.

| Path | What it is | Auth |
|---|---|---|
| `/hippo/mcp` | **Hippo connector** (MCP): SQL over the whole database | OAuth bearer token |
| `/mcp` | **BOMTree connector** (MCP): BOMTree as Google-Sheets-shaped tabs, plus SQL | OAuth bearer token |
| `/oauth/*`, `/.well-known/*` | OAuth 2.1 server for both connectors | none |
| `/api/v1/...` | REST used by the web pages | session cookie |
| `/admin` | People page (Hippo admins) | session cookie |
| `/signin`, `/` | sign-in page; `/` goes to `/admin` on Hippo | none |
| `/health` | `{"ok": true}` when the database answers | none |

The files `routers/catalog.py`, `ops.py`, `parts.py`, `versions.py`, `work.py` and `blue.py` are in the repo but **not mounted**. Their paths (`/api/v1/items`, `/api/v1/versions/...` and so on) return 404.

## 2. Ways in

1. **MCP + OAuth** (recommended). A person signs in once with Google (or Microsoft) and the client then acts as that person, with that person's rights. Any MCP client that supports remote HTTP servers with OAuth works.
2. **REST with a session cookie.** Only usable from a browser on the same site (the cookie is `SameSite=Lax`). It's meant for Hippo's own pages.
3. **A dedicated Postgres login.** For machine-to-machine work with no person, such as the Buzz archiver (`buzz_archiver`, file 9). The database owner creates the login and grants it a schema. There are no API keys.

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
- A token works on both `/hippo/mcp` and `/mcp` of the service that issued it.
- **Revoking access:** a Hippo admin switches the person off in `/admin`. Every call then fails at once ("Your access was switched off"). There is no per-token revoke.
- Only people a Hippo admin added in `/admin` can sign in. A company-domain address must use the company's Google Workspace account.

## 4. MCP transport (both connectors)

- JSON-RPC 2.0 over `POST`, with header `Authorization: Bearer <access_token>`. Replies are plain JSON: no SSE stream, no `Mcp-Session-Id`, so each call stands alone. `GET` returns `405`.
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`. A notification (no `id`) gets `202`. A batch (JSON array) gets an array back. Any other method gets error `-32601`.
- Protocol versions: `2025-11-25` (the default), `2025-06-18`, `2025-03-26`, `2024-11-05`. The server echoes the version the client asks for if it knows it.
- A tool result looks like `{"content": [{"type": "text", "text": "<json>"}], "structuredContent": {...}}`. Numbers and dates arrive as text, exactly as Postgres has them. A failure is `{"content": [{"type": "text", "text": "<message>"}], "isError": true}` inside a normal JSON-RPC result.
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

**Both tools:**
- One statement per call. A second statement after `;` is refused by Postgres (prepared statement).
- No transaction commands (`BEGIN`, `COMMIT`, `SET`, `LOCK`, ...): each call is one transaction.
- Timeouts: `statement_timeout` 60 s, `lock_timeout` 2 s, connect timeout 5 s.
- Each level's login is limited to 20 connections.
- Always write `schema.table` (no search path is set).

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

## 10. Errors

| HTTP | When |
|---|---|
| 401 | no token, an expired token, or the person was switched off |
| 403 | missing role or level, or the agent is not in `hippo.writers` (`BT403`) |
| 404 | unknown tab, sheet or tool, or a database rule says not found (`BT404`) |
| 409 | a conflict in a database rule (`BT409`), or a duplicate person |
| 422 | bad input, a check or unique violation, or another database rule (`BT4xx`) |
| 503 | Hippo logins not set on the server (`HIPPO_*_URL`) |

In MCP, all of these come back as `isError: true` with the message text, not as HTTP errors. The exception is `401`, which happens before the tool runs.
