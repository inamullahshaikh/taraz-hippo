"""Hippo: Taraz's shared database. BOMTree is one part of it (schema bomtree); people and the change log are in hippo.

- /hippo/mcp is the Hippo connector for claude.ai, signed in through connector.py. Two tools: query and run_sql.
  A person's level in hippo.access (read, write or admin) picks the database login their SQL runs as, so Postgres
  itself enforces it: read only reads, write changes rows, admin owns the tables and may change structure too.
- /admin is the People page: Hippo admins add people and set their Hippo level and BOMTree roles.
- /api/v1/mongo and /api/v1/storage (mongo.py, storage.py): MongoDB and the object store, by the same levels.
Every change made here goes to hippo.change_log; structure changes made any other way get there by an event trigger.
"""
import asyncio
import json
import logging
import threading
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote

import psycopg
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from psycopg.rows import dict_row
from pydantic import BaseModel

from . import connector
from .auth import CTX, clean_email, session_uid
from .db import tx
from .settings import S

router = APIRouter()
logger = logging.getLogger("bomtree")
LEVELS = ("read", "write", "admin")
PAGE = Path(__file__).parent / "static" / "admin.html"


def connect(level):
    """A fresh connection as the level's login for each call, so nothing one person's SQL sets reaches the next.
    lock_timeout: a structure change waiting on a busy table soon gives up instead of holding up everyone behind it.
    connect_timeout: an unreachable database fails the call, not the app's worker threads."""
    url = {"read": S.HIPPO_READ_URL, "write": S.HIPPO_WRITE_URL, "admin": S.HIPPO_ADMIN_URL}[level]
    if not url:
        raise HTTPException(503, "Hippo is not set up on this server yet (HIPPO_*_URL)")
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=5,
                           options="-c statement_timeout=60s -c lock_timeout=2s")


def log(conn, who, command, statement, reason=None, books_note=None, objects=None):
    # Postgres text holds no NUL and no lone surrogate (JSON may carry "\ud800"): a key or header with one must not
    # stop a change that already happened from being logged
    row = [v.replace("\x00", "").encode("utf-8", "replace").decode("utf-8") if isinstance(v, str) else v
           for v in (who, command, objects, statement, reason, books_note or None)]
    return conn.execute("INSERT INTO hippo.change_log (who, command, objects, statement, reason, books_note) "
                        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id", row).fetchone()["id"]


def acting_as(conn, uid, email, agent=""):
    """Changes are recorded under the person: hippo.who for the change log, bomtree.user_id for BOMTree's audit log;
    and under the agent, which hippo.writers checks. The People page names no agent, so it is not checked."""
    conn.execute("SELECT set_config('hippo.who', %s, true), set_config('bomtree.user_id', %s, true), "
                 "set_config('hippo.agent', %s, true)", (email, str(uid), agent))


# The connector ------------------------------------------------------------------------

INFO = {"name": "Hippo", "instructions": (
    "Hippo is Taraz's shared database. Each part has its own schema: bomtree (BOMs, items, parts, alternates ...), "
    "hippo (people, access levels, change_log), and any added later. Always write schema.table. Find tables with "
    "SELECT table_schema, table_name FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', "
    "'information_schema'), and columns in information_schema.columns. Read with query. Change with run_sql: the first "
    "call is a preview that saves nothing; show the person what it did, then call again with confirm: true. Every "
    "change names the agent making it (agent). hippo.writers lists which agents may change a schema's tables; a "
    "schema not listed there is open to all. After adding a table to a listed schema, run "
    "SELECT hippo.guard_schema('<schema>'). Change bomtree tables with ALTER TABLE; never drop and re-create them, "
    "because their grants and audit triggers are on the existing tables. MongoDB documents are reached "
    "with the mongo tool and files in the object store with the storage tool, by the same levels; their changes "
    "are saved at once (no preview) and go in hippo.change_log too.")}

TOOLS = [
    {"name": "query", "description": "Runs one read-only SQL statement on Hippo and returns at most 500 rows (about 1 MB). "
                                     "For everyone with Hippo access.",
     "inputSchema": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]}},
    {"name": "run_sql", "description": "Changes Hippo with one SQL statement. People with write access change rows; admins "
                                       "may also change structure: schemas, tables, columns, constraints, indexes, views, "
                                       "functions, triggers and grants. Without confirm it is a preview: it runs, returns "
                                       "the result and undoes it. With confirm: true it is saved, and goes in "
                                       "hippo.change_log under your name with the reason and the Books note.",
     "inputSchema": {"type": "object", "properties": {
         "sql": {"type": "string"},
         "reason": {"type": "string", "description": "Why, in one sentence"},
         "books_note": {"type": "string", "description": "The Books note that records the decision, if there is one"},
         "confirm": {"type": "boolean", "description": "true saves the change; leave it out for a preview"},
         **connector.AGENT},
         "required": ["sql", "reason", "agent"]}},
]
# More tools, name -> run(me, args): mongo.py and storage.py add theirs (and their entries in TOOLS) when imported
MORE_TOOLS = {}


