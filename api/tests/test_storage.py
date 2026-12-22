"""The object store through Hippo, against a local S3 server (moto): levels, files in and out, links, the change log.
Needs moto[server] (pip install "moto[server]"); without it these tests are skipped."""
import httpx
import psycopg
import pytest

from conftest import TEST_URL
from test_connector import sign_in_connector

ThreadedMotoServer = pytest.importorskip("moto.server").ThreadedMotoServer
OBJ = "/api/v1/storage/objects/"


@pytest.fixture(scope="module")
def api(client):
    from app import storage
    from app.settings import S
    tokens = {who: sign_in_connector(client, email)[0]["access_token"] for who, email in
              (("admin", "admin@taraz.tech"), ("writer", "writer@taraz.tech"), ("reader", "reader@taraz.tech"),
               ("guest", "guest@partner.org"))}

    def call(who, method, path, **kw):
        kw["headers"] = {"Authorization": f"Bearer {tokens[who]}", **kw.get("headers", {})}
        return client.request(method, path, **kw)

    names = ("S3_ENDPOINT", "S3_BUCKET", "S3_KEY_ID", "S3_SECRET", "S3_REGION", "S3_URL_STYLE")
    saved = {n: getattr(S, n) for n in names}
    storage.s3.cache_clear()
    assert call("reader", "GET", "/api/v1/storage/objects").status_code == 503              # not set up yet
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=5123, verbose=False)
    server.start()
    for n, v in zip(names, ("http://127.0.0.1:5123", "hippo-test", "test", "test", "us-east-1", "path")):
        setattr(S, n, v)
    storage.s3.cache_clear()
    storage.s3().create_bucket(Bucket="hippo-test")
    yield call
    server.stop()
    for n, v in saved.items():
        setattr(S, n, v)
    storage.s3.cache_clear()


def last_log():
    with psycopg.connect(TEST_URL) as c:
        return c.execute("SELECT who, command, objects, statement, agent FROM hippo.change_log ORDER BY id DESC LIMIT 1").fetchone()


