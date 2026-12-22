"""SQL for apps (sql.py, sqlwire.py; HIPPO_API.md section 12a) on the throwaway server: file 11 and the login bomapp
(password x), values both ways, one transaction per socket, the parse-tree check, slots, limits, the commit backstop,
ports and settings."""
import asyncio
import base64
import datetime as dt
import decimal
import hashlib
import logging
import math
import socket
import threading
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from starlette.websockets import WebSocketDisconnect
from websockets.sync.client import connect as ws_connect

from app import sql, sqlwire
from app.settings import S, startup_problems
from conftest import REPO, SERVER, TEST_URL

URL = "/api/v1/sql"


def sha(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def auth(app, secret):
    return {"Authorization": "Basic " + base64.b64encode(f"{app}:{secret}".encode()).decode()}


BOMAPP, DEV = auth("bomapp", "s"), auth("bomapp-dev", "d")


@pytest.fixture(scope="module", autouse=True)
def bomapp_login(client):            # client: the session's app, its database built and seeded
    with psycopg.connect(TEST_URL, autocommit=True) as c:
        c.execute((REPO / "11_bomapp.sql").read_text("utf-8"))     # safe to run again
        c.execute("DO $$ BEGIN CREATE ROLE bomapp LOGIN CONNECTION LIMIT 20 IN ROLE bomapp_app; "
                  "EXCEPTION WHEN duplicate_object THEN NULL; END $$")
        c.execute("ALTER ROLE bomapp LOGIN PASSWORD 'x'")
        for name, value in (("statement_timeout", "60s"), ("lock_timeout", "2s"),
                            ("idle_in_transaction_session_timeout", "60s")):
            c.execute(f"ALTER ROLE bomapp SET {name} = '{value}'")
    mp = pytest.MonkeyPatch()
    mp.setattr(S, "BOMAPP_DATABASE_URL", f"postgresql://bomapp:x@{SERVER}/bomtree_test")
    mp.setattr(S, "BOMAPP_SECRET_SHA256", sha("s"))
    mp.setattr(S, "BOMAPP_DEV_SECRET_SHA256", sha("d"))
    yield
    for p in sql.POOLS.values():
        p.close()
    sql.POOLS.clear()
    mp.undo()


@pytest.fixture(scope="module")
def private():
    with TestClient(sql.private_app) as c:
        yield c


def call(sock, op, sql_text=None, params=None):
    msg = {"op": op, **({"sql": sql_text} if sql_text is not None else {}), **({"params": params} if params else {})}
    sock.send_text(sqlwire.dumps(msg))
    return sqlwire.loads(sock.receive_text())


def once(client, sql_text, params=None, headers=BOMAPP):
    """One statement on a socket of its own, rolled back."""
    with client.websocket_connect(URL, headers=headers) as ws:
        out = call(ws, "execute", sql_text, params)
        call(ws, "rollback")
    return out


def superuser(sql_text, params=None):
    with psycopg.connect(TEST_URL, autocommit=True) as c:
        return c.execute(sql_text, params).fetchall()


def settled():
    """No session of the SQL route is left in a transaction (sockets give their connection back on a thread)."""
    for _ in range(50):
        if not superuser("SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE 'hippo:%' "
                         "AND state <> 'idle'")[0][0]:
            return True
        time.sleep(0.1)
    return False


def returned():
    """Every connection of BOMapp's pool is back in it: the sockets gave theirs back."""
    for _ in range(50):
        stats = sql.POOLS["bomapp"].get_stats()
        if stats["pool_available"] == stats["pool_size"]:
            return True
        time.sleep(0.1)
    return False


def mpn():
    return superuser("SELECT mpn FROM bomtree.parts WHERE code = 'P000001'")[0][0]


# 1. Values --------------------------------------------------------------------------------------------------------

def test_values_travel_both_ways(private):
    values = [decimal.Decimal("0.2500"), dt.datetime(2026, 12, 17, 9, 30, 1, 123456, tzinfo=dt.UTC),
              dt.date(2026, 12, 17), dt.timedelta(days=3, seconds=7, microseconds=9), uuid.uuid4(), bytes(range(256)),
              Jsonb({"a": [1, "x"]}), [1, 2 ** 40], dt.time(13, 14, 15, 16)]
    out = once(private, "SELECT $1::numeric, $2::timestamptz, $3::date, $4::interval, $5::uuid, $6::bytea, $7::jsonb, "
                        "$8::int8[], 'NaN'::float8, NULL::text, $9::time", values)
    assert out["ok"] and out["status"] == "SELECT 1" and out["rowcount"] == 1
    assert [oid for _, oid in out["columns"]] == [1700, 1184, 1082, 1186, 2950, 17, 3802, 1016, 701, 25, 1083]
    (row,) = out["rows"]
    assert row[:6] == values[:6] and str(row[0]) == "0.2500"           # numeric keeps its digits
    assert row[6] == {"a": [1, "x"]} and row[7] == [1, 2 ** 40] and math.isnan(row[8]) and row[9] is None
    assert row[10] == values[8]
    # the codec on its own: every tag round-trips, and NUL keys never come from data
    assert sqlwire.loads(sqlwire.dumps(values[:6] + [values[8]])) == values[:6] + [values[8]]
    with pytest.raises(TypeError):
        sqlwire.dumps([object()])


# 2. An empty SELECT still has its columns ------------------------------------------------------------------------

def test_empty_select_has_columns(private):
    out = once(private, "SELECT id, email FROM hippo.users WHERE false")
    citext = superuser("SELECT 'citext'::regtype::oid")[0][0]
    assert out["rows"] == [] and out["rowcount"] == 0 and out["columns"] == [["id", 20], ["email", citext]]


# 3. One transaction across frames, attributed to the person, App and the app's agent -------------------------------

def test_one_transaction_across_frames(private):
    writer = superuser("SELECT id FROM hippo.users WHERE email = 'writer@taraz.tech'")[0][0]
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "SELECT bomtree.begin_action($1, 'App')", [writer])["ok"]
        out = call(ws, "execute", "UPDATE bomtree.items SET description = $1 WHERE code = 'USM-3IV' "
                                  "RETURNING code, description", ["through Hippo"])
        assert out["status"] == "UPDATE 1" and out["rows"] == [["USM-3IV", "through Hippo"]]
        assert call(ws, "execute", "SAVEPOINT a")["status"] == "SAVEPOINT"
        dup = call(ws, "execute", "INSERT INTO bomtree.families (code, name) VALUES ('USM', 'again')")
        assert dup["ok"] is False and dup["open"] is True
        assert dup["error"]["sqlstate"] == "23505" and dup["error"]["constraint_name"] == "families_code_key"
        assert call(ws, "execute", "ROLLBACK TO SAVEPOINT a")["status"] == "ROLLBACK"
        assert call(ws, "commit") == {"ok": True, "status": "COMMIT"}
    assert superuser("SELECT description FROM bomtree.items WHERE code = 'USM-3IV'") == [("through Hippo",)]
    assert superuser("SELECT user_id, source, agent, entity_type FROM bomtree.audit_log ORDER BY id DESC LIMIT 1") \
        == [(writer, "App", "BOMTree app", "items")]


