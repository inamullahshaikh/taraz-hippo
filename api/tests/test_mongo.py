"""MongoDB through Hippo: sign-in, levels, Extended JSON, structure, the change log. Needs a MongoDB to test on:
  docker run -d --name ht-mongo -e MONGO_INITDB_ROOT_USERNAME=mongo -e MONGO_INITDB_ROOT_PASSWORD=x -p 27017:27017 mongo:8.0
  MONGO_URL=mongodb://mongo:x@localhost:27017/?authSource=admin DATABASE_URL=... pytest
"""
import os
import time

import psycopg
import pytest
from pymongo import MongoClient

from conftest import TEST_URL
from test_connector import sign_in_connector

pytestmark = pytest.mark.skipif(not os.environ.get("MONGO_URL"), reason="MONGO_URL: a MongoDB to test on")
DB = "/api/v1/mongo/databases/hippo_test"
THINGS = DB + "/collections/things"


@pytest.fixture(scope="module")
def api(client):
    MongoClient(os.environ["MONGO_URL"]).drop_database("hippo_test")
    tokens = {who: sign_in_connector(client, email)[0]["access_token"] for who, email in
              (("admin", "admin@taraz.tech"), ("writer", "writer@taraz.tech"), ("reader", "reader@taraz.tech"),
               ("guest", "guest@partner.org"))}

    def call(who, method, path, **kw):
        kw["headers"] = {"Authorization": f"Bearer {tokens[who]}", **kw.get("headers", {})}
        return client.request(method, path, **kw)
    yield call
    MongoClient(os.environ["MONGO_URL"]).drop_database("hippo_test")


def last_log():
    with psycopg.connect(TEST_URL) as c:
        return c.execute("SELECT who, command, objects, statement, reason, agent FROM hippo.change_log "
                         "ORDER BY id DESC LIMIT 1").fetchone()


def test_sign_in_and_levels(api, client):
    client.cookies.clear()
    assert client.get("/api/v1/mongo/databases").status_code == 401                    # nobody
    r = client.get("/api/v1/mongo/databases", headers={"Authorization": "Bearer forged"})
    assert r.status_code == 401 and "oauth-protected-resource/hippo/mcp" in r.headers["www-authenticate"]
    assert api("guest", "GET", "/api/v1/mongo/databases").status_code == 403           # no Hippo level
    assert api("reader", "GET", "/api/v1/mongo/databases").status_code == 200
    assert client.post("/api/v1/auth/dev-login", json={"email": "reader@taraz.tech"}).status_code == 200
    assert client.get("/api/v1/mongo/databases").status_code == 200                    # the session cookie works too
    client.cookies.clear()

    # only admins make structure
    for who in ("reader", "writer"):
        assert api(who, "POST", DB + "/collections", json={"name": "things"}).status_code == 403
    assert api("admin", "POST", DB + "/collections", json={"name": "things"}).status_code == 201
    assert last_log()[:3] == ("admin@taraz.tech", "mongo create collection", "hippo_test.things")
    assert api("admin", "POST", DB + "/collections", json={"name": "things"}).status_code == 409
    assert [c["name"] for c in api("reader", "GET", DB + "/collections").json()] == ["things"]
    assert "hippo_test" in [d["name"] for d in api("reader", "GET", "/api/v1/mongo/databases").json()]
    # MongoDB's own databases and system collections: not through these
    assert api("admin", "GET", "/api/v1/mongo/databases/admin/collections").status_code == 403
    assert api("admin", "POST", DB + "/collections", json={"name": "system.js"}).status_code == 403
    assert "admin" not in [d["name"] for d in api("admin", "GET", "/api/v1/mongo/databases").json()]