def test_files(api, client):
    client.cookies.clear()
    assert client.get("/api/v1/storage/objects").status_code == 401
    assert api("guest", "GET", "/api/v1/storage/objects").status_code == 403
    assert api("reader", "GET", "/api/v1/storage/objects").json() == {"objects": [], "folders": [], "next": None}

    # upload: write; the body is the file
    assert api("reader", "PUT", OBJ + "docs/a.txt", content=b"x").status_code == 403
    r = api("writer", "PUT", OBJ + "docs/a%20file.txt", content=b"hello", headers={"Content-Type": "text/plain",
                                                                                     "X-Hippo-Agent": "Flow"})
    assert r.status_code == 201 and r.json() == {"key": "docs/a file.txt", "size": 5, "content_type": "text/plain",
                                                 "replaced": False}
    assert last_log() == ("writer@taraz.tech", "storage put", "docs/a file.txt", "5 bytes, text/plain", "Flow")
    assert api("writer", "PUT", OBJ, content=b"x").status_code == 422                       # no key
    assert api("writer", "PUT", OBJ + "a%00b.txt", content=b"x").status_code == 422         # a NUL in the key
    # the bucket keeps no old versions: a replaced file is logged as replaced, with what it was
    r = api("writer", "PUT", OBJ + "docs/a%20file.txt", content=b"hello", headers={"Content-Type": "text/plain"})
    assert r.status_code == 200 and r.json()["replaced"] is True
    assert last_log()[1] == "storage replace" and "replaced 5 bytes, ETag" in last_log()[3]

    # download: always an attachment, never a page on Hippo's address
    r = api("reader", "GET", OBJ + "docs/a%20file.txt")
    assert r.content == b"hello" and r.headers["content-type"].startswith("text/plain")
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''a%20file.txt"
    assert r.headers["x-content-type-options"] == "nosniff" and "sandbox" in r.headers["content-security-policy"]
    api("writer", "PUT", OBJ + "evil.html", content=b"<script>alert(1)</script>", headers={"Content-Type": "text/html"})
    r = api("reader", "GET", OBJ + "evil.html")
    assert r.headers["content-disposition"].startswith("attachment") and "sandbox" in r.headers["content-security-policy"]
    r = api("reader", "HEAD", OBJ + "docs/a%20file.txt")
    assert r.status_code == 200 and r.headers["content-length"] == "5" and r.headers["etag"]
    assert api("reader", "GET", OBJ + "nope.txt").status_code == 404
    assert api("reader", "HEAD", OBJ + "nope.txt").status_code == 404

    # listing: flat, or a folder at a time
    assert [o["key"] for o in api("reader", "GET", "/api/v1/storage/objects", params={"prefix": "docs/"}).json()["objects"]] == ["docs/a file.txt"]
    r = api("reader", "GET", "/api/v1/storage/objects", params={"delimiter": "/"}).json()
    assert r["folders"] == ["docs/"] and [o["key"] for o in r["objects"]] == ["evil.html"]
    r = api("reader", "GET", "/api/v1/storage/objects", params={"limit": 1}).json()
    assert len(r["objects"]) == 1 and r["next"]
    assert len(api("reader", "GET", "/api/v1/storage/objects", params={"limit": 1, "token": r["next"]}).json()["objects"]) == 1

    # copy and move
    assert api("reader", "POST", "/api/v1/storage/copy", json={"source": "docs/a file.txt", "target": "b.txt"}).status_code == 403
    assert api("writer", "POST", "/api/v1/storage/copy", json={"source": "docs/a file.txt", "target": "docs/b.txt"}).json() == {"copied": "docs/b.txt", "replaced": False}
    assert api("writer", "POST", "/api/v1/storage/copy", json={"source": "docs/b.txt", "target": "archive/b.txt", "move": True}).json() == {"moved": "archive/b.txt", "replaced": False}
    assert api("reader", "GET", OBJ + "docs/b.txt").status_code == 404 and api("reader", "GET", OBJ + "archive/b.txt").content == b"hello"
    assert last_log()[1:3] == ("storage delete", "docs/b.txt")
    assert api("writer", "POST", "/api/v1/storage/copy", json={"source": "evil.html", "target": "evil.html"}).status_code == 422
    assert api("writer", "POST", "/api/v1/storage/copy", json={"source": "nope", "target": "x"}).status_code == 404

    # delete one, some, or a whole folder (admins)
    assert api("reader", "DELETE", OBJ + "evil.html").status_code == 403
    assert api("writer", "DELETE", OBJ + "evil.html").json() == {"deleted": "evil.html"}
    assert api("writer", "DELETE", OBJ + "evil.html").status_code == 404
    for k in ("tmp/1", "tmp/2", "tmp/3"):
        api("writer", "PUT", OBJ + k, content=k.encode())
    assert api("writer", "POST", "/api/v1/storage/delete", json={"keys": ["tmp/1", "tmp/2"]}).json() == {"deleted": 2, "failed": []}
    assert last_log()[1:4] == ("storage delete 2", "2 keys", "tmp/1\ntmp/2")                # every key, never cut
    assert api("writer", "POST", "/api/v1/storage/delete", json={"prefix": "archive/"}).status_code == 403
    assert api("writer", "POST", "/api/v1/storage/delete", json={}).status_code == 422
    assert api("admin", "POST", "/api/v1/storage/delete", json={"prefix": "archive/"}).json() == {"deleted": 1, "failed": []}
    assert last_log()[1:3] == ("storage delete 1", "archive/")