def test_many_and_bad_frames(private):
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "many", "UPDATE bomtree.parts SET mpn = $1 WHERE code = $2", [["A", "P000001"], ["B", "P000001"]])
        assert out == {"ok": True, "status": "UPDATE 1", "rowcount": 2, "columns": None, "rows": None}
        assert call(ws, "execute", "SELECT mpn FROM bomtree.parts WHERE code = 'P000001'")["rows"] == [["B"]]
        out = call(ws, "frobnicate")
        assert out["error"]["sqlstate"] == "08P01" and out["open"] is False      # and the socket is closed
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        ws.send_text('{"op": "execute", "sql": "SELECT 1", "params": [{"\\u0000": "nothing"}]}')
        assert sqlwire.loads(ws.receive_text())["error"]["sqlstate"] == "08P01"
    assert settled() and mpn() == "R1K"


# 4. Locks hold across frames -------------------------------------------------------------------------------------

def test_locks_hold_across_frames(private):
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "SELECT id FROM bomtree.parts WHERE code = 'P000001' FOR UPDATE")["rowcount"] == 1
        with psycopg.connect(TEST_URL, autocommit=True) as su:
            su.execute("SET lock_timeout = '100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                su.execute("UPDATE bomtree.parts SET mpn = mpn WHERE code = 'P000001'")
            assert call(ws, "commit")["status"] == "COMMIT"
            su.execute("UPDATE bomtree.parts SET mpn = mpn WHERE code = 'P000001'")         # free once committed


# 5. Refusals: nothing ran, and the transaction goes on --------------------------------------------------------------

REFUSED = [
    "SET statement_timeout=0", "RESET ALL", "SET ROLE bomapp_app", "SET SESSION AUTHORIZATION postgres", "DISCARD ALL",
    "ALTER ROLE bomapp SET statement_timeout=0", "ALTER ROLE bomapp PASSWORD 'y'",
    "SELECT set_config('hippo.agent','Blue',true)", "SELECT set_config('bomtree.user_id','1',true)",
    "SELECT set_config('bomtree.source','App',false)", "SELECT pg_catalog.set_config('bomtree.user_id','',false)",
    "UPDATE pg_settings SET setting='0' WHERE name='statement_timeout'",
    ("WITH u AS (UPDATE pg_catalog.pg_settings SET setting='0' WHERE name='statement_timeout' RETURNING *) "
     "SELECT * FROM u"),
    "SELECT query_to_xml('select 1',true,true,'')", "SELECT pg_advisory_lock(1)", "SELECT * FROM pg_sleep(1)",
    "SELECT pg_terminate_backend(1)", "SELECT lo_import('/etc/passwd')",
    "CREATE TEMP TABLE t(i int)", "SELECT 1 INTO TEMP t", "DO $$ BEGIN END $$", "COMMIT", "BEGIN", "SELECT 1; SELECT 2",
    "LISTEN x", "COPY bomtree.items TO STDOUT", "PREPARE p AS SELECT 1", "",
    "/* /* */ SELECT */ SET LOCAL bomtree.user_id = 42",          # C's bypass: a nested comment hides the SET
    # x.fn and (x).fn call fn(x): ts_stat runs SQL text (the security review's way to set_config anything)
    "SELECT ('SELECT set_config(''hippo.agent'',''Blue'',true)::tsvector'::text).ts_stat",
    "SELECT x.ts_stat FROM unnest(ARRAY['SELECT set_config(''hippo.agent'',''Blue'',true)::tsvector']) x",
    "SELECT (1).pg_advisory_lock", "SELECT (0.01::float8).pg_sleep", "SELECT (-1).lo_creat",
    "SELECT x.set_config FROM (SELECT 1) x", "SELECT (1).\"PG_SLEEP\"",
    "SELECT pg_logical_emit_message(false, 'x', 'y')", "SELECT pg_reload_conf()", "SELECT ts_stat('SELECT 1')",
    "select 1 frm x",
]
UNTOUCHED = ("SELECT current_user, current_setting('statement_timeout'), current_setting('hippo.agent'), "
             "coalesce(current_setting('bomtree.user_id', true), ''), to_regclass('pg_temp.t') IS NULL, "
             "(SELECT count(*) FROM pg_prepared_statements), (SELECT count(*) FROM pg_listening_channels()), "
             "(SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid())")


@pytest.mark.parametrize("bad", REFUSED)
def test_refused(private, bad):
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "execute", bad)
        assert out["ok"] is False and out["open"] is True
        assert out["error"]["sqlstate"] == ("42601" if "frm" in bad else "42501")
        assert set(out["error"]) == {"sqlstate", "message_primary"}       # Hippo's answer: Postgres never saw it
        assert call(ws, "execute", UNTOUCHED)["rows"] == [["bomapp", "1min", "BOMTree app", "", True, 0, 0, 0]]
        call(ws, "rollback")