def test_documents(api):
    head = {"X-Hippo-Agent": "Flow", "X-Hippo-Reason": "first%20thing%20%C3%BC"}
    r = api("writer", "POST", THINGS + "/documents", headers=head,
            json={"code": "P1", "qty": 3, "made": {"$date": "2026-12-01T00:00:00Z"}})
    assert r.status_code == 201, r.text
    p1 = r.json()["inserted_id"]["$oid"]
    who, command, objects, statement, reason, agent = last_log()
    assert (who, command, objects, reason, agent) == ("writer@taraz.tech", "mongo insert 1", "hippo_test.things",
                                                      "first thing ü", "Flow")
    assert '"P1"' in statement
    ids = api("writer", "POST", THINGS + "/documents", json=[{"code": "P2", "qty": 5}, {"_id": "custom", "code": "P3", "qty": 0}]).json()
    assert ids["inserted_ids"][1] == "custom" and last_log()[5] == "API"                # agent defaults to API
    assert api("reader", "POST", THINGS + "/documents", json={"code": "X"}).status_code == 403
    assert api("writer", "POST", DB + "/collections/nothere/documents", json={"code": "X"}).status_code == 404
    assert api("writer", "POST", THINGS + "/documents", json={"_id": "custom"}).status_code == 409   # duplicate key
    assert api("writer", "POST", THINGS + "/documents", json=[1, 2]).status_code == 422

    # reading, with Extended JSON both ways
    d = api("reader", "GET", f"{THINGS}/documents/{p1}").json()
    assert d["made"] == {"$date": "2026-12-01T00:00:00Z"} and d["_id"] == {"$oid": p1}
    assert api("reader", "GET", THINGS + "/documents/custom").json()["code"] == "P3"
    assert api("reader", "GET", THINGS + "/documents/nope").status_code == 404
    r = api("reader", "GET", THINGS + "/documents", params={"filter": '{"qty": {"$gt": 1}}', "sort": '{"qty": -1}'}).json()
    assert [x["code"] for x in r["documents"]] == ["P2", "P1"] and r["more"] is False
    r = api("reader", "GET", THINGS + "/documents", params={"sort": '{"qty": 1}', "limit": 1}).json()
    assert [x["code"] for x in r["documents"]] == ["P3"] and r["more"] is True
    assert api("reader", "GET", THINGS + "/documents", params={"filter": "{nope"}).status_code == 422
    assert api("reader", "GET", THINGS + "/documents", params={"sort": '{"qty": 1.5}'}).status_code == 422
    r = api("reader", "POST", THINGS + "/find", json={"filter": {"_id": {"$oid": p1}}, "projection": {"code": 1}}).json()
    assert r["documents"] == [{"_id": {"$oid": p1}, "code": "P1"}]
    assert api("reader", "POST", THINGS + "/find", json={"filter": {"made": {"$gte": {"$date": "2026-01-01T00:00:00Z"}}}}).json()["documents"][0]["code"] == "P1"
    assert api("reader", "POST", THINGS + "/count", json={}).json() == {"count": 3}
    assert sorted(api("reader", "POST", THINGS + "/distinct", json={"key": "code"}).json()["values"]) == ["P1", "P2", "P3"]

    # changing one document
    assert api("writer", "PATCH", f"{THINGS}/documents/{p1}", json={"qty": 4}).json() == {"matched": 1, "modified": 1}
    api("writer", "PATCH", f"{THINGS}/documents/{p1}", json={"$inc": {"qty": 1}})
    assert api("reader", "GET", f"{THINGS}/documents/{p1}").json()["qty"] == 5
    assert last_log()[1] == "mongo update 1"
    assert api("writer", "PATCH", f"{THINGS}/documents/{p1}", json={"$set": {"a": 1}, "b": 2}).status_code == 422
    assert api("writer", "PATCH", THINGS + "/documents/nope", json={"a": 1}).status_code == 404
    assert api("writer", "PUT", THINGS + "/documents/custom", json={"_id": "other", "code": "P3"}).status_code == 422
    assert api("writer", "PUT", THINGS + "/documents/custom", json={"$set": {"code": "P3"}}).status_code == 422
    r = api("writer", "PUT", THINGS + "/documents/custom", json={"code": "P3", "qty": 7})
    assert r.status_code == 200 and r.json()["created"] is False and last_log()[1] == "mongo replace 1"
    assert api("writer", "PUT", THINGS + "/documents/new-one", json={"code": "P4", "qty": 1}).status_code == 404
    r = api("writer", "PUT", THINGS + "/documents/new-one", params={"upsert": "true"}, json={"code": "P4", "qty": 1})
    assert r.status_code == 201 and r.json() == {"_id": "new-one", "created": True}
    assert last_log()[1] == "mongo replace 1: there was none, so it was added"
    assert api("reader", "PUT", THINGS + "/documents/new-one", json={"code": "X"}).status_code == 403

    # many at once
    r = api("writer", "POST", THINGS + "/update", json={"filter": {"qty": {"$gte": 0}}, "update": {"$set": {"seen": True}},
                                                        "many": True}).json()
    assert r["modified"] == 4 and last_log()[1] == "mongo update many: 4 changed"
    assert api("writer", "POST", THINGS + "/update", json={"update": {"$set": {"x": 1}}}).status_code == 422   # filter is required
    r = api("writer", "POST", THINGS + "/update", json={"filter": {"code": "P9"}, "update": {"$set": {"qty": 9}}, "upsert": True}).json()
    assert r["upserted_id"]["$oid"]

    # aggregate: reading for everyone, writing ($out, $merge) and other databases for admins only
    pipe = [{"$match": {"qty": {"$gte": 0}}}, {"$group": {"_id": None, "total": {"$sum": "$qty"}}}]
    assert api("reader", "POST", THINGS + "/aggregate", json={"pipeline": pipe}).json()["documents"][0]["total"] == 27
    for bad in ([{"$out": "copy"}], [{"$merge": {"into": "copy"}}],
                [{"$lookup": {"from": {"db": "admin", "coll": "system.users"}, "as": "u", "pipeline": []}}],
                [{"$facet": {"a": [{"$out": "copy"}]}}],
                [{"$unionWith": {"coll": "things", "pipeline": [{"$merge": {"into": "copy"}}]}}]):
        assert api("writer", "POST", THINGS + "/aggregate", json={"pipeline": bad}).status_code == 403, bad
    assert api("reader", "POST", THINGS + "/aggregate", json={"pipeline": [{"$match": {}, "$limit": 1}]}).status_code == 422
    r = api("admin", "POST", THINGS + "/aggregate", json={"pipeline": [{"$match": {}}, {"$out": "copy"}]})
    assert r.status_code == 200 and last_log()[1] == "mongo aggregate $out"
    assert api("reader", "POST", DB + "/collections/copy/count", json={}).json() == {"count": 5}

    # deleting
    assert api("reader", "DELETE", f"{THINGS}/documents/{p1}").status_code == 403
    assert api("writer", "DELETE", f"{THINGS}/documents/{p1}").json() == {"deleted": 1}
    assert api("writer", "DELETE", f"{THINGS}/documents/{p1}").status_code == 404
    assert api("writer", "POST", THINGS + "/delete", json={"many": True}).status_code == 422        # filter is required
    assert api("writer", "POST", THINGS + "/delete", json={"filter": {}, "many": True}).json() == {"deleted": 4}
    assert last_log()[1] == "mongo delete many: 4 deleted"