def test_links_cors_and_big_files(api):
    # download links for read; upload links for write; both straight to the bucket
    api("writer", "PUT", OBJ + "linked.txt", content=b"via link", headers={"Content-Type": "text/html"})
    r = api("reader", "POST", "/api/v1/storage/presign", json={"key": "linked.txt", "expires": 600})
    assert r.status_code == 200
    got = httpx.get(r.json()["url"])
    assert got.content == b"via link" and got.headers["content-disposition"].startswith("attachment")   # never a page
    assert api("reader", "POST", "/api/v1/storage/presign", json={"key": "nope.txt"}).status_code == 404
    assert api("reader", "POST", "/api/v1/storage/presign", json={"key": "up.txt", "method": "PUT"}).status_code == 403
    # links outlive switching someone off, so they are short: a day to download, an hour to upload
    assert api("reader", "POST", "/api/v1/storage/presign", json={"key": "linked.txt", "expires": 86401}).status_code == 422
    assert api("writer", "POST", "/api/v1/storage/presign", json={"key": "up.txt", "method": "PUT", "expires": 3601}).status_code == 422
    r = api("writer", "POST", "/api/v1/storage/presign", json={"key": "up.txt", "method": "PUT", "content_type": "text/plain"}).json()
    assert r["headers"] == {"Content-Type": "text/plain"}
    assert httpx.put(r["url"], content=b"uploaded", headers=r["headers"]).status_code == 200
    assert api("reader", "GET", OBJ + "up.txt").content == b"uploaded"
    assert last_log()[1:3] == ("storage upload link", "up.txt")

    # CORS: admins set it
    assert api("reader", "GET", "/api/v1/storage/cors").json() == {"rules": []}
    rules = [{"AllowedOrigins": ["https://example.com"], "AllowedMethods": ["GET", "PUT"], "AllowedHeaders": ["*"], "MaxAgeSeconds": 600}]
    assert api("writer", "PUT", "/api/v1/storage/cors", json={"rules": rules}).status_code == 403
    assert api("admin", "PUT", "/api/v1/storage/cors", json={"rules": rules}).status_code == 200
    assert api("reader", "GET", "/api/v1/storage/cors").json()["rules"][0]["AllowedOrigins"] == ["https://example.com"]
    assert api("admin", "PUT", "/api/v1/storage/cors", json={"rules": []}).json() == {"rules": []}
    assert api("reader", "GET", "/api/v1/storage/cors").json() == {"rules": []}

    # past 16 MB the upload spools to disk and goes up as one streamed PUT (storage.UPLOAD)
    big = bytes(range(256)) * (17 * 4096)
    r = api("writer", "PUT", OBJ + "big.bin", content=big)
    assert r.status_code == 201 and r.json()["size"] == len(big)
    assert api("reader", "GET", OBJ + "big.bin").content == big

    # past MAX_UPLOAD: 413 and nothing stored (big files go through links)
    import asyncio

    from app import storage
    from app.settings import S
    saved, storage.MAX_UPLOAD = storage.MAX_UPLOAD, 10
    try:
        assert api("writer", "PUT", OBJ + "too-big.bin", content=b"x" * 11).status_code == 413
    finally:
        storage.MAX_UPLOAD = saved
    assert api("reader", "HEAD", OBJ + "too-big.bin").status_code == 404
    # too many uploads arriving at once: 503 before reading anything
    saved, storage.RECEIVING = storage.RECEIVING, asyncio.Semaphore(0)
    try:
        assert api("writer", "PUT", OBJ + "later.txt", content=b"x").status_code == 503
    finally:
        storage.RECEIVING = saved

    # a download takes a slot only while it reads from the bucket: a slow or stalled reader holds none
    async def read_slowly():
        slots = storage.router.route_class.slots
        it = (await storage.download("big.bin", me={"level": "read"})).body_iterator
        first, held = await it.__anext__(), slots._value
        return first + b"".join([c async for c in it]), held
    got, free_between_chunks = asyncio.run(read_slowly())
    assert got == big and free_between_chunks == 8

    # nothing changes while the log can't be written
    url = S.HIPPO_WRITE_URL
    try:
        S.HIPPO_WRITE_URL = ""
        assert api("writer", "PUT", OBJ + "unlogged.txt", content=b"x").status_code == 503
        assert api("writer", "DELETE", OBJ + "big.bin").status_code == 503
    finally:
        S.HIPPO_WRITE_URL = url
    assert api("reader", "HEAD", OBJ + "unlogged.txt").status_code == 404 and api("reader", "HEAD", OBJ + "big.bin").status_code == 200


