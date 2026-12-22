"""Hippo's SQL wire (HIPPO_API.md §12a): one WebSocket is one transaction on one pooled connection, logged in as the
app's own Postgres login. BOMapp keeps a byte-for-byte copy (backend/app/db/sqlwire.py): its driver uses the codec,
its tests serve(). Both ends use Python's json, so NaN and Infinity travel as bare tokens."""
import asyncio
import base64
import contextlib
import datetime as dt
import decimal
import json
import logging
import threading
import time
import uuid
import weakref
from functools import lru_cache

import psycopg
from psycopg import pq
from psycopg.generators import fetch
from psycopg.pq import DiagnosticField
from psycopg.types.json import Json, Jsonb
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketDisconnect

log = logging.getLogger("bomtree")
IDLE = 60                     # s with no frame: rolled back (as Postgres's idle_in_transaction_session_timeout)
TX_LIFE = 120                 # s a socket (its transaction, its locks) may live at most, however busy: rolled back
STATEMENT_CAP = 65            # s: Hippo cancels a statement, whatever the session says
MAX_FRAME = 64 << 20          # characters per frame (json.dumps writes ASCII, so characters = bytes)
BIG = 8 << 20                 # a frame past this holds one of its app's big slots, waiting at most BIG_WAIT s for one
BIG_SLOTS, BIG_WAIT = threading.BoundedSemaphore(2), 10   # the default; sql.py gives each app its own
VALUES = 1_000_000            # values in one frame at most (counted as , [ {): json.loads makes ~60 bytes of each
PARAMS = 65535                # parameters of one statement at most: Postgres's own limit, checked before psycopg
BATCH = 500                   # rows per json.dumps call of a result, or fewer when they hold BATCH_VALUES values
BATCH_VALUES = 100_000
ROWS = 1_000_000              # rows of one result at most (each costs Hippo ~5 us of CPU)
WIDE = bytes(range(32)) + bytes(range(127, 256))   # raw bytes json.dumps writes as 6 characters (\uXXXX)
DIRTY = weakref.WeakSet()     # connections that moved over BIG at once: libpq keeps its buffer, so they are closed
LIMITS = ("-c statement_timeout=60s -c lock_timeout=2s -c idle_in_transaction_session_timeout=60s"
          " -c client_connection_check_interval=5s")       # a statement stops within 5 s when Hippo goes away
# Reported by the server on every change (GUC_REPORT), so free to check around each statement: Hippo's parser reads
# the SQL as Postgres does only with these values.
REPORTED = {"standard_conforming_strings": "on", "client_encoding": "UTF8", "is_superuser": "off"}
IDLE_TX, INTRANS, INERROR = pq.TransactionStatus.IDLE, pq.TransactionStatus.INTRANS, pq.TransactionStatus.INERROR
ACTIVE, ROW, ENDED = pq.TransactionStatus.ACTIVE, pq.ExecStatus.SINGLE_TUPLE, (pq.ExecStatus.TUPLES_OK,
                                                                            pq.ExecStatus.COMMAND_OK)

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
         "pg_terminate_backend", "pg_logical_emit_message"}
# Function names never called from here: Postgres's own pg_* (but the transaction's advisory locks), large objects,
# text search's ts_* (ts_stat and ts_rewrite run SQL text), dblink and the *_to_xml that run a query.
NEVER_PREFIXES = ("pg_", "lo_", "ts_", "dblink", "query_to_", "cursor_to_")
PG_ALLOWED = {"pg_advisory_xact_lock", "pg_advisory_xact_lock_shared", "pg_try_advisory_xact_lock",
              "pg_try_advisory_xact_lock_shared", "pg_backend_pid", "pg_listening_channels"}   # the last two: read only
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


def never(name):
    return name in NEVER or (name.startswith(NEVER_PREFIXES) and name not in PG_ALLOWED)


def refused_call(call):
    name = call["funcname"][-1]["String"]["sval"].lower()
    if never(name):
        return f"{name}() is not allowed"
    if name == "set_config":
        a = [const(x) for x in call.get("args", [])]
        if not (len(a) == 3 and a[0] in SETTABLE and SETTABLE[a[0]] in (None, a[1]) and a[2] is True):
            return "set_config sets only bomtree.user_id (to '') and bomtree.source, for this transaction"
    return None


def refused_field(field):
    """x.fn and (x).fn call fn(x) when x has no column fn: a field may not carry a name a call may not."""
    name = field.get("String", {}).get("sval", "").lower()
    if name == "set_config" or (name.startswith(NEVER_PREFIXES) or name in NEVER):
        return f"{name}: a function written as a field is not allowed"
    return None