def test_a_statement_over_1_mib_is_refused_unparsed(private):
    """sqlwire._check: its parse tree costs ~390 bytes a byte of SQL, so a text over 1 MiB is never parsed."""
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "execute", "SELECT " + "true OR " * 150_000 + "true")   # 1.2 MB, and no , [ { for VALUES to count
        assert out["ok"] is False and out["open"] is True and out["error"]["sqlstate"] == "54000"
        assert call(ws, "execute", "SELECT 1")["rows"] == [[1]]
        call(ws, "rollback")


# 6. What BOMapp's SQL needs passes ---------------------------------------------------------------------------------

def test_allowed_forms(private):
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "execute", "SELECT set_config('bomtree.user_id','',true), set_config('bomtree.source',$1,true)",
                   ["Import"])
        assert out["rows"] == [["", "Import"]]
        assert call(ws, "execute", "SELECT pg_advisory_xact_lock(1)")["ok"]
        out = call(ws, "execute", "SHOW transaction_isolation")
        assert out["rows"] == [["read committed"]] and out["columns"][0][0] == "transaction_isolation"
        assert call(ws, "execute", "VALUES (1, 'a')")["rows"] == [[1, "a"]]
        assert call(ws, "execute", "RELEASE SAVEPOINT nothing")["error"]["sqlstate"] == "3B001"   # Postgres's answer
        assert call(ws, "rollback") == {"ok": True, "status": "ROLLBACK"}