class Notes:
    """For a connector tool's change: the X-Hippo-* headers changed() reads from a REST request."""
    def __init__(self, agent, reason=None, books_note=None):
        self.headers = {k: quote(str(v)) for k, v in (("x-hippo-agent", agent), ("x-hippo-reason", reason),
                                                      ("x-hippo-books-note", books_note)) if v}


def once(make):
    """functools.cache for a client every thread shares, built once. With cache alone, calls that miss together each
    build their own: on 17 Dec 2026 a burst of storage calls built several S3 clients (~14 MB each, 12 at once kept
    ~90 MB, measured), and the process kept the memory until the next deploy."""
    make, lock = cache(make), threading.Lock()

    def get():
        with lock:
            return make()
    get.cache_clear = make.cache_clear
    return get


class Busy:
    """The connector's own limit for the mongo and storage tools: its calls run on worker threads, so the REST
    APIs' limit (busy_limited, on the event loop) can't count them. Past it, the tool answers busy at once."""
    def __init__(self, name, at_once):
        self.name, self.slots = name, threading.BoundedSemaphore(at_once)

    def __enter__(self):
        if not self.slots.acquire(blocking=False):
            raise HTTPException(503, f"{self.name} is busy: too many calls at once. Try again in a few seconds.")

    def __exit__(self, *exc):
        self.slots.release()


def run_tool(me, args, actions, busy, errors, error):
    """One action of a connector tool (mongo, storage). actions: name -> (level, run, changes); run(me, notes, args)
    is the REST API's own code. A change (level write or admin, or changes(args) true) must name its agent, as
    run_sql's do. The answer is plain JSON; MongoDB's and the bucket's refusals (errors, put in words by error)
    come as the REST API says them."""
    action = args.get("action")
    if action not in actions:
        raise HTTPException(422, f"Unknown action {action!r}: one of {', '.join(actions)}")
    level, run, changes = actions[action]
    need(me, level)
    agent = connector.agent_of(args) if level != "read" or (changes and changes(args)) else args.get("agent")
    with busy:
        try:
            out = run(me, Notes(agent, args.get("reason"), args.get("books_note")), args)
        except errors as e:
            r = error(SimpleNamespace(method="MCP", url=SimpleNamespace(path=f"/hippo/mcp {action}")), e)
            d = json.loads(r.body)          # a partly done insert says how many went in, so a retry can skip them
            raise HTTPException(r.status_code, d["detail"] + (
                f" ({d['inserted']} went in before it stopped: don't send those again)" if d.get("inserted") else "")) from None
        except (TypeError, ValueError, ArithmeticError) as e:     # what PyMongo and bson say of the input
            raise HTTPException(422, str(e)) from None
    return json.loads(out.body) if isinstance(out, Response) else out


def arg(args, name):
    if args.get(name) in (None, ""):
        raise HTTPException(422, f"Give {name}")
    return args[name]


def pick(args, *names):
    return {n: args[n] for n in names if args.get(n) is not None}


@router.get("/.well-known/oauth-protected-resource/hippo/mcp")
def protected_resource():
    return connector.protected_resource()


@router.get("/hippo/mcp")
def mcp_get():
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("/hippo/mcp")
def mcp(body: dict | list = Body(...), authorization: str = Header(None)):
    uid = connector.bearer_user(authorization)
    return connector.reply(body, INFO, TOOLS, lambda name, args: call(uid, name, args))


def need(me, level):
    if not me["level"] or LEVELS.index(me["level"]) < LEVELS.index(level):
        raise HTTPException(403, f"This needs {level} access to Hippo. Ask a Hippo admin (People page: /admin).")


def person(uid):
    """The person and their Hippo level (None: no Hippo access)."""
    with tx() as conn:
        me = conn.execute("""SELECT u.id, u.email, a.level FROM hippo.users u LEFT JOIN hippo.access a ON a.user_id = u.id
                             WHERE u.id = %s AND u.active AND NOT u.is_system""", (uid,)).fetchone()
    if not me:
        raise HTTPException(401, "Your access was switched off")
    return me


