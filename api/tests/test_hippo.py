"""Hippo: each level enforced by Postgres, preview then confirm, the change log, and the People page."""
import psycopg

from conftest import TEST_URL
from test_connector import rpc, sign_in_connector


def one(sql):
    with psycopg.connect(TEST_URL) as c:
        return c.execute(sql).fetchone()


def tool(client, token, name, **args):
    return rpc(client, token, "tools/call", {"name": name, "arguments": args})


def token(client, email):
    return sign_in_connector(client, email)[0]["access_token"]


def test_discovery(client):
    r = client.post("/hippo/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401 and "oauth-protected-resource/hippo/mcp" in r.headers["www-authenticate"]
    assert client.get("/.well-known/oauth-protected-resource/hippo/mcp").json()["resource"].endswith("/hippo/mcp")
    # sign-in codes only ever go back to Claude, never to another site
    assert client.post("/oauth/register", json={"redirect_uris": ["https://evil.example/cb"]}).status_code == 400
    assert client.post("/oauth/register", json={"redirect_uris": ["http://localhost:3118/callback"]}).status_code == 201


def test_app_login_only_records_sign_ins():
    """The service's own login (DATABASE_URL) only records sign-ins: it must not be able to rewrite who someone is."""
    with psycopg.connect(TEST_URL) as c:
        c.execute("SET ROLE bomtree_app")
        c.execute("UPDATE hippo.users SET last_login_at = now() WHERE email = 'guest@partner.org'")
        for bad in ("UPDATE hippo.users SET email = 'me@evil.example' WHERE email = 'admin@taraz.tech'",
                    "INSERT INTO hippo.users (email, name) VALUES ('x@evil.example', 'X')",
                    "UPDATE hippo.access SET level = 'admin'"):
            c.execute("SAVEPOINT s")
            try:
                c.execute(bad)
                raise AssertionError(f"allowed: {bad}")
            except psycopg.errors.InsufficientPrivilege:
                c.execute("ROLLBACK TO SAVEPOINT s")
        c.rollback()


def test_levels_preview_confirm_and_log(client):
    admin, writer = token(client, "admin@taraz.tech"), token(client, "writer@taraz.tech")
    reader, guest = token(client, "reader@taraz.tech"), token(client, "guest@partner.org")
    assert rpc(client, admin, "initialize", {"protocolVersion": "2025-06-18"})["serverInfo"]["name"] == "Hippo"
    assert {t["name"] for t in rpc(client, admin, "tools/list")["tools"]} == {"query", "run_sql", "mongo", "storage"}

    # no Hippo level: nothing; read: reads only, one statement at a time
    assert tool(client, guest, "query", sql="SELECT 1")["isError"]
    assert tool(client, reader, "query", sql="SELECT count(*) FROM bomtree.items")["structuredContent"]["rows"][0][0] >= 3
    assert "multiple commands" in tool(client, reader, "query", sql="SELECT 1; SELECT 2")["content"][0]["text"]
    assert tool(client, reader, "query", sql="DELETE FROM bomtree.parts")["isError"]
    assert tool(client, reader, "run_sql", sql="SELECT 1", reason="r")["isError"]

    # admin changes structure: a new schema, a table with a rule, a function (with ; inside), an index on BOMTree
    def admin_sql(sql, **kw):
        r = tool(client, admin, "run_sql", sql=sql, reason="costs come to Hippo", confirm=True, agent="Claude", **kw)
        assert not r.get("isError"), r
        return r["structuredContent"]
    admin_sql("CREATE SCHEMA costs", books_note="Books/Hippo Database.md")
    admin_sql("CREATE TABLE costs.part_cost (code text PRIMARY KEY, usd numeric NOT NULL CHECK (usd >= 0))")
    admin_sql("CREATE FUNCTION costs.total() RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN RETURN (SELECT sum(usd) FROM costs.part_cost); END $$")
    admin_sql("CREATE INDEX parts_mpn_lower_idx ON bomtree.parts (lower(mpn))")
    assert one("SELECT who, books_note FROM hippo.change_log WHERE command = 'CREATE SCHEMA' AND books_note IS NOT NULL") == (
        "admin@taraz.tech", "Books/Hippo Database.md")
    # the event trigger logs the same change too, naming the object and the real database login
    assert one("SELECT who, db_login FROM hippo.change_log WHERE objects = 'bomtree.parts_mpn_lower_idx'") == (
        "admin@taraz.tech", "hippo_admin")

    # write changes rows (in tables an admin made later too): preview first, then confirm
    ins = "INSERT INTO costs.part_cost VALUES ('P000001', 0.25)"
    p = tool(client, writer, "run_sql", sql=ins, reason="DigiKey price", agent="Flow")["structuredContent"]   # costs: open to all
    assert p["saved"] is False and p["status"] == "INSERT 0 1" and one("SELECT count(*) FROM costs.part_cost") == (0,)
    s = tool(client, writer, "run_sql", sql=ins, reason="DigiKey price", confirm=True, agent="Flow")["structuredContent"]
    assert s["saved"] is True and one("SELECT usd FROM costs.part_cost")[0] == 0.25
    assert one("SELECT who, command, reason, agent FROM hippo.change_log ORDER BY id DESC LIMIT 1") == (
        "writer@taraz.tech", "INSERT 0 1", "DigiKey price", "Flow")
    assert tool(client, reader, "query", sql="SELECT costs.total()")["structuredContent"]["rows"] == [["0.25"]]
    # BOMTree's own audit log names the person
    tool(client, writer, "run_sql", sql="UPDATE bomtree.families SET notes = 'via Hippo' WHERE code = 'USM'", reason="r",
         confirm=True, agent="Blue")
    assert one("SELECT u.email, a.agent FROM bomtree.audit_log a JOIN hippo.users u ON u.id = a.user_id "
               "WHERE a.entity_type = 'families' ORDER BY a.id DESC LIMIT 1") == ("writer@taraz.tech", "Blue")

    # write may not change structure, people, rights or the log; nobody may end the transaction or skip the reason
    for bad in ("ALTER TABLE costs.part_cost ADD COLUMN note text", "UPDATE hippo.access SET level = 'admin'",
                "DELETE FROM bomtree.user_roles", "DELETE FROM hippo.change_log", "COMMIT",
                "INSERT INTO hippo.change_log (who, db_login, command, statement) VALUES ('x', 'postgres', 'x', 'x')"):
        assert tool(client, writer, "run_sql", sql=bad, reason="r", confirm=True, agent="Blue")["isError"], bad
    assert tool(client, writer, "run_sql", sql="SELECT 1", reason=" ")["isError"]
    # admins can't touch the log either
    for bad in ("DELETE FROM hippo.change_log", "DROP TABLE hippo.change_log", "DROP EVENT TRIGGER hippo_log_ddl"):
        assert tool(client, admin, "run_sql", sql=bad, reason="r", confirm=True, agent="Blue")["isError"], bad

    # structure changed outside the connector is logged too
    with psycopg.connect(TEST_URL, autocommit=True) as c:
        c.execute("CREATE TABLE costs.scratch (a int)")
    assert one("SELECT who, objects FROM hippo.change_log ORDER BY id DESC LIMIT 1") == ("postgres", "costs.scratch")


def test_writers_keep_a_schema_to_its_agents(client):
    admin, writer = token(client, "admin@taraz.tech"), token(client, "writer@taraz.tech")

    def run(tok, sql, agent, **kw):
        return tool(client, tok, "run_sql", sql=sql, reason="plans test", confirm=True, agent=agent, **kw)

    for sql in ("CREATE SCHEMA plans", "CREATE TABLE plans.runs (id int PRIMARY KEY, note text)",
                "SELECT hippo.guard_schema('plans')", "INSERT INTO hippo.writers VALUES ('plans', 'Blue')"):
        r = run(admin, sql, "Claude")
        assert not r.get("isError"), (sql, r)
    assert one("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'plans.runs'::regclass AND tgname = 'hippo_writers'") == (1,)

    r = run(writer, "INSERT INTO plans.runs VALUES (1, 'x')", "Flow")
    assert r["isError"] and r["content"][0]["text"].startswith("Flow may not change plans.runs: only Blue change")
    assert tool(client, writer, "run_sql", sql="INSERT INTO plans.runs VALUES (1)", reason="r")["isError"]   # no agent
    assert not run(writer, "INSERT INTO plans.runs VALUES (1, 'x')", "Blue").get("isError")
    assert not run(writer, "SELECT count(*) FROM plans.runs", "Flow").get("isError")           # reading is open
    assert one("SELECT agent FROM hippo.change_log WHERE statement LIKE 'INSERT INTO plans.runs%' AND agent IS NOT NULL") == ("Blue",)
    # a change in an open schema whose trigger writes into a guarded one (hippo.users keeps BOMTree's audit trigger)
    # is decided on its own table: the audit row it adds to bomtree.audit_log is not checked again
    r = run(admin, "UPDATE hippo.users SET name = 'Reader (Flow)' WHERE email = 'reader@taraz.tech'", "Flow")
    assert not r.get("isError"), r
    assert one("SELECT agent FROM bomtree.audit_log WHERE entity_type = 'users' ORDER BY id DESC LIMIT 1") == ("Flow",)
    run(admin, "UPDATE hippo.users SET name = 'Reader' WHERE email = 'reader@taraz.tech'", "Flow")
    assert run(admin, "INSERT INTO bomtree.audit_log (source, action, entity_type) VALUES ('App', 'x', 'x')",
               "Flow")["isError"]                                                  # a direct write still is
    # a preview shows the refusal too, and work done without an agent (psql, scripts) is not checked
    assert tool(client, writer, "run_sql", sql="DELETE FROM plans.runs", reason="r", agent="Flow")["isError"]
    with psycopg.connect(TEST_URL, autocommit=True) as c:
        c.execute("TRUNCATE plans.runs")
        c.execute("BEGIN")
        c.execute("SELECT set_config('hippo.agent', 'Flow', true)")
        try:
            c.execute("TRUNCATE plans.runs")
            raise AssertionError("TRUNCATE allowed for Flow")
        except psycopg.Error as e:
            assert e.sqlstate == "BT403", e
        c.execute("ROLLBACK")


def test_busy_limit():
    """The MongoDB and object store APIs run at most N calls at once; past that, 503 at once, not a queue that
    would hold the app's worker threads."""
    import asyncio

    import httpx
    from fastapi import APIRouter, FastAPI

    from app.hippo import busy_limited
    router, release = APIRouter(route_class=busy_limited("Thing", 1)), asyncio.Event()

    @router.get("/slow")
    async def slow():
        await release.wait()
        return {"ok": True}
    app = FastAPI()
    app.include_router(router)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            first = asyncio.create_task(c.get("/slow"))
            await asyncio.sleep(0.2)
            second = await c.get("/slow")
            release.set()
            out = [(await first).status_code, second.status_code, second.headers.get("retry-after")]
            out.append((await c.get("/slow")).status_code)       # free again once the first is done
            return out
    assert asyncio.run(run()) == [200, 503, "5", 200]


def test_a_stopped_change_says_what_already_ran():
    """When the change log can't be written, a call stops before the next step and says which steps already ran."""
    import pytest
    from fastapi import HTTPException

    from app.hippo import Changes

    def write(command, objects, statement):
        if written:
            raise psycopg.OperationalError("the connection is gone")
        written.append(command)
        return 1
    written = []
    first = Changes(write)
    first("storage copy", "a -> b", "")
    with pytest.raises(HTTPException) as e:
        first("storage delete", "a", "")
    assert e.value.status_code == 503 and "stopped after: storage copy (a -> b)" in e.value.detail
    with pytest.raises(HTTPException) as e:
        Changes(write)("storage put", "x", "")
    assert "nothing was changed" in e.value.detail


def sign_in(client, email):
    client.cookies.clear()
    assert client.post("/api/v1/auth/dev-login", json={"email": email}).status_code == 200


def test_people_page(client):
    client.cookies.clear()
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/signin?next=/admin"
    sign_in(client, "writer@taraz.tech")
    assert client.get("/api/v1/hippo/people").status_code == 403          # only Hippo admins
    sign_in(client, "admin@taraz.tech")
    assert "Hippo" in client.get("/admin").text

    def find(d, email):
        return next(p for p in d["people"] if p["email"] == email)

    new = {"email": "New.Person@Partner.org", "name": "New Person", "access": "read",
           "roles": [{"role": "designer", "family": "USM"}]}
    d = client.post("/api/v1/hippo/people", json=new).json()
    p = find(d, "new.person@partner.org")
    assert p["access"] == "read" and p["roles"] == [{"role": "designer", "family": "USM"}] and p["active"]
    assert client.post("/api/v1/hippo/people", json=new).status_code == 409                     # already there
    assert client.post("/api/v1/hippo/people", json={**p, "roles": [{"role": "boss"}]}).status_code == 422
    assert client.post("/api/v1/hippo/people", json={**p, "access": "owner"}).status_code == 422

    d = client.post("/api/v1/hippo/people", json={**p, "name": "Renamed", "active": False, "access": None,
                                                   "roles": [{"role": "viewer"}]}).json()
    p = find(d, "new.person@partner.org")
    assert (p["name"], p["active"], p["access"], p["roles"]) == ("Renamed", False, None, [{"role": "viewer", "family": None}])
    assert client.post("/api/v1/auth/dev-login", json={"email": "new.person@partner.org"}).status_code == 403  # switched off

    sign_in(client, "admin@taraz.tech")
    me = find(client.get("/api/v1/hippo/people").json(), "admin@taraz.tech")
    assert client.post("/api/v1/hippo/people", json={**me, "access": "write"}).status_code == 409   # the last admin stays
    assert client.post("/api/v1/hippo/people", json={**me, "active": False}).status_code == 409
    assert "new.person@partner.org" in one("SELECT statement FROM hippo.change_log WHERE command = 'people' "
                                           "ORDER BY id DESC LIMIT 1")[0]


def test_big_results_cost_only_the_answer(client):
    """query reads row by row and stops at 500 rows or about 1 MB; run_sql reads to the end, so its count is every
    row, keeping 500. Neither holds the whole result in Hippo (connector.sql_rows)."""
    reader, writer = token(client, "reader@taraz.tech"), token(client, "writer@taraz.tech")
    r = tool(client, reader, "query", sql="SELECT g FROM generate_series(1, 2000000) g")["structuredContent"]
    assert len(r["rows"]) == 500 and r["rows"][-1] == [500] and r["truncated"]
    wide = tool(client, reader, "query", sql="SELECT repeat('x', 10000) FROM generate_series(1, 500)")["structuredContent"]
    assert wide["truncated"] and 90 <= len(wide["rows"]) <= 105                  # about 1 MB
    p = tool(client, writer, "run_sql", sql="SELECT g FROM generate_series(1, 600) g", reason="r", agent="Claude")
    p = p["structuredContent"]
    assert p["status"] == "SELECT 600" and len(p["rows"]) == 500 and p["truncated"] and p["saved"] is False
    assert tool(client, reader, "query", sql="SELECT 1 WHERE false")["structuredContent"]["rows"] == []
    assert "Transaction commands" in tool(client, reader, "query", sql="COMMIT")["content"][0]["text"]


def test_a_client_is_built_once_in_a_burst():
    """hippo.once: 12 first calls at once build one client; functools.cache alone let each build its own."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    from app.hippo import once
    built = []

    @once
    def make():
        built.append(1)
        time.sleep(0.05)
        return object()
    with ThreadPoolExecutor(12) as pool:
        got = set(map(id, pool.map(lambda _: make(), range(12))))
    assert len(built) == 1 and len(got) == 1
    make.cache_clear()
    make()
    assert len(built) == 2


def test_bodies_are_capped_before_they_are_read(client):
    """main.BodyLimit: 4 MiB, 16 MiB for MongoDB's API, before any sign-in (uploads: tests/test_storage.py)."""
    def post(path, mib):
        body = b"[" + b"{}," * ((mib << 20) // 3) + b"{}]"
        return client.post(path, content=body, headers={"Content-Type": "application/json"}).status_code
    assert post("/hippo/mcp", 5) == 413
    find = "/api/v1/mongo/databases/d/collections/c/find"
    assert post(find, 5) == 401 and post(find, 17) == 413                      # read, then refused for no sign-in