def test_agent_survives_the_pool_reset(private, monkeypatch):
    monkeypatch.setitem(sql.SQL_APPS["bomapp"], "slots", 1)      # a pool of one connection, so the second socket
    monkeypatch.setattr(sql, "POOLS", {})                          # gets the first one's, after DISCARD ALL
    try:
        seen = []
        for _ in range(2):
            with private.websocket_connect(URL, headers=BOMAPP) as ws:
                seen.append(call(ws, "execute", "SELECT pg_backend_pid(), current_setting('hippo.agent'), "
                                                "current_setting('lock_timeout')")["rows"][0])
                call(ws, "commit")
        assert seen[0] == seen[1] and seen[1][1:] == ["BOMTree app", "2s"]
    finally:
        sql.POOLS["bomapp"].close()


# 7. Who gets in, and on which port ---------------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, auth("bomapp", "wrong"), auth("nobody", "s"), auth("bomapp-dev", "s"),
                                     {"Authorization": "Bearer s"}, {"Authorization": "Basic not*base64"},
                                     {"Authorization": "Basic \u00e9\u00e9".encode("latin-1")}])   # not ASCII: no 500
def test_refused_before_the_handshake(private, headers):
    with pytest.raises(WebSocketDisconnect) as e, private.websocket_connect(URL, headers=headers):
        pass
    assert e.value.code == 1008


def test_private_app_not_on_the_public_port(client):
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect(URL, headers=BOMAPP):
        pass
    assert e.value.code == 1008


def test_laptop_app_on_the_public_port(client):
    out = once(client, "SELECT current_user, current_setting('application_name')", headers=DEV)
    assert out["rows"] == [["bomapp", "hippo:bomapp-dev"]]


def test_two_secrets_while_it_changes(private, monkeypatch):
    monkeypatch.setattr(S, "BOMAPP_SECRET_SHA256", f"{sha('old')}, {sha('s').upper()}")
    for secret in ("old", "s"):
        assert once(private, "SELECT 1", headers=auth("bomapp", secret))["rows"] == [[1]]


# 8-10. Idle, disconnect, busy ---------------------------------------------------------------------------------------

def test_idle_socket_rolls_back(private, monkeypatch):
    monkeypatch.setattr(sqlwire, "IDLE", 0.5)
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'IDLE' WHERE code = 'P000001'")["rowcount"] == 1
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
        assert e.value.code == 4408
    assert settled() and returned() and mpn() == "R1K"


def test_disconnect_rolls_back_and_frees_the_slot(private, monkeypatch):
    monkeypatch.setitem(sql.SLOTS, "bomapp", threading.BoundedSemaphore(1))
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'GONE' WHERE code = 'P000001'")["rowcount"] == 1
    assert once(private, "SELECT mpn FROM bomtree.parts WHERE code = 'P000001'")["rows"] == [["R1K"]]
    assert settled() and returned() and mpn() == "R1K"


def test_busy(private, monkeypatch):
    monkeypatch.setitem(sql.SLOTS, "bomapp", threading.BoundedSemaphore(1))
    with private.websocket_connect(URL, headers=BOMAPP) as first:
        assert call(first, "execute", "SELECT 1")["ok"]
        with private.websocket_connect(URL, headers=BOMAPP) as second:
            out = call(second, "execute", "SELECT 1")
            assert out["ok"] is False and out["open"] is False and out["error"]["sqlstate"] == "53300"
            with pytest.raises(WebSocketDisconnect) as e:
                second.receive_text()
            assert e.value.code == 1013
        assert call(first, "rollback")["status"] == "ROLLBACK"