def _check(sql):
    from pglast.parser import ParseError, parse_sql_json   # here: BOMapp's driver imports this file for the codec only
    if len(sql) > 1 << 20:     # the parse tree costs ~390 bytes a byte of SQL: 1 MiB of SQL took +342 MiB to check
        return ("54000", "a statement over 1 MiB: send less (values go as parameters)"), False
    try:
        tree = parse_sql_json(sql)
    except ParseError as e:
        return ("42601", f"syntax error: {e}"), False
    if len(tree) > 8 << 20:    # its JSON; Python's dicts of it take ~10 times as much
        return ("54000", "a statement too big to check: send less"), False
    stmts = json.loads(tree).get("stmts", [])
    if len(stmts) != 1:
        return ("42501", "send exactly one statement"), False
    tree = stmts[0]["stmt"]
    (kind, node), = tree.items()
    if not ((kind in STATEMENTS and "intoClause" not in node)
            or (kind == "TransactionStmt" and node.get("kind") in SAVEPOINTS)):
        return ("42501", f"{kind}: only SELECT, INSERT, UPDATE, DELETE, SHOW and savepoints run here"), False
    for key, value in walk(tree):
        if key == "FuncCall" and (why := refused_call(value)):
            return ("42501", why), False
        fields = (value.get("fields", [])[1:] if key == "ColumnRef" else
                  value.get("indirection", []) if key == "A_Indirection" else [])
        for field in fields:
            if why := refused_field(field):
                return ("42501", why), False
        if key in DML:
            rel = value.get("relation") or {}
            if rel.get("relname", "").startswith("pg_") or rel.get("schemaname") in ("pg_catalog", "information_schema"):
                return ("42501", "the system catalogs (pg_settings ...) are not changed from here"), False
    # a plain change, fit for many (which returns no rows): no RETURNING (returningList, returningClause in Postgres 18)
    return None, kind in DML and not any(k.startswith("returning") for k in node)


@lru_cache(maxsize=2048)
def _checked(sql):
    return _check(sql)


def checked(sql):
    return _checked(sql) if len(sql) <= 8192 else _check(sql)     # don't keep 1000-row INSERTs


# Connections: the app's agent and Hippo's limits from the first moment; given back with nothing left behind.
class Cursor(psycopg.RawCursor):
    """The extended query protocol for every statement, with parameters or without (psycopg would send one without as
    a simple query, which runs every statement in the text): Postgres runs exactly the one statement Hippo checked."""

    def _execute_send(self, query, *, force_extended=False, binary=None):   # psycopg 3.3's own hook (pinned)
        super()._execute_send(query, force_extended=True, binary=binary)

    def checked_rows(self, sql, params, budget):
        """psycopg 3.3's Cursor.stream(), one row at a time, for any statement: (row, the Python values it makes).
        Before a row becomes Python objects, the JSON it will make (its raw bytes, escapes counted) counts against
        `budget`, its values (each array or json element is one) against VALUES, the rows against ROWS; past one of
        them the statement is cancelled. At the end self.pgresult is the closing result: its status, its row count and
        its columns, even with no rows."""
        with self._conn.lock:
            try:
                self._conn.wait(self._stream_send_gen(sql, params, size=1))
                first, size, rows = True, 0, 0
                while (res := self._conn.wait(self._next_row(first))) is not None:
                    raw, values, rows = 0, 0, rows + 1
                    for c in range(res.nfields):   # ponytail: psycopg's C PGresult has no get_length, so one value at
                        v = res.get_value(0, c) or b""   # a time is copied to measure; PQgetlength if that hurts
                        raw += len(v)
                        size += len(v) + 5 * (len(v) - len(v.translate(None, WIDE)))
                        values += 1 + v.count(b",") + v.count(b"[") + v.count(b"{")
                    if raw > BIG:
                        DIRTY.add(self._conn)
                    if size > budget or values > VALUES or rows > ROWS:
                        raise Broken("54000", "the result is over Hippo's limits (64 MiB, 1,000,000 values in a row, "
                                              "1,000,000 rows): rolled back, ask for less")
                    yield self._tx.load_row(0, self._make_row), values
                    first = False
            finally:
                if self._pgconn.transaction_status == ACTIVE:     # stopped early: cancel, then read what came
                    self._conn._try_cancel()                      # (as psycopg's stream() does)
                    with contextlib.suppress(Exception):
                        while self._conn.wait(self._next_row(False)) is not None:
                            pass
                    with contextlib.suppress(Exception):
                        self._conn.wait(self._next_row(False))

    def _next_row(self, first):
        res = yield from fetch(self._pgconn)
        if res is None:
            return None
        if res.status == ROW:
            self.pgresult = res
            self._tx.set_pgresult(res, set_loaders=first)
            if first:
                self._make_row = self._make_row_maker()
            return res
        if res.status in ENDED:
            end = res
            while res is not None:
                res = yield from fetch(self._pgconn)
            self.pgresult = end
            return None
        return self._raise_for_result(res)