def level(lvl):
    """The REST APIs' check (MongoDB, the object store): the caller signs in with the connector's OAuth token
    (Authorization: Bearer, for apps, agents and scripts), an app's own token (connector.exchange: see for_app) or
    the session cookie (Hippo's own pages)."""
    def check(request: Request, authorization: str = Header(None)):
        app = connector.app_user(authorization)
        if app:
            me = for_app(person(app[0]), app[1], request.path_params)
        else:
            me = person(connector.bearer_user(authorization) if authorization else session_uid(request))
        need(me, lvl)
        return me
    return Depends(check)


def for_app(me, app, path):
    """An app's token acts as its person on the app's own data only: its MongoDB databases ({db} in the path) and
    the keys under its prefix ({key} here; storage.py checks the keys in bodies and queries). There a person who
    may change Hippo (write or admin) acts as admin, so the app makes the collections it needs; a reader only reads.
    What would reach past the app's data stays refused: raw commands, $out/$merge, the bucket's CORS rules."""
    me = {**me, "level": "admin" if me["level"] in ("write", "admin") else me["level"], "app": app}
    a = connector.APPS[app]
    if "db" in path and path["db"] not in a["mongo"]:
        raise HTTPException(403, f"{a['title']} reaches only MongoDB database {', '.join(a['mongo'])}")
    if "key" in path:
        inside(me, path["key"])
    return me


def inside(me, *keys, folder=False):
    """An app's token reaches only keys under its prefix, with no empty, "." or ".." part, which a store or a link
    could resolve to a key outside it. A listing's prefix (folder) may end in "/". Other callers reach every key."""
    if not me.get("app"):
        return
    a = connector.APPS[me["app"]]
    for key in keys:
        parts = (key.removesuffix("/") if folder else key).split("/")
        if not key.startswith(a["prefix"]) or {"", ".", ".."} & set(parts):
            raise HTTPException(403, f"{a['title']} reaches only keys under {a['prefix']}")


READ, WRITE, ADMIN = level("read"), level("write"), level("admin")


def busy_limited(name, at_once, bad_input=()):
    """A route class for the MongoDB and object store APIs: at most at_once calls run together, since each holds
    one of the app's ~40 worker threads and a slow one may take a minute; past that, 503 at once, so the
    connectors, People page and sign-in keep theirs. Exceptions in bad_input become 422s. An endpoint that needs a
    thread for only part of its work stays off the class and takes its slot there: async with Route.take() (503
    when all are taken), or async with Route.slots (waits; for the chunks of a download already under way)."""
    slots = asyncio.Semaphore(at_once)

    def take():
        if slots.locked():                 # no await between this and taking a slot: one event loop, no race
            raise HTTPException(503, f"{name} is busy: too many calls at once. Try again in a few seconds.",
                                headers={"Retry-After": "5"})
        return slots

    class Route(APIRoute):
        def get_route_handler(self):
            handler = super().get_route_handler()

            async def run(request):
                async with take():
                    try:
                        return await handler(request)
                    except bad_input as e:
                        raise HTTPException(422, str(e)) from None
            return run
    Route.take, Route.slots = staticmethod(take), slots
    return Route


def header(request, name):
    """A header's text; percent-encode it to send more than plain ASCII (X-Hippo-Reason: %C3%BC ...)."""
    return unquote(request.headers.get(name) or "").replace("\x00", "").strip()[:2000] or None


class Changes:
    """What one call changes, in hippo.change_log. changes(command, objects, statement) is called just before each
    change, and its row is written and committed there and then: whatever happens next (a lost connection, a
    redeploy), the log already says it was tried. Afterwards done(), done("3 changed") when the result says more,
    or drop() when it changed nothing; those, and a failure, add a second row. A failed change may still have
    partly happened: a many-document update stops at the first document it can't change; a timeout leaves it unknown."""
    def __init__(self, write):
        self.write, self.open, self.after, self.ran = write, None, [], []

    def __call__(self, command, objects, statement):
        if self.open:                       # the step before this one finished
            self.done()
        try:
            row = self.write(command, objects, statement)
        except psycopg.Error as e:          # this step has not run: say what did
            raise HTTPException(503, "Hippo can't write its change log right now, so it stopped" + (
                f" after: {'; '.join(self.ran)}" if self.ran else "; nothing was changed") +
                ". Try again in a few seconds.", headers={"Retry-After": "5"}) from e
        self.open = (command, objects, row)

    def done(self, outcome=None):
        command, objects, row = self.open
        if outcome:                         # the second row names the first, so the two can be told apart
            self.after.append((f"{command}: {outcome}", objects, f"outcome of change_log #{row}"))
        self.ran.append(f"{command} ({objects})")
        self.open = None

    def drop(self):
        self.done("changed nothing")