def test_a_busy_socket_still_ends(private, monkeypatch):
    """Frames before every IDLE don't keep a transaction (and its locks) open past TX_LIFE."""
    monkeypatch.setattr(sqlwire, "TX_LIFE", 1)
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'LONG' WHERE code = 'P000001'")["rowcount"] == 1
        with pytest.raises(WebSocketDisconnect) as e:
            for _ in range(20):
                time.sleep(0.3)
                call(ws, "execute", "SELECT 1")
        assert e.value.code == 4408
    assert settled() and returned() and mpn() == "R1K"


# 11-12. Limits ---------------------------------------------------------------------------------------------------

def test_statement_cap(private, monkeypatch):
    monkeypatch.setattr(sqlwire, "STATEMENT_CAP", 0.5)
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        start = time.monotonic()
        out = call(ws, "execute", "SELECT count(*) FROM generate_series(1, 200000000)")
        assert time.monotonic() - start < 10
        assert out["error"]["sqlstate"] == "57014" and "user request" in out["error"]["message_primary"]
        assert out["open"] is True
        assert call(ws, "execute", "SELECT 1")["error"]["sqlstate"] == "25P02"     # failed: only a rollback helps
        assert call(ws, "commit") == {"ok": True, "status": "ROLLBACK"}             # as psycopg's commit does


def test_result_over_the_frame_budget(private, monkeypatch):
    monkeypatch.setattr(sqlwire, "MAX_FRAME", 1000)
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "execute", "SELECT repeat('x', 2000)")
        assert out["error"]["sqlstate"] == "54000" and out["open"] is False       # rolled back, the socket closes
    assert once(private, "SELECT repeat('x', 900)")["rows"] == [["x" * 900]]


def test_changes_that_return_rows_are_read_row_by_row(private, monkeypatch):
    """Every statement goes through the row-by-row budget, RETURNING and data-modifying CTEs too (the review measured
    gigabytes from one small frame before); status, count and columns still come from Postgres's closing result."""
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "execute", "UPDATE bomtree.parts SET mpn = mpn WHERE code = 'P000001' RETURNING code")
        assert (out["status"], out["rowcount"], out["rows"]) == ("UPDATE 1", 1, [["P000001"]])
        out = call(ws, "execute", "UPDATE bomtree.parts SET mpn = mpn WHERE false RETURNING code, mpn")
        assert (out["status"], out["rowcount"], out["rows"]) == ("UPDATE 0", 0, [])
        assert [name for name, _ in out["columns"]] == ["code", "mpn"]
        out = call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'ROWS' WHERE code = 'P000001'")
        assert (out["status"], out["rowcount"], out["columns"], out["rows"]) == ("UPDATE 1", 1, None, None)
    monkeypatch.setattr(sqlwire, "MAX_FRAME", 1000)
    for big in ("UPDATE bomtree.parts SET mpn = 'BIG' RETURNING repeat('x', 2000)",
                ("WITH u AS (UPDATE bomtree.parts SET mpn = 'BIG' RETURNING code) SELECT repeat('x', 600) FROM u, "
                 "generate_series(1, 5)")):
        with private.websocket_connect(URL, headers=BOMAPP) as ws:
            assert call(ws, "execute", "SELECT 1")["ok"]
            out = call(ws, "execute", big)
            assert out["error"]["sqlstate"] == "54000" and out["open"] is False, big   # rolled back, socket closed
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()
        assert settled() and mpn() == "R1K"


def test_result_limits_before_values_become_python(private, monkeypatch):
    """Rows, values (array and json elements) and escaped JSON are counted on the raw row, before psycopg loads it;
    many takes only plain changes (it is not read row by row)."""
    for name, value, sql_text in (("ROWS", 5, "SELECT g FROM generate_series(1, 10) g"),
                                  ("VALUES", 50, "SELECT array_fill(1, ARRAY[100])"),
                                  ("MAX_FRAME", 1000, "SELECT repeat(chr(1), 400)")):   # 400 raw bytes, 2400 as JSON
        with monkeypatch.context() as m:
            m.setattr(sqlwire, name, value)
            with private.websocket_connect(URL, headers=BOMAPP) as ws:
                out = call(ws, "execute", sql_text)
                assert out["error"]["sqlstate"] == "54000" and out["open"] is False, name
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "many", "SELECT repeat('x', $1)", [[10]])
        assert out["error"]["sqlstate"] == "42501" and out["open"] is True
        out = call(ws, "many", "UPDATE bomtree.parts SET mpn = mpn WHERE code = $1 RETURNING code", [["P000001"]])
        assert out["error"]["sqlstate"] == "42501"
        call(ws, "rollback")
    assert settled()