def test_the_connector_tool(api, client):
    """The Hippo connector's storage tool: the same calls, levels and change log; changes name their agent."""
    from test_hippo import rpc, token
    admin, writer, reader = (token(client, f"{who}@taraz.tech") for who in ("admin", "writer", "reader"))

    def storage(tok, **args):
        r = rpc(client, tok, "tools/call", {"name": "storage", "arguments": args})
        return (False, r["structuredContent"]) if not r.get("isError") else (True, r["content"][0]["text"])

    assert storage(reader, action="write", key="tool/a.txt", text="hello", agent="Flow")[0] is True    # read level
    err, text = storage(writer, action="write", key="tool/a.txt", text="hello")                         # no agent
    assert err and "agent" in text
    err, out = storage(writer, action="write", key="tool/a.txt", text="hello", agent="Flow", reason="a note")
    assert not err and out == {"key": "tool/a.txt", "size": 5, "content_type": "text/plain", "replaced": False}
    assert last_log() == ("writer@taraz.tech", "storage put", "tool/a.txt", "5 bytes, text/plain", "Flow")
    assert storage(reader, action="read", key="tool/a.txt")[1]["text"] == "hello"
    assert storage(writer, action="write", key="tool/b.bin", base64="AAEC/w==", agent="Flow")[1]["size"] == 4
    assert storage(reader, action="read", key="tool/b.bin")[1]["base64"] == "AAEC/w=="
    assert storage(reader, action="info", key="tool/a.txt")[1]["size"] == 5
    assert [o["key"] for o in storage(reader, action="list", prefix="tool/")[1]["objects"]] == ["tool/a.txt", "tool/b.bin"]
    assert storage(reader, action="read", key="big.bin")[0] is True                                    # over 1 MB: a link
    err, out = storage(reader, action="link", key="tool/a.txt")
    assert not err and httpx.get(out["url"]).content == b"hello"
    assert storage(reader, action="link", key="tool/up.txt", method="PUT", agent="Flow")[0] is True    # read level
    assert storage(writer, action="link", key="tool/up.txt", method="PUT")[0] is True                   # no agent
    err, out = storage(writer, action="link", key="tool/up.txt", method="PUT", agent="Flow")
    assert not err and out["headers"] == {"Content-Type": "text/plain"}
    assert storage(writer, action="copy", source="tool/a.txt", target="tool/c.txt", agent="Flow")[1] == {
        "copied": "tool/c.txt", "replaced": False}
    assert storage(writer, action="delete", key="tool/c.txt", agent="Flow")[1] == {"deleted": "tool/c.txt"}
    assert storage(writer, action="delete", prefix="tool/", agent="Flow")[0] is True                   # a folder: admins
    err, text = storage(admin, action="delete", key="tool/a.txt", prefix="tool/", agent="Claude")      # which one?
    assert err and "one of key, keys or prefix" in text and storage(reader, action="info", key="tool/b.bin")[0] is False
    assert storage(admin, action="delete", prefix="tool/", agent="Claude")[1] == {"deleted": 2, "failed": []}
    assert storage(reader, action="cors")[1] == {"rules": []}
    assert storage(writer, action="cors", rules=[], agent="Flow")[0] is True                           # admins
    assert storage(admin, action="cors", rules=[], agent="Claude")[1] == {"rules": []}
    assert storage(reader, action="nope")[0] is True