@contextmanager
def changed(me, request):
    """For changes outside Postgres (MongoDB, the object store): yields Changes, which log each change in
    hippo.change_log under the person, with the agent (X-Hippo-Agent, default 'API'), reason (X-Hippo-Reason)
    and Books note (X-Hippo-Books-Note) the caller sent. An app's agent comes after its title ("Uyumsoft connector:
    Claude"), so it can't pose as another agent. The log's connection is made first and held (outside a
    transaction) while MongoDB or the bucket works: if the level's 20 connections are all in use, 503 and nothing
    changes."""
    agent = header(request, "x-hippo-agent")
    if me.get("app"):
        title = connector.APPS[me["app"]]["title"]
        agent = f"{title}: {agent}" if agent else title
    agent = (agent or "API")[:80]
    reason, note = header(request, "x-hippo-reason"), header(request, "x-hippo-books-note")
    try:
        conn = connect(me["level"])
    except psycopg.OperationalError:
        raise HTTPException(503, "Hippo's database is busy: try again in a few seconds", headers={"Retry-After": "5"}) from None

    def write(command, objects, statement):
        with conn.transaction():
            acting_as(conn, me["id"], me["email"], agent)
            return log(conn, me["email"], command, statement, reason, note, objects)

    changes = Changes(write)                # each row commits on its own: nothing is left to commit at the end
    try:
        yield changes
    except Exception as e:
        if changes.open:                    # tried, and it did not finish
            command, objects, row = changes.open
            failed = str(getattr(e, "detail", None) or e or type(e).__name__)[:300]
            changes.after.append((f"{command} failed ({failed}); part of it may have happened", objects,
                                  f"outcome of change_log #{row}"))
        raise
    finally:
        try:
            for row in changes.after:
                write(*row)
        except Exception:                   # the change is logged as tried already: this must not hide its result
            logger.exception("hippo.change_log: an outcome row for %s was not written", me["email"])
        conn.close()


def call(uid, name, args):
    me = person(uid)
    if name in MORE_TOOLS:
        return MORE_TOOLS[name](me, args)
    if name == "query":
        need(me, "read")
        with connect("read") as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            return connector.sql_rows(conn, args.get("sql"))
    if name == "run_sql":
        need(me, "write")
        reason = (args.get("reason") or "").strip()
        if not reason:
            raise HTTPException(422, "Give a reason: it goes in the change log")
        agent = connector.agent_of(args)
        with connect(me["level"]) as conn:
            with conn.transaction():
                acting_as(conn, uid, me["email"], agent)
                out = connector.sql_rows(conn, args.get("sql"), to_the_end=True)   # a preview counts every row too
                if args.get("confirm") is not True:
                    out.update(saved=False, note="Preview: nothing was saved. Show the person, then call again with confirm: true.")
                    raise psycopg.Rollback()
                log(conn, me["email"], out["status"], args["sql"], reason, args.get("books_note"))
                out["saved"] = True
        return out
    raise HTTPException(404, f"Unknown tool {name}")


# The People page ----------------------------------------------------------------------

@router.get("/admin")
def admin_page(request: Request):
    if not request.session.get("uid"):
        return RedirectResponse("/signin?next=/admin")
    return FileResponse(PAGE, headers={"Cache-Control": "no-store"})


@contextmanager
def as_admin(ctx):
    """The page's changes run as hippo_admin: the service's own login (DATABASE_URL) may only read Hippo levels.
    The check uses that login, so nobody else ever makes the page open an admin connection."""
    if not ctx.conn.execute("SELECT 1 FROM hippo.access WHERE user_id = %s AND level = 'admin'", (ctx.uid,)).fetchone():
        raise HTTPException(403, {"code": "not_admin", "message": "Only Hippo admins can manage people."})
    with connect("admin") as conn, conn.transaction():
        acting_as(conn, ctx.uid, ctx.user["email"])
        yield conn


PEOPLE = """
SELECT u.id, u.email, u.name, u.active, u.last_login_at, a.level AS access,
       coalesce(json_agg(json_build_object('role', ur.role_code, 'family', f.code) ORDER BY ur.role_code, f.code)
                FILTER (WHERE ur.id IS NOT NULL), '[]') AS roles
FROM hippo.users u
LEFT JOIN hippo.access a        ON a.user_id = u.id
LEFT JOIN bomtree.user_roles ur ON ur.user_id = u.id
LEFT JOIN bomtree.families f    ON f.id = ur.family_id
WHERE NOT u.is_system
GROUP BY u.id, a.level
ORDER BY u.active DESC, lower(u.name)"""