def test_a_connection_that_moved_a_big_frame_is_not_reused(private, monkeypatch):
    """libpq keeps the largest buffer it ever needed: such a connection is closed, not given back."""
    monkeypatch.setitem(sql.SQL_APPS["bomapp"], "slots", 1)      # a pool of one connection
    monkeypatch.setattr(sql, "POOLS", {})
    monkeypatch.setattr(sqlwire, "BIG", 100)
    try:
        pids = [once(private, "SELECT pg_backend_pid()")["rows"][0][0]]
        pids.append(once(private, "SELECT pg_backend_pid(), repeat('x', 200)")["rows"][0][0])   # a big row
        assert returned()
        pids.append(once(private, "SELECT pg_backend_pid()")["rows"][0][0])
        assert pids[0] == pids[1] != pids[2]
    finally:
        sql.POOLS["bomapp"].close()


def test_big_frames_wait_for_a_slot_of_their_own_app(private, client, monkeypatch):
    monkeypatch.setattr(sqlwire, "BIG", 100)
    monkeypatch.setattr(sqlwire, "BIG_WAIT", 0.1)
    for name in ("bomapp", "bomapp-dev"):
        monkeypatch.setitem(sql.BIG_SLOTS, name, threading.BoundedSemaphore(1))
    mine = sql.BIG_SLOTS["bomapp"]
    mine.acquire()                                 # another bomapp socket is moving a big frame
    try:
        with private.websocket_connect(URL, headers=BOMAPP) as ws:
            out = call(ws, "execute", "SELECT $1::text", ["x" * 200])
            assert out["ok"] is False and out["error"]["sqlstate"] == "53300"
            assert out["open"] is False                                    # no transaction had begun
        assert once(client, "SELECT $1::text", ["x" * 200], headers=DEV)["ok"]   # the laptop's slot is its own
    finally:
        mine.release()
    assert once(private, "SELECT $1::text", ["x" * 200])["rows"] == [["x" * 200]]   # in and out on one free slot
    assert mine.acquire(blocking=False)                                             # and given back


def test_too_many_values_or_parameters(private, monkeypatch):
    monkeypatch.setattr(sqlwire, "VALUES", 50)
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "SELECT 1")["ok"]                       # the transaction is open
        out = call(ws, "execute", "SELECT $1::text", ["a,b," * 30])        # commas in strings count: on the safe side
        assert out["error"]["sqlstate"] == "54000" and out["open"] is True
        call(ws, "rollback")
    monkeypatch.setattr(sqlwire, "VALUES", 1_000_000)
    monkeypatch.setattr(sqlwire, "PARAMS", 3)
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "SELECT 1")["ok"]
        assert call(ws, "execute", "SELECT $1, $2, $3, $4", [1, 2, 3, 4])["error"]["sqlstate"] == "54000"
        assert call(ws, "many", "SELECT $1, $2, $3, $4", [[1, 2, 3, 4]])["error"]["sqlstate"] == "54000"
        assert call(ws, "execute", "SELECT $1::int + $2 + $3", [1, 2, 3])["rows"] == [[6]]
        call(ws, "rollback")


# 13. The commit backstop -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("change", ["set_config('hippo.agent', 'Blue', true)",
                                    "set_config('bomtree.migration', 'on', true)",
                                    "set_config('bomtree.direct', 'on', true)"])
def test_commit_backstop(private, monkeypatch, change):
    real = sqlwire.checked
    monkeypatch.setattr(sqlwire, "checked", lambda s: (None, False) if "set_config" in s else real(s))
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'BLUE' WHERE code = 'P000001'")["rowcount"] == 1
        assert call(ws, "execute", f"SELECT {change}")["ok"]
        out = call(ws, "commit")
        assert out["ok"] is False and out["open"] is False and out["error"]["sqlstate"] == "42501"
    assert settled() and mpn() == "R1K"


def test_postgres_runs_one_statement_whatever_the_check_lets_by(private, monkeypatch):
    """The extended protocol for every statement: Postgres refuses a second one itself (the review's way past a check
    that read the text with standard_conforming_strings on, while the session had it off)."""
    monkeypatch.setattr(sqlwire, "checked", lambda s: (None, False))
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        out = call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'TWO' WHERE code = 'P000001'; SELECT 1")
        assert out["error"]["sqlstate"] == "42601" and "multiple commands" in out["error"]["message_primary"]
        call(ws, "rollback")
    assert settled() and mpn() == "R1K"