def test_structure_and_commands(api):
    idx = THINGS + "/indexes"
    assert api("writer", "POST", idx, json={"keys": {"code": 1}}).status_code == 403
    r = api("admin", "POST", idx, json={"keys": {"code": 1}, "options": {"unique": True}})
    assert r.status_code == 201 and r.json() == {"created": "code_1"}
    assert {"_id_", "code_1"} <= {i["name"] for i in api("reader", "GET", idx).json()}
    api("writer", "POST", THINGS + "/documents", json={"code": "U"})
    assert api("writer", "POST", THINGS + "/documents", json={"code": "U"}).status_code == 409       # the unique index
    assert api("admin", "DELETE", idx + "/code_1").json() == {"dropped": "code_1"}
    assert api("admin", "DELETE", idx + "/code_1").status_code == 404

    assert api("writer", "PATCH", THINGS, json={"name": "items"}).status_code == 403
    assert api("admin", "PATCH", THINGS, json={"name": "copy"}).status_code == 409                    # taken
    assert api("admin", "PATCH", THINGS, json={"name": "items"}).json() == {"renamed": "hippo_test.items"}
    assert api("reader", "GET", THINGS + "/documents").status_code == 404
    assert last_log()[2] == "hippo_test.things -> hippo_test.items"

    # commands: admins, on any database; passwords never reach the log
    assert api("writer", "POST", DB + "/command", json={"dbStats": 1}).status_code == 403
    assert api("admin", "POST", DB + "/command", json={"dbStats": 1}).json()["db"] == "hippo_test"
    r = api("admin", "POST", DB + "/command", json={"createUser": "app1", "pwd": "s3cret-pass", "roles": ["read"]})
    assert r.status_code == 200, r.text
    statement = last_log()[3]
    assert "s3cret-pass" not in statement and '"***"' in statement
    assert api("admin", "POST", DB + "/command", json={"dropUser": "app1"}).status_code == 200
    assert api("admin", "POST", DB + "/command", json={"nonsense": 1}).status_code == 422
    assert api("admin", "POST", "/api/v1/mongo/databases/admin/command", json={"ping": 1}).json()["ok"] == 1

    assert api("writer", "DELETE", DB + "/collections/items").status_code == 403
    assert api("admin", "DELETE", DB + "/collections/items").json() == {"dropped": "hippo_test.items"}
    assert api("admin", "DELETE", DB).json() == {"dropped": "hippo_test"}
    assert last_log()[1:3] == ("mongo drop database", "hippo_test")