def listing(conn, ctx):
    return {"me": ctx.user["email"], "people": conn.execute(PEOPLE).fetchall(),
            "roles": conn.execute("SELECT code, name, description FROM bomtree.roles ORDER BY name").fetchall(),
            "families": [r["code"] for r in conn.execute("SELECT code FROM bomtree.families WHERE archived_at IS NULL ORDER BY code")]}


@router.get("/api/v1/hippo/people")
def people(ctx=CTX):
    with as_admin(ctx) as conn:
        return listing(conn, ctx)


class Role(BaseModel):
    role: str
    family: str | None = None          # None = all families


class Person(BaseModel):
    id: int | None = None              # None = add
    email: str
    name: str
    active: bool = True
    access: str | None = None          # read, write, admin; None = no Hippo access
    roles: list[Role] = []             # BOMTree roles


@router.post("/api/v1/hippo/people")
def save(p: Person, ctx=CTX):
    email, name = clean_email(p.email), p.name.strip()
    if not email or not name:
        raise HTTPException(422, "A name and a valid email address are needed")
    if p.access not in (None, *LEVELS):
        raise HTTPException(422, f"Unknown Hippo level {p.access}")
    with as_admin(ctx) as conn:
        if p.id is None:
            row = conn.execute("INSERT INTO hippo.users (email, name, active) VALUES (%s, %s, %s) "
                               "ON CONFLICT (email) DO NOTHING RETURNING id", (email, name, p.active)).fetchone()
            if not row:
                raise HTTPException(409, f"{email} is already in the list")
        else:
            row = conn.execute("UPDATE hippo.users SET email = %s, name = %s, active = %s WHERE id = %s AND NOT is_system "
                               "RETURNING id", (email, name, p.active, p.id)).fetchone()
            if not row:
                raise HTTPException(404, "No such person")
        uid = row["id"]
        if p.access:
            conn.execute("""INSERT INTO hippo.access (user_id, level, granted_by) VALUES (%s, %s, %s)
                            ON CONFLICT (user_id) DO UPDATE SET level = excluded.level, granted_by = excluded.granted_by,
                                                                granted_at = now()
                            WHERE hippo.access.level <> excluded.level""", (uid, p.access, ctx.uid))
        else:
            conn.execute("DELETE FROM hippo.access WHERE user_id = %s", (uid,))
        set_roles(conn, uid, p.roles, ctx.uid)
        if not conn.execute("SELECT 1 FROM hippo.access a JOIN hippo.users u ON u.id = a.user_id "
                            "WHERE a.level = 'admin' AND u.active").fetchone():
            raise HTTPException(409, "Hippo must keep at least one active admin")
        roles = ", ".join(f"{r.role} ({r.family or 'all families'})" for r in p.roles) or "none"
        log(conn, ctx.user["email"], "people", f"{email} ({name}): {'on' if p.active else 'switched off'}; "
                                               f"Hippo: {p.access or 'no access'}; BOMTree roles: {roles}")
        return listing(conn, ctx)


def set_roles(conn, uid, roles, by):
    """Makes the person's BOMTree roles exactly these, touching only the ones that change (each one is audited)."""
    families = {r["code"]: r["id"] for r in conn.execute("SELECT code, id FROM bomtree.families")}
    known = {r["code"] for r in conn.execute("SELECT code FROM bomtree.roles")}
    want = set()
    for r in roles:
        if r.role not in known or (r.family and r.family not in families):
            raise HTTPException(422, f"Unknown BOMTree role or family: {r.role} {r.family or ''}".strip())
        want.add((r.role, families.get(r.family)))
    have = {(r["role_code"], r["family_id"])
            for r in conn.execute("SELECT role_code, family_id FROM bomtree.user_roles WHERE user_id = %s", (uid,))}
    for role, family in have - want:
        conn.execute("DELETE FROM bomtree.user_roles WHERE user_id = %s AND role_code = %s "
                     "AND family_id IS NOT DISTINCT FROM %s", (uid, role, family))
    for role, family in want - have:
        conn.execute("INSERT INTO bomtree.user_roles (user_id, role_code, family_id, granted_by) VALUES (%s, %s, %s, %s)",
                     (uid, role, family, by))