def test_an_app_token(api, client, monkeypatch):
    """An app's own token (connector.APPS, token exchange) reaches only the keys under the app's prefix, with no
    empty, "." or ".." part, as admin there for a person who may change Hippo, but never the bucket's settings."""
    from test_connector import app_token
    t2 = {"Authorization": f"Bearer {app_token(client, monkeypatch, 'writer@taraz.tech')}"}

    def call(method, path, **kw):
        return client.request(method, path, headers={**t2, **kw.pop("headers", {})}, **kw)
    r = call("PUT", OBJ + "test-app/2026/a.txt", content=b"fatura", headers={"Content-Type": "text/plain"})
    assert r.status_code == 201
    assert last_log() == ("writer@taraz.tech", "storage put", "test-app/2026/a.txt", "6 bytes, text/plain", "Test app")
    assert call("GET", OBJ + "test-app/2026/a.txt").content == b"fatura"
    listed = call("GET", "/api/v1/storage/objects", params={"prefix": "test-app/"}).json()["objects"]
    assert [o["key"] for o in listed] == ["test-app/2026/a.txt"]
    assert call("POST", "/api/v1/storage/copy", json={"source": "test-app/2026/a.txt", "target": "test-app/b.txt"}).status_code == 200
    assert call("POST", "/api/v1/storage/presign", json={"key": "test-app/b.txt"}).status_code == 200
    assert call("POST", "/api/v1/storage/delete", json={"keys": ["test-app/b.txt"]}).json() == {"deleted": 1, "failed": []}

    for method, path, kw in (
            ("PUT", OBJ + "linked2.txt", {"content": b"x"}),                        # outside the prefix
            ("PUT", OBJ + "test-app/%2E%2E/x.txt", {"content": b"x"}),             # a ".." part
            ("PUT", OBJ + "test-app/%2E/x.txt", {"content": b"x"}),
            ("PUT", OBJ + "test-app//x.txt", {"content": b"x"}),                    # an empty part
            ("GET", OBJ + "linked.txt", {}), ("HEAD", OBJ + "linked.txt", {}), ("DELETE", OBJ + "linked.txt", {}),
            ("GET", "/api/v1/storage/objects", {}),                                # a listing without the prefix
            ("GET", "/api/v1/storage/objects", {"params": {"prefix": "test-app"}}),
            ("POST", "/api/v1/storage/copy", {"json": {"source": "linked.txt", "target": "test-app/l.txt"}}),
            ("POST", "/api/v1/storage/copy", {"json": {"source": "test-app/2026/a.txt", "target": "test-app/../x"}}),
            ("POST", "/api/v1/storage/presign", {"json": {"key": "linked.txt"}}),
            ("POST", "/api/v1/storage/presign", {"json": {"key": "test-app/../linked.txt", "method": "PUT"}}),
            ("POST", "/api/v1/storage/delete", {"json": {"keys": ["test-app/2026/a.txt", "linked.txt"]}}),
            ("POST", "/api/v1/storage/delete", {"json": {"prefix": "test-ap"}}),     # a folder outside the prefix
            ("POST", "/api/v1/storage/delete", {"json": {"prefix": "test-app/../"}}),
            ("GET", "/api/v1/storage/cors", {}),                                    # the bucket's own settings
            ("PUT", "/api/v1/storage/cors", {"json": {"rules": []}})):               # admins
        assert call(method, path, **kw).status_code == 403, (method, path)
    assert api("reader", "HEAD", OBJ + "linked.txt").status_code == 200              # nothing outside was touched
    assert call("HEAD", OBJ + "test-app/2026/a.txt").status_code == 200              # nor inside, by a refused call
    assert call("POST", "/api/v1/storage/delete", json={"prefix": "test-app/"}).json() == {"deleted": 1, "failed": []}
    assert api("reader", "HEAD", OBJ + "linked.txt").status_code == 200              # a whole folder, its own only