def test_ids_filters_and_the_log(api, client):
    from bson import DatetimeMS

    from app import mongo
    from app.settings import S
    assert api("admin", "POST", DB + "/collections", json={"name": "ids"}).status_code == 201
    ids = DB + "/collections/ids"
    api("writer", "POST", ids + "/documents", json=[
        {"_id": 42, "v": "int"}, {"_id": "42", "v": "str"}, {"_id": "0123456789abcdef01234567", "v": "hexstr"},
        {"_id": "docs/a.txt", "v": "slash"}, {"_id": {"$numberLong": "9007199254740993"}, "v": "long"}])

    def get(path, **params):
        return api("reader", "GET", ids + "/documents/" + path, params=params)
    # ids of every kind: auto (ObjectId or string), or say which
    assert get("42").json()["v"] == "str" and get("42", id_type="number").json()["v"] == "int"
    assert get("0123456789abcdef01234567").status_code == 404
    assert get("0123456789abcdef01234567", id_type="string").json()["v"] == "hexstr"
    assert get("docs/a.txt").json()["v"] == "slash"
    assert get('{"$numberLong": "9007199254740993"}', id_type="json").json()["v"] == "long"
    assert get("x", id_type="number").status_code == 422 and get("{bad", id_type="json").status_code == 422
    # PUT replaces; it adds only with upsert=true, so a mistyped id is a 404, never a second document
    r = api("writer", "PUT", ids + "/documents/42", params={"id_type": "number"}, json={"v": "int2"})
    assert r.status_code == 200 and r.json() == {"_id": 42, "created": False}
    assert api("writer", "PUT", ids + "/documents/43", params={"id_type": "number"}, json={"v": "x"}).status_code == 404
    assert api("writer", "DELETE", ids + "/documents/docs/a.txt").json() == {"deleted": 1}

    # $regex with other operators stays a query: the $nin must not be lost (it would delete what it excludes)
    regex = {"filter": {"v": {"$regex": "^int|^str", "$nin": ["str"]}}}
    assert api("reader", "POST", ids + "/count", json=regex).json() == {"count": 1}
    assert api("reader", "POST", ids + "/count", json={"filter": {"v": {"$regularExpression": {"pattern": "^hex", "options": ""}}}}).json() == {"count": 1}

    # a many-document update that fails part way is logged: what came before the failure stays changed
    r = api("admin", "POST", DB + "/collections", json={"name": "strict", "options": {"validator": {"qty": {"$lt": 10}}}})
    assert r.status_code == 201
    strict = DB + "/collections/strict"
    api("writer", "POST", strict + "/documents", json=[{"_id": 1, "qty": 1}, {"_id": 2, "qty": 2}, {"_id": 3, "qty": 9}])
    r = api("writer", "POST", strict + "/update", json={"filter": {}, "update": {"$inc": {"qty": 5}}, "many": True})
    assert r.status_code == 422
    assert [d["qty"] for d in api("reader", "POST", strict + "/find", json={"sort": {"_id": 1}}).json()["documents"]] == [6, 7, 9]
    command = last_log()[1]
    assert command.startswith("mongo update many failed (") and command.endswith("part of it may have happened")

    # what can't be stored fails before anything is, not after the first documents went in
    assert api("writer", "POST", strict + "/documents", json=[{"_id": 5, "qty": 1}, {"_id": 6, "qty": 2 ** 64}]).status_code == 422
    assert api("reader", "POST", strict + "/count", json={"filter": {"_id": 5}}).json() == {"count": 0}
    assert api("writer", "POST", strict + "/documents", json={"x": {"$numberDecimal": "abc"}}).status_code == 422
    assert api("reader", "POST", strict + "/find", json={"sort": {"$oid": "5f0000000000000000000000"}}).status_code == 422
    assert api("writer", "PATCH", strict + "/documents/1", params={"id_type": "number"}, json={}).status_code == 422

    # a NUL in a header can't keep a change out of the log; the Books note goes in with it
    r = api("writer", "POST", strict + "/documents", json={"_id": 4, "qty": 0},
            headers={"X-Hippo-Reason": "oops%00", "X-Hippo-Agent": "Fl%00ow", "X-Hippo-Books-Note": "Books/Plans.md"})
    assert r.status_code == 201
    with psycopg.connect(TEST_URL) as c:
        assert c.execute("SELECT reason, agent, books_note FROM hippo.change_log ORDER BY id DESC LIMIT 1").fetchone() == (
            "oops", "Flow", "Books/Plans.md")

    # a date outside years 1-9999 (another tool's mistake) leaves the collection readable, and goes back in as it was
    MongoClient(os.environ["MONGO_URL"]).hippo_test.strict.insert_one({"_id": 7, "qty": 1, "when": DatetimeMS(253402387200000)})
    r = api("reader", "GET", strict + "/documents/7", params={"id_type": "number"})
    assert r.status_code == 200 and r.json()["when"] == {"$date": {"$numberLong": "253402387200000"}}
    assert api("writer", "PUT", strict + "/documents/7", params={"id_type": "number"}, json={"qty": 2, "when": r.json()["when"]}).status_code == 200
    assert api("reader", "POST", strict + "/find", json={}).status_code == 200

    # nothing changes while the log can't be written
    url = S.HIPPO_WRITE_URL
    try:
        S.HIPPO_WRITE_URL = ""
        assert api("writer", "POST", strict + "/documents", json={"_id": 8, "qty": 1}).status_code == 503
    finally:
        S.HIPPO_WRITE_URL = url
    assert api("reader", "POST", strict + "/count", json={"filter": {"_id": 8}}).json() == {"count": 0}

    # the session cookie writes too; a switched-off person's token stops working at once
    client.cookies.clear()
    assert client.post("/api/v1/auth/dev-login", json={"email": "writer@taraz.tech"}).status_code == 200
    assert client.post(strict + "/documents", json={"_id": 9, "qty": 1}).status_code == 201
    client.cookies.clear()
    assert last_log()[:2] == ("writer@taraz.tech", "mongo insert 1")
    with psycopg.connect(TEST_URL, autocommit=True) as c:
        c.execute("UPDATE hippo.users SET active = false WHERE email = 'reader@taraz.tech'")
        try:
            assert api("reader", "GET", "/api/v1/mongo/databases").status_code == 401
        finally:
            c.execute("UPDATE hippo.users SET active = true WHERE email = 'reader@taraz.tech'")

    # admins' reading commands are not changes; a page stops at about MAX_BYTES of JSON
    with psycopg.connect(TEST_URL) as c:
        before = c.execute("SELECT count(*) FROM hippo.change_log").fetchone()
        api("admin", "POST", DB + "/command", json={"ping": 1})
        assert c.execute("SELECT count(*) FROM hippo.change_log").fetchone() == before
    saved, mongo.MAX_BYTES = mongo.MAX_BYTES, 50          # documents here are 20 characters of JSON each
    try:
        r = api("reader", "POST", strict + "/find", json={"sort": {"_id": 1}}).json()
        assert len(r["documents"]) == 3 and r["more"] is True
    finally:
        mongo.MAX_BYTES = saved


