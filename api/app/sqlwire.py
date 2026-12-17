"""Hippo's SQL wire (HIPPO_API.md §12a): one WebSocket is one transaction on one pooled connection, logged in as the
app's own Postgres login. BOMapp keeps a byte-for-byte copy (backend/app/db/sqlwire.py): its driver uses the codec,
its tests serve(). Both ends use Python's json, so NaN and Infinity travel as bare tokens."""
import asyncio
import base64
import contextlib
import datetime as dt
import decimal
import itertools
import json
import logging
import secrets
import threading
import time
import uuid
from functools import lru_cache

import psycopg
from psycopg import capabilities, pq
from psycopg.pq import DiagnosticField
from psycopg.types.json import Json, Jsonb
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketDisconnect

log = logging.getLogger("bomtree")
IDLE = 60                     # s with no frame: rolled back (as Postgres's idle_in_transaction_session_timeout)
STATEMENT_CAP = 65            # s: Hippo cancels a statement, whatever the session says
MAX_FRAME = 64 << 20          # characters per frame (json.dumps writes ASCII, so characters = bytes)
BIG = 8 << 20                 # a frame past this holds one of BIG_SLOTS, waiting at most BIG_WAIT s for one
BIG_SLOTS, BIG_WAIT = threading.BoundedSemaphore(2), 10
STREAM = 500 if capabilities.has_stream_chunked() else 1   # rows per network read of a SELECT (chunks: libpq 17)
LIMITS = "-c statement_timeout=60s -c lock_timeout=2s -c idle_in_transaction_session_timeout=60s"
IDLE_TX, INTRANS, INERROR = pq.TransactionStatus.IDLE, pq.TransactionStatus.INTRANS, pq.TransactionStatus.INERROR

# Values: JSON as it is; the rest under a NUL key, which no Postgres text or jsonb can hold.
T = "\x00"


def tag(v):
    if isinstance(v, decimal.Decimal):
        return {T: "numeric", "v": str(v)}
    if isinstance(v, dt.datetime):                    # before date: a subclass
        return {T: "datetime", "v": v.isoformat()}
    if isinstance(v, dt.date):
        return {T: "date", "v": v.isoformat()}
    if isinstance(v, dt.time):
        return {T: "time", "v": v.isoformat()}
    if isinstance(v, dt.timedelta):
        return {T: "interval", "v": [v.days, v.seconds, v.microseconds]}
    if isinstance(v, uuid.UUID):
        return {T: "uuid", "v": str(v)}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {T: "bytea", "v": base64.b64encode(v).decode()}
    if isinstance(v, (Json, Jsonb)):
        return {T: type(v).__name__.lower(), "v": v.obj}
    raise TypeError(f"{type(v).__name__} has no form on Hippo's SQL wire")


UNTAG = {"numeric": decimal.Decimal, "datetime": dt.datetime.fromisoformat, "date": dt.date.fromisoformat,
         "time": dt.time.fromisoformat, "interval": lambda v: dt.timedelta(*v), "uuid": uuid.UUID,
         "bytea": base64.b64decode, "json": Json, "jsonb": Jsonb}


def untag(d):
    return UNTAG[d[T]](d["v"]) if T in d else d


def dumps(x):
    return json.dumps(x, default=tag)


def loads(s):
    return json.loads(s, object_hook=untag)


# The check, on Postgres's own parse tree. The login's grants (file 11) decide everything else.
STATEMENTS = {"SelectStmt", "InsertStmt", "UpdateStmt", "DeleteStmt", "VariableShowStmt"}
SAVEPOINTS = {"TRANS_STMT_SAVEPOINT", "TRANS_STMT_RELEASE", "TRANS_STMT_ROLLBACK_TO"}
DML = {"InsertStmt", "UpdateStmt", "DeleteStmt", "MergeStmt"}
NEVER = {"query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema", "cursor_to_xml", "cursor_to_xmlschema",
         "ts_stat", "ts_rewrite", "pg_notify", "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_cancel_backend",
         "pg_terminate_backend"}
SETTABLE = {"bomtree.user_id": "", "bomtree.source": None}   # set_config(name, only this value (None: any), true)
NOT_CONST = object()