def connect_kwargs(agent, name):
    return {"application_name": f"hippo:{name}", "connect_timeout": 5, "prepare_threshold": None,  # DISCARD ALL drops
            "cursor_factory": Cursor,                                                              # prepared statements
            "options": f"{LIMITS} -c hippo.agent={agent.replace(' ', chr(92) + ' ')}"}


def tampered(conn):
    return conn.closed or any(conn.info.parameter_status(k) != v for k, v in REPORTED.items())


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


class Broken(Refused):
    """The transaction can't go on: it was rolled back, and the socket closes."""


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


class Held(contextlib.ExitStack):
    """One frame's big-transfer slot, from reading the frame to sending its reply: one at most, however big both are.
    serve() closes it after the reply is sent. The slots are the app's own, so a socket that never reads its reply
    holds up only its own app."""

    slot = False

    def __init__(self, slots):
        super().__init__()
        self.slots = slots

    def take(self, size):
        if size <= BIG or self.slot:
            return
        if not self.slots.acquire(timeout=BIG_WAIT):
            raise Refused("53300", "this app's large transfers are all in use: try again")
        self.slot = True
        self.callback(self.slots.release)


async def refuse(ws, state, message):
    """No transaction for this (accepted) socket: why, at once, then it closes; nothing it sends is read."""
    with contextlib.suppress(Exception):
        await ws.send_text(failure(state, message, False)[0])
        await ws.close(1013)


async def serve(ws, pool, agent, name, big_slots=None):
    """One transaction for as long as the socket lives: frames in, replies out, in order. Only a commit frame commits;
    the socket closing, IDLE s with no frame, TX_LIFE s in all, or Hippo stopping rolls it back."""
    try:
        conn = await run_in_threadpool(pool.getconn)
    except Exception as e:  # noqa: BLE001 - PoolTimeout, or Postgres refusing the login
        log.error("sql %s: no database connection: %s", name, e)
        return await refuse(ws, "08006", f"Hippo can't reach the database for {name}")
    born, end = time.monotonic(), "socket closed"
    try:
        while True:
            left = born + TX_LIFE - time.monotonic()
            try:
                if left <= 0:
                    raise TimeoutError
                frame = await asyncio.wait_for(ws.receive_text(), min(IDLE, left))
            except TimeoutError:
                end = "idle" if left > 0 else "too long"
                why = f"{IDLE} s without a statement" if left > 0 else f"open over {TX_LIFE} s"
                return await ws.close(4408, f"{why}: rolled back")
            held = Held(big_slots or BIG_SLOTS)
            try:
                out, done = await run_in_threadpool(step, conn, frame, agent, name, held)
                await ws.send_text(out)
                frame = out = None     # not held (up to 2 x 64 MiB) through the wait for the next frame
            finally:
                held.close()
            if done:
                end = "done"
                return await ws.close(1000)
    except (WebSocketDisconnect, OSError, RuntimeError, KeyError):   # KeyError: a binary frame
        pass
    finally:
        # a plain thread, not awaited: a cancelled task (Hippo stopping) can't skip it
        threading.Thread(target=give_back, args=(pool, conn), name="sql-give-back").start()
        log.debug("sql %s: %s after %.0f ms", name, end, (time.monotonic() - born) * 1000)


def step(conn, frame, agent, name, held):
    """One frame on a worker thread: (reply, done)."""
    def alive():
        return not conn.closed and conn.info.transaction_status in (INTRANS, INERROR)
    try:
        held.take(len(frame))
        if len(frame) > BIG:
            DIRTY.add(conn)                  # its parameters grow libpq's buffer, which stays: closed after the socket
        if frame.count(",") + frame.count("[") + frame.count("{") > VALUES:   # before json.loads makes them
            raise Refused("54000", f"over {VALUES} values in one frame: send fewer")
        try:
            msg = loads(frame)
            op, sql, params = msg["op"], msg.get("sql") or "", msg.get("params")
            rows = (params or []) if op == "many" else [params or []]
            if any(len(row) > PARAMS for row in rows):
                raise Refused("54000", f"over {PARAMS} parameters in one statement")
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return failure("08P01", "not this route's JSON", False)
        if op == "commit":
            return finish(conn, agent, name)
        if op == "rollback":
            conn.rollback()
            return dumps({"ok": True, "status": "ROLLBACK"}), True
        if op not in ("execute", "many"):
            return failure("08P01", f"unknown op {op!r}", False)
        why, plain_change = checked(sql)
        if why:
            log.warning("sql %s refused (%s): %.200s", name, why[1], sql)
            return failure(*why, True)
        if op == "many" and not plain_change:          # many is not read row by row: no rows may come back
            return failure("42501", "many takes only INSERT, UPDATE or DELETE without RETURNING", True)
        if tampered(conn):
            raise Broken("42501", "this session's settings were changed: rolled back, nothing saved")
        timer = threading.Timer(STATEMENT_CAP, cancel, (conn,))   # ponytail: a thread per statement; a shared
        timer.start()                                            # watchdog if statement rates ever get high
        try:
            out = run(conn, op, sql, params, held)
        finally:
            timer.cancel()
            timer.join()                                         # a cap firing just now never meets the next one
        if tampered(conn):
            raise Broken("42501", "the statement changed this session's settings: rolled back, nothing saved")
        return out, False
    except Broken as e:
        with contextlib.suppress(psycopg.Error):
            conn.rollback()
        log.error("sql %s: %s", name, e)
        return failure(e.state, str(e), False)
    except Refused as e:
        return failure(e.state, str(e), alive())
    except psycopg.Error as e:
        if conn.closed or conn.broken:
            return failure("08006", f"the database connection broke: {e}", False)
        return failure("XX000", str(e), alive(), diag_of(e) if e.sqlstate else None)
    except Exception as e:  # noqa: BLE001 - mostly a value with no wire form; the statement may have run
        return failure("0A000", f"{type(e).__name__}: {e}", alive())