def test_other_tools_data_and_system_collections(api):
    import base64

    import bson
    from bson.binary import Binary
    from bson.raw_bson import RawBSONDocument
    raw = MongoClient(os.environ["MONGO_URL"]).hippo_test.ids
    ids = DB + "/collections/ids"
    # an older driver's UUID (binary subtype 3) is shown as it is, found by that value, and written back unchanged
    raw.insert_one({"_id": "u3", "u": Binary(bytes(range(16)), 3)})
    shown = api("reader", "GET", ids + "/documents/u3").json()["u"]
    assert shown == {"$binary": {"base64": base64.b64encode(bytes(range(16))).decode(), "subType": "03"}}
    assert api("reader", "POST", ids + "/count", json={"filter": {"u": shown}}).json() == {"count": 1}
    assert api("writer", "PUT", ids + "/documents/u3", json={"u": shown}).status_code == 200
    assert raw.find_one({"_id": "u3"})["u"].subtype == 3
    # a string with bad UTF-8 shows U+FFFD; its document stays readable
    raw.insert_one(RawBSONDocument(bson.encode({"_id": "utf", "name": "MA_KER"}).replace(b"MA_KER", b"MA\xffKER")))
    assert api("reader", "GET", ids + "/documents/utf").json()["name"] == "MA�KER"
    # a legacy regex is a regex, also inside $in
    assert api("reader", "POST", ids + "/count", json={"filter": {"v": {"$in": [{"$regex": "^hex"}]}}}).json() == {"count": 1}
    # system collections can't be read through a pipeline either (system.profile holds other people's commands)
    for bad in ([{"$unionWith": "system.profile"}], [{"$unionWith": {"coll": "system.profile", "pipeline": []}}],
                [{"$lookup": {"from": "system.profile", "pipeline": [], "as": "p"}}]):
        assert api("reader", "POST", ids + "/aggregate", json={"pipeline": bad}).status_code == 403, bad