def walk(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def const(arg):
    c = arg.get("A_Const")
    if c is None:
        return NOT_CONST
    if "sval" in c:
        return c["sval"].get("sval", "")              # libpg_query's JSON leaves empty values out
    if "boolval" in c:
        return c["boolval"].get("boolval", False)
    return NOT_CONST


def refused_call(call):
    name = call["funcname"][-1]["String"]["sval"].lower()
    if name in NEVER or name.startswith(("lo_", "dblink")) or (
            name.startswith(("pg_advisory", "pg_try_advisory")) and "_xact_" not in name):
        return f"{name}() is not allowed"
    if name == "set_config":
        a = [const(x) for x in call.get("args", [])]
        if not (len(a) == 3 and a[0] in SETTABLE and SETTABLE[a[0]] in (None, a[1]) and a[2] is True):
            return "set_config sets only bomtree.user_id (to '') and bomtree.source, for this transaction"
    return None


def _check(sql):
    from pglast.parser import ParseError, parse_sql_json   # here: BOMapp's driver imports this file for the codec only
    try:
        stmts = json.loads(parse_sql_json(sql)).get("stmts", [])
    except ParseError as e:
        return ("42601", f"syntax error: {e}"), False
    if len(stmts) != 1:
        return ("42501", "send exactly one statement"), False
    tree = stmts[0]["stmt"]
    (kind, node), = tree.items()
    if not ((kind in STATEMENTS and "intoClause" not in node)
            or (kind == "TransactionStmt" and node.get("kind") in SAVEPOINTS)):
        return ("42501", f"{kind}: only SELECT, INSERT, UPDATE, DELETE, SHOW and savepoints run here"), False
    changes = False
    for key, value in walk(tree):
        if key == "FuncCall" and (why := refused_call(value)):
            return ("42501", why), False
        if key in DML:
            changes, rel = True, value.get("relation") or {}
            if rel.get("relname", "").startswith("pg_") or rel.get("schemaname") in ("pg_catalog", "information_schema"):
                return ("42501", "the system catalogs (pg_settings ...) are not changed from here"), False
    return None, kind == "SelectStmt" and not changes      # stream: a SELECT with no change inside


@lru_cache(maxsize=2048)
def _checked(sql):
    return _check(sql)


def checked(sql):
    return _checked(sql) if len(sql) <= 8192 else _check(sql)     # don't keep 1000-row INSERTs


# Connections: the app's agent and Hippo's limits from the first moment; given back with nothing left behind.
def connect_kwargs(agent, name):
    return {"application_name": f"hippo:{name}", "connect_timeout": 5, "prepare_threshold": None,  # DISCARD ALL drops
            "cursor_factory": psycopg.RawCursor,                                                   # prepared statements
            "options": f"{LIMITS} -c hippo.agent={agent.replace(' ', chr(92) + ' ')}"}


def configure(conn):
    conn.server_cursor_factory = psycopg.RawServerCursor


def reset(conn):
    conn.autocommit = True
    conn.execute("DISCARD ALL")
    conn.autocommit = False


class Refused(Exception):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


def failure(state, message, still_open, diag=None):
    """An error reply, and whether the socket is done (the transaction is over)."""
    body = {"ok": False, "error": diag or {"sqlstate": state, "message_primary": message}, "open": still_open}
    return dumps(body), not still_open


def diag_of(e):
    return {f.name.lower(): v for f in DiagnosticField if (v := getattr(e.diag, f.name.lower(), None))}


def columns(cur):
    return [[c.name, c.type_code] for c in cur.description]


def reply(status, rowcount, cols, rows):          # rows: JSON text already, or None
    head = json.dumps({"ok": True, "status": status, "rowcount": rowcount, "columns": cols})
    return f'{head[:-1]},"rows":{"null" if rows is None else rows}}}'


def cancel(conn):
    with contextlib.suppress(psycopg.Error):
        conn.cancel_safe(timeout=5)


HOLDS = threading.local()        # a frame's thread holds one slot at most: a big SELECT's big result takes no second


@contextlib.contextmanager
def big(size):
    if size <= BIG or getattr(HOLDS, "slot", False):
        yield
        return
    if not BIG_SLOTS.acquire(timeout=BIG_WAIT):
        raise Refused("53300", "Hippo is moving two large frames already: try again")
    HOLDS.slot = True
    try:
        yield
    finally:
        HOLDS.slot = False
        BIG_SLOTS.release()


async def refuse(ws, state, message):
    """No transaction for this socket: its first frame gets why, then it closes."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(ws.receive_text(), 5)
        await ws.send_text(failure(state, message, False)[0])
        await ws.close(1013)


async def serve(ws, pool, agent, name):
    """One transaction for as long as the socket lives: frames in, replies out, in order. Only a commit frame commits;
    the socket closing, IDLE s with no frame, or Hippo stopping rolls it back."""
    try:
        conn = await run_in_threadpool(pool.getconn)
    except Exception as e:  # noqa: BLE001 - PoolTimeout, or Postgres refusing the login
        log.error("sql %s: no database connection: %s", name, e)
        return await refuse(ws, "08006", f"Hippo can't reach the database for {name}")
    born, end = time.monotonic(), "socket closed"
    try:
        while True:
            try:
                frame = await asyncio.wait_for(ws.receive_text(), IDLE)
            except TimeoutError:
                end = "idle"
                return await ws.close(4408, f"{IDLE} s without a statement: rolled back")
            out, done = await run_in_threadpool(step, conn, frame, agent, name)
            await ws.send_text(out)
            if done:
                end = "done"
                return await ws.close(1000)
    except (WebSocketDisconnect, OSError, RuntimeError, KeyError):   # KeyError: a binary frame
        pass
    finally:
        # a plain thread, not awaited: a cancelled task (Hippo stopping) can't skip it
        threading.Thread(target=give_back, args=(pool, conn), name="sql-give-back").start()
        log.debug("sql %s: %s after %.0f ms", name, end, (time.monotonic() - born) * 1000)


def step(conn, frame, agent, name):
    """One frame on a worker thread: (reply, done)."""
    def alive():
        return not conn.closed and conn.info.transaction_status in (INTRANS, INERROR)
    try:
        with big(len(frame)):
            try:
                msg = loads(frame)
                op, sql, params = msg["op"], msg.get("sql") or "", msg.get("params")
            except (ValueError, KeyError, TypeError, ArithmeticError):
                return failure("08P01", "not this route's JSON", False)
            if op == "commit":
                return finish(conn, agent, name)
            if op == "rollback":
                conn.rollback()
                return dumps({"ok": True, "status": "ROLLBACK"}), True
            if op not in ("execute", "many"):
                return failure("08P01", f"unknown op {op!r}", False)
            why, stream = checked(sql)
            if why:
                log.warning("sql %s refused (%s): %.200s", name, why[1], sql)
                return failure(*why, True)
            timer = threading.Timer(STATEMENT_CAP, cancel, (conn,))   # ponytail: a thread per statement; a shared
            timer.start()                                            # watchdog if statement rates ever get high
            try:
                return run(conn, op, sql, params, stream), False
            finally:
                timer.cancel()
    except Refused as e:
        return failure(e.state, str(e), alive())
    except psycopg.Error as e:
        if conn.closed or conn.broken:
            return failure("08006", f"the database connection broke: {e}", False)
        return failure("XX000", str(e), alive(), diag_of(e) if e.sqlstate else None)
    except Exception as e:  # noqa: BLE001 - mostly a value with no wire form; the statement may have run
        return failure("0A000", f"{type(e).__name__}: {e}", alive())


def run(conn, op, sql, params, stream):
    cur = conn.cursor()
    if op == "many":
        cur.executemany(sql, params or [])
        return reply(cur.statusmessage, cur.rowcount, None, None)
    if stream:
        return streamed(conn, cur, sql, params)
    cur.execute(sql, params or None)
    if cur.nextset() or conn.info.transaction_status != INTRANS:    # backstops: checked() lets neither through
        raise Refused("42501", "more than one statement, or one that ended the transaction")
    rows = dumps(cur.fetchall()) if cur.description else None
    if rows is not None and len(rows) > MAX_FRAME:
        raise Refused("54000", "the result is over 64 MiB: ask for less")
    return reply(cur.statusmessage, cur.rowcount, columns(cur) if cur.description else None, rows)


def streamed(conn, cur, sql, params):
    """A SELECT read STREAM rows at a time, so libpq never holds a whole large result. Past MAX_FRAME it stops; that
    cancels the query and leaves the transaction failed."""
    parts, size, n, slot = [], 2, 0, contextlib.ExitStack()
    with slot:
        rows = cur.stream(sql, params or None, size=STREAM)
        try:
            for batch in itertools.batched(rows, 500):
                part = dumps(batch)[1:-1]
                if size <= BIG < size + len(part):
                    slot.enter_context(big(size + len(part)))
                size, n = size + len(part) + 1, n + len(batch)
                if size > MAX_FRAME:
                    raise Refused("54000", "the result is over 64 MiB: ask for less")
                parts.append(part)
        finally:
            rows.close()                      # psycopg cancels a query still running
        cols = columns(cur) if n else describe(conn, sql, params)
        return reply(f"SELECT {n}", n, cols, f"[{','.join(parts)}]")


def describe(conn, sql, params):
    """An empty stream() result carries no columns: DECLARE the query, which runs nothing, and read its shape."""
    with conn.cursor(name=f"hippo_{secrets.token_hex(4)}") as cur:
        cur.execute(sql, params or None)
        return columns(cur)


def finish(conn, agent, name):
    """Commit, as the app's agent only. A failed transaction is rolled back, as psycopg's commit does."""
    if conn.info.transaction_status == INTRANS:
        now_agent, person = conn.execute("SELECT current_setting('hippo.agent', true), "
                                         "nullif(current_setting('bomtree.user_id', true), '')").fetchone()
        if now_agent != agent:
            conn.rollback()
            log.error("sql %s: hippo.agent was %r at commit: rolled back", name, now_agent)
            return failure("42501", "hippo.agent changed in this transaction: rolled back, nothing saved", False)
        conn.commit()
        log.log(logging.INFO if person else logging.DEBUG, "sql %s: commit, person %s", name, person)
        return dumps({"ok": True, "status": "COMMIT"}), True
    conn.rollback()
    return dumps({"ok": True, "status": "ROLLBACK"}), True


def give_back(pool, conn):
    if not conn.closed and conn.info.transaction_status != IDLE_TX:
        with contextlib.suppress(psycopg.Error):
            conn.rollback()       # waits on psycopg's connection lock if a cancelled call still runs
    pool.putconn(conn)            # a broken one is dropped; the others are reset (DISCARD ALL)
