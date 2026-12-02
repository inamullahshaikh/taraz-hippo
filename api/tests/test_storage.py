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

    # past 16 MB the upload spools to disk and goes up in parts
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