def test_the_log_row_comes_first(api):
    """The change's row is in hippo.change_log before MongoDB starts on it: a lost connection or a redeploy in the
    middle can't leave the change out. What it did follows in a second row."""
    import threading
    assert api("admin", "POST", DB + "/collections", json={"name": "slow"}).status_code == 201
    slow = DB + "/collections/slow"
    api("writer", "POST", slow + "/documents", json=[{"_id": i, "qty": 1} for i in range(3)])
    update = {"filter": {"$where": "sleep(400) || true"}, "update": {"$inc": {"qty": 1}}, "many": True}
    t = threading.Thread(target=api, args=("writer", "POST", slow + "/update"), kwargs={"json": update})
    t.start()
    time.sleep(0.7)                                   # MongoDB is still at it: 3 documents x 400 ms
    assert t.is_alive() and last_log()[1] == "mongo update many"
    t.join()
    with psycopg.connect(TEST_URL) as c:             # the second row names the first
        (_, outcome, says), (tried, command, _) = c.execute(
            "SELECT id, command, statement FROM hippo.change_log ORDER BY id DESC LIMIT 2").fetchall()
    assert (command, outcome, says) == ("mongo update many", "mongo update many: 3 changed", f"outcome of change_log #{tried}")


def test_the_connector_tool(api, client):
    """The Hippo connector's mongo tool: the same calls, levels and change log; changes name their agent."""
    from test_hippo import rpc, token
    admin, writer, reader = (token(client, f"{who}@taraz.tech") for who in ("admin", "writer", "reader"))

    def mongo(tok, **args):
        r = rpc(client, tok, "tools/call", {"name": "mongo", "arguments": args})
        return (False, r["structuredContent"]) if not r.get("isError") else (True, r["content"][0]["text"])

    at = {"db": "hippo_tools", "collection": "notes"}
    assert mongo(admin, action="create_collection", db="hippo_tools", name="notes", agent="Claude")[0] is False
    assert mongo(reader, action="insert", document={"_id": 1}, agent="Claude", **at)[0] is True        # read level
    err, text = mongo(writer, action="insert", document={"_id": 1}, **at)                              # no agent
    assert err and "agent" in text
    err, out = mongo(writer, action="insert", document={"_id": 1, "t": "x", "at": {"$date": "2026-12-02T00:00:00Z"}},
                     agent="Flow", reason="first note", **at)
    assert not err and out == {"inserted_id": 1}
    assert last_log()[1:] == ("mongo insert 1", "hippo_tools.notes", last_log()[3], "first note", "Flow")
    assert mongo(reader, action="find", filter={"t": "x"}, **at)[1]["documents"] == [
        {"_id": 1, "t": "x", "at": {"$date": "2026-12-02T00:00:00Z"}}]
    assert mongo(reader, action="get", id=1, **at)[1]["t"] == "x"
    assert mongo(reader, action="count", **at)[1] == {"count": 1}
    assert mongo(writer, action="update", filter={"_id": 1}, update={"t": "y"}, agent="Flow", **at)[1]["modified"] == 1
    assert mongo(writer, action="replace", id=1, document={"t": "z"}, agent="Flow", **at)[1] == {"_id": 1, "created": False}
    err, text = mongo(writer, action="aggregate", pipeline=[{"$out": "copy"}], agent="Flow", **at)
    assert err and "admins only" in text
    assert mongo(reader, action="aggregate", pipeline=[{"$group": {"_id": "$t"}}], **at)[1]["documents"] == [{"_id": "z"}]
    assert mongo(writer, action="drop_collection", agent="Flow", **at)[0] is True                      # admins
    assert mongo(reader, action="nope", **at)[0] is True
    err, text = mongo(reader, action="find", db="admin", collection="system.users")
    assert err and "MongoDB's own" in text
    assert mongo(writer, action="delete", filter={}, many=True, agent="Flow", **at)[1] == {"deleted": 1}
    # a list comes as an object (MCP clients refuse anything else)
    assert "hippo_tools" in [d["name"] for d in mongo(reader, action="databases")[1]["result"]]
    # a partly done insert says how many went in, so a retry can leave them out
    mongo(admin, action="create_collection", db="hippo_tools", name="ints",
          options={"validator": {"n": {"$type": "int"}}}, agent="Claude")
    err, text = mongo(writer, action="insert", document=[{"n": 1}, {"n": 2}, {"n": "three"}, {"n": 4}], agent="Flow",
                      db="hippo_tools", collection="ints")
    assert err and "2 went in before it stopped" in text
    # a tool's page stops near TOOL_BYTES (a model takes far less than a REST client)
    from app import mongo as m
    saved, m.TOOL_BYTES = m.TOOL_BYTES, 10
    try:
        r = mongo(reader, action="find", db="hippo_tools", collection="ints")[1]
        assert len(r["documents"]) == 1 and r["more"] is True
    finally:
        m.TOOL_BYTES = saved
    assert mongo(admin, action="drop_database", db="hippo_tools", agent="Claude")[1] == {"dropped": "hippo_tools"}