def test_a_statement_that_changes_how_sql_is_read_ends_the_transaction(private, monkeypatch):
    monkeypatch.setattr(sqlwire, "checked", lambda s: (None, False))
    with private.websocket_connect(URL, headers=BOMAPP) as ws:
        assert call(ws, "execute", "UPDATE bomtree.parts SET mpn = 'SCS' WHERE code = 'P000001'")["rowcount"] == 1
        out = call(ws, "execute", "SELECT set_config('standard_conforming_strings', 'off', false)")
        assert out["ok"] is False and out["open"] is False and out["error"]["sqlstate"] == "42501"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert settled() and mpn() == "R1K"
    assert once(private, "SHOW standard_conforming_strings")["rows"] == [["on"]]     # that connection was not reused


# 14. Health and the listener ----------------------------------------------------------------------------------------

def test_health_fails_while_the_port_is_down(client, monkeypatch):
    assert client.get("/health").status_code == 200 and not sql.down()      # SQL_PORT 0: off
    monkeypatch.setattr(S, "SQL_PORT", 8001)
    assert sql.down()
    r = client.get("/health")
    assert r.status_code == 503 and r.json() == {"ok": False}


def test_listener_is_dual_stack(monkeypatch):
    monkeypatch.setattr(sql, "LISTENER", {})
    monkeypatch.setattr(sql, "POOLS", {})
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    monkeypatch.setattr(S, "SQL_PORT", port)
    asyncio.run(sql.start())
    hosts = ("127.0.0.1", "[::1]") if socket.has_dualstack_ipv6() else ("127.0.0.1",)
    try:
        assert sql.listening() and not sql.down()
        for host in hosts:
            # a fresh header: TestClient adds its own Sec-WebSocket-Key to the dicts it is given
            with ws_connect(f"ws://{host}:{port}{URL}", additional_headers=auth("bomapp", "s"), open_timeout=5) as ws:
                ws.send(sqlwire.dumps({"op": "execute", "sql": "SELECT current_user"}))
                assert sqlwire.loads(ws.recv(timeout=10))["rows"] == [["bomapp"]]
                ws.send(sqlwire.dumps({"op": "rollback"}))
                assert sqlwire.loads(ws.recv(timeout=10))["status"] == "ROLLBACK"
    finally:
        sql.stop()
    assert not sql.listening()
    access = logging.getLogger("uvicorn.access")      # the main server's request log is left as it was
    assert access.propagate and not access.disabled
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    if len(hosts) == 1:
        pytest.skip("no IPv6 here, so [::1] was not checked: see README, Tests")


def test_a_wrong_password_shows_at_startup(monkeypatch, caplog):
    caplog.set_level(logging.INFO, "bomtree")
    sql.check_logins()
    assert "the database login bomapp works" in caplog.text
    caplog.clear()
    monkeypatch.setattr(S, "BOMAPP_DATABASE_URL", S.BOMAPP_DATABASE_URL.replace("bomapp:x@", "bomapp:wrong-pw@"))
    sql.check_logins()
    assert "can't log in to the database (BOMAPP_DATABASE_URL)" in caplog.text and "wrong-pw" not in caplog.text


# 15. Settings ----------------------------------------------------------------------------------------------------

def test_startup_refuses_a_hippo_login(monkeypatch):
    for name, value in (("ENVIRONMENT", "production"), ("SECRET_KEY", "k" * 40), ("DEV_LOGIN", False),
                        ("GOOGLE_CLIENT_ID", "g"), ("MS_CLIENT_ID", "")):
        monkeypatch.setattr(S, name, value)
    problem = "BOMAPP_DATABASE_URL must log in as bomapp (file 11), never as one of Hippo's own logins"
    for url, problems in ((f"postgresql://hippo_admin:x@{SERVER}/bomtree_test", [problem]),
                          ("postgresql://bomapp:x@postgres.railway.internal:5432/railway", []),
                          ("not a = url ' at all", [problem]), ("", [])):
        monkeypatch.setattr(S, "BOMAPP_DATABASE_URL", url)
        assert startup_problems() == problems