def run(conn, op, sql, params, held):
    """Any statement row by row (Cursor.checked_rows): its raw bytes are counted before they become Python objects,
    its JSON after; past MAX_FRAME it stops, the statement is cancelled and the transaction rolled back."""
    cur = conn.cursor()
    if op == "many":
        cur.executemany(sql, params or [])
        return reply(cur.statusmessage, cur.rowcount, None, None)
    parts, batch, size, n, values = [], [], 2, 0, 0

    def add():
        nonlocal size, values
        part = dumps(batch)[1:-1]
        held.take(size + len(part))
        size += len(part) + 1
        if size > MAX_FRAME:                 # the statement may have finished: its changes go with the transaction
            raise Broken("54000", "the result is over 64 MiB: rolled back, ask for less")
        parts.append(part)
        batch.clear()
        values = 0

    rows = cur.checked_rows(sql, params or None, 2 * MAX_FRAME)   # raw: bytea comes as hex, 1.5x its JSON's base64
    try:
        for row, cost in rows:
            batch.append(row)
            n, values = n + 1, values + cost
            if len(batch) == BATCH or values > BATCH_VALUES:
                add()
        if batch:
            add()
    finally:
        rows.close()                      # stopped early: the statement is cancelled
    if conn.info.transaction_status != INTRANS:          # a backstop: checked() and Cursor let none by
        raise Broken("42501", "a statement that ended the transaction: rolled back")
    done = cur.pgresult                                  # the closing result (an empty one is falsy: test for None)
    status = done.command_status.decode() if done is not None and done.command_status else None
    count = done.command_tuples if done is not None and done.command_tuples is not None else n
    if not cur.description:
        return reply(status, count, None, None)
    return reply(status, count, columns(cur), f"[{','.join(parts)}]")


SWITCHES = ("bomtree.migration", "bomtree.lines_audited", "bomtree.direct")   # audit switches: off at every commit
AT_COMMIT = ("SELECT current_setting('hippo.agent', true), nullif(current_setting('bomtree.user_id', true), ''), "
             "current_user = session_user, "
             + ", ".join(f"current_setting('{s}', true)" for s in SWITCHES))


def finish(conn, agent, name):
    """Commit, as the app's agent only, with the audit switches off and the session's own login. A failed transaction
    is rolled back, as psycopg's commit does."""
    if conn.info.transaction_status == INTRANS:
        now_agent, person, own_login, *switches = conn.execute(AT_COMMIT).fetchone()
        if now_agent != agent or not own_login or any(s not in (None, "", "off") for s in switches):
            conn.rollback()
            log.error("sql %s: at commit hippo.agent %r, own login %s, switches %s: rolled back", name, now_agent,
                      own_login, switches)
            return failure("42501", "this transaction changed its agent, login or audit: rolled back, nothing saved",
                           False)
        conn.commit()
        log.log(logging.INFO if person else logging.DEBUG, "sql %s: commit, person %s", name, person)
        return dumps({"ok": True, "status": "COMMIT"}), True
    conn.rollback()
    return dumps({"ok": True, "status": "ROLLBACK"}), True


def give_back(pool, conn):
    if not conn.closed and conn.info.transaction_status != IDLE_TX:
        with contextlib.suppress(psycopg.Error):
            conn.rollback()       # waits on psycopg's connection lock if a cancelled call still runs
    if tampered(conn) or conn in DIRTY:
        conn.close()              # never reused: whatever was changed in it, or the big buffer libpq keeps
    pool.putconn(conn)            # a broken or closed one is dropped; the others are reset (DISCARD ALL)