def test_not_set_up_or_unreachable(api):
    from app import mongo
    from app.settings import S
    url = S.MONGO_URL
    try:
        S.MONGO_URL = ""
        mongo.client.cache_clear()
        assert api("reader", "GET", "/api/v1/mongo/databases").status_code == 503
        S.MONGO_URL = "mongodb://nobody:secret-pw@127.0.0.1:1/?authSource=admin"
        mongo.client.cache_clear()
        with psycopg.connect(TEST_URL) as c:
            before = c.execute("SELECT count(*) FROM hippo.change_log").fetchone()
        for who, method, path, body in (("reader", "GET", "/api/v1/mongo/databases", None),
                                        ("admin", "POST", DB + "/command", {"ping": 1}),
                                        ("admin", "DELETE", DB, None)):
            started = time.time()
            r = api(who, method, path, json=body)
            assert r.status_code == 503 and r.json() == {"detail": "MongoDB is not reachable"}, (path, r.text)
            assert time.time() - started < 15, path   # a MongoDB outage must not hold Hippo's workers for long
        with psycopg.connect(TEST_URL) as c:          # nothing was tried, so nothing is logged as failed
            assert c.execute("SELECT count(*) FROM hippo.change_log").fetchone() == before
    finally:
        S.MONGO_URL = url
        mongo.client.cache_clear()


def test_an_app_token(api, client, monkeypatch):
    """An app's own token (connector.APPS, token exchange) reaches only the app's databases, as admin there for a
    person who may change Hippo (only reads for a reader), never with what reaches past them, and its changes name
    the app."""
    from test_connector import app_token
    raw = MongoClient(os.environ["MONGO_URL"])
    raw.drop_database("hippo_app")
    raw.hippo_test.marker.insert_one({})                                              # another database is there
    app_db = "/api/v1/mongo/databases/hippo_app"
    inv = app_db + "/collections/invoices"
    try:
        assert api("admin", "POST", app_db + "/collections", json={"name": "invoices"}).status_code == 201   # by an admin
        t2 = {"Authorization": f"Bearer {app_token(client, monkeypatch, 'admin@taraz.tech')}"}
        r = client.post(inv + "/documents", json={"_id": "F1", "total": 5}, headers={**t2, "X-Hippo-Agent": "Claude"})
        assert r.status_code == 201 and last_log()[:3] == ("admin@taraz.tech", "mongo insert 1", "hippo_app.invoices")
        assert last_log()[5] == "Test app: Claude"                                    # it can't pose as another agent
        assert client.patch(inv + "/documents/F1", json={"total": 6}, headers=t2).json() == {"matched": 1, "modified": 1}
        assert last_log()[5] == "Test app"
        assert client.post(inv + "/find", json={}, headers=t2).json()["documents"] == [{"_id": "F1", "total": 6}]
        assert [d["name"] for d in client.get("/api/v1/mongo/databases", headers=t2).json()] == ["hippo_app"]
        # a writer's app makes, indexes and drops its own collections
        tw = {"Authorization": f"Bearer {app_token(client, monkeypatch, 'writer@taraz.tech')}"}
        assert client.post(app_db + "/collections", json={"name": "more"}, headers=tw).status_code == 201
        assert last_log()[:3] == ("writer@taraz.tech", "mongo create collection", "hippo_app.more")
        assert client.post(app_db + "/collections/more/indexes", json={"keys": {"n": 1}}, headers=tw).status_code == 201
        assert client.post(app_db + "/collections", headers=tw,
                           json={"name": "v", "options": {"viewOn": "more", "pipeline": []}}).status_code == 201
        assert client.delete(app_db + "/collections/more", headers=tw).status_code == 200
        tr = {"Authorization": f"Bearer {app_token(client, monkeypatch, 'reader@taraz.tech')}"}
        assert client.post(app_db + "/collections", json={"name": "x"}, headers=tr).status_code == 403   # a reader's
        # other databases, and what reaches past the app's own: commands, $out/$merge, views on other data
        for method, path, body in (("GET", DB + "/collections", None), ("POST", THINGS + "/documents", {"x": 1}),
                                   ("POST", DB + "/collections", {"name": "more"}),
                                   ("POST", app_db + "/command", {"ping": 1}),
                                   ("POST", app_db + "/command", {"createUser": "u", "pwd": "p", "roles": ["root"]}),
                                   ("POST", inv + "/aggregate", {"pipeline": [{"$out": "copy"}]}),
                                   ("POST", inv + "/aggregate", {"pipeline": [{"$merge": {"into": {"db": "hippo_test", "coll": "x"}}}]}),
                                   ("POST", app_db + "/collections", {"name": "p", "options": {"viewOn": "system.profile"}}),
                                   ("POST", app_db + "/collections", {"name": "l", "options": {"viewOn": "invoices", "pipeline": [
                                       {"$lookup": {"from": {"db": "hippo_test", "coll": "marker"}, "as": "m", "pipeline": []}}]}})):
            for t in (t2, tw):
                assert client.request(method, path, json=body, headers=t).status_code == 403, (path, body)
        # options can't rename what is made past the system.* check
        assert client.post(app_db + "/collections", json={"name": "c", "options": {"create": "system.js"}},
                           headers=tw).json() == {"created": "hippo_app.c"}
        assert "system.js" not in raw.hippo_app.list_collection_names()
    finally:
        raw.drop_database("hippo_app")
