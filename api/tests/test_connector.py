"""BOMTree as a claude.ai connector: OAuth sign-in as yourself, then the page's Sheets calls and SQL over MCP.
Apps: a sign-in made for an app, and the app's token exchange."""
import base64
import hashlib
import re
from urllib.parse import parse_qs, urlparse

import psycopg

from app import connector
from app.settings import S
from conftest import TEST_URL

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS = "urn:ietf:params:oauth:token-type:access_token"
TEST_APP = {"title": "Test app", "resource": "https://test-app.example/mcp", "mongo": ("hippo_app",),
            "prefix": "test-app/", "secret_sha256": hashlib.sha256(b"app-secret").hexdigest()}
OTHER_APP = {**TEST_APP, "title": "Other app", "resource": "https://other-app.example/mcp", "prefix": "other-app/",
             "secret_sha256": hashlib.sha256(b"other-secret").hexdigest()}


def sign_in_connector(client, email, resource=None):
    """The flow claude.ai runs: register, authorize (signed in, consent), swap the code for tokens.
    resource: an app's address, for a sign-in to that app."""
    client.cookies.clear()
    client_id = client.post("/oauth/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude"}).json()["client_id"]
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    to = {"resource": resource} if resource else {}
    q = {"client_id": client_id, "redirect_uri": CALLBACK, "state": "s1", "code_challenge": challenge,
         "code_challenge_method": "S256", "response_type": "code", **to}
    r = client.get("/oauth/authorize", params=q, follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].startswith("/signin?next=%2Foauth%2Fauthorize")
    assert client.post("/api/v1/auth/dev-login", json={"email": email}).status_code == 200
    page = client.get("/oauth/authorize", params=q)
    assert email in page.text and "Claude" in page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post("/oauth/authorize", data={**{k: q[k] for k in ("client_id", "redirect_uri", "state", "code_challenge")},
                                              **to, "csrf": csrf, "decision": "allow"}, follow_redirects=False)
    back = parse_qs(urlparse(r.headers["location"]).query)
    assert back["state"] == ["s1"]
    form = {"grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": CALLBACK, "client_id": client_id, **to}
    assert client.post("/oauth/token", data={**form, "code_verifier": "wrong" * 10}).json()["error"] == "invalid_grant"
    elsewhere = {**form, "code_verifier": verifier, "resource": "https://elsewhere.example/mcp"}
    assert client.post("/oauth/token", data=elsewhere).json()["error"] == "invalid_target"     # only for its resource
    tok = client.post("/oauth/token", data={**form, "code_verifier": verifier}).json()
    client.cookies.clear()                                   # from here on only the token counts
    return tok, client_id


def add_test_apps(monkeypatch):
    """Two apps in Hippo's registry for one test, with a known secret; the real ones are left alone."""
    monkeypatch.setitem(connector.APPS, "testapp", TEST_APP)
    monkeypatch.setitem(connector.APPS, "otherapp", OTHER_APP)


def exchange(client, subject_token, **form):
    """The token exchange, as the test app makes it: its name, its secret, and a token a person signed in to it with."""
    return client.post("/oauth/token", data={"grant_type": EXCHANGE, "client_id": "testapp", "client_secret": "app-secret",
                                              "subject_token": subject_token, "subject_token_type": ACCESS, **form})


def app_token(client, monkeypatch, email):
    """The test app's own token for this person: they sign in to the app, and the app swaps that token for its own."""
    add_test_apps(monkeypatch)
    r = exchange(client, sign_in_connector(client, email, TEST_APP["resource"])[0]["access_token"])
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def rpc(client, token, method, params=None, id=1):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}},
                    headers={"Authorization": f"Bearer {token}"})
    return r.json()["result"]


def tool(client, token, name, **args):
    return rpc(client, token, "tools/call", {"name": name, "arguments": args})


def test_discovery_and_no_token(client):
    assert client.get("/.well-known/oauth-protected-resource").json()["authorization_servers"] == [S.PUBLIC_URL]
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"].endswith("/oauth/register")
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
    assert client.post("/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]}).status_code == 400
    hub = ["https://buzz.taraztechnologies.com/hub/connect/callback"]
    assert client.post("/oauth/register", json={"redirect_uris": hub}).status_code == 201


def test_admin_connector_reads_writes_and_runs_sql(client):
    tok, client_id = sign_in_connector(client, "admin@taraz.tech")
    t = tok["access_token"]
    assert rpc(client, t, "initialize", {"protocolVersion": "2025-06-18"})["protocolVersion"] == "2025-06-18"
    assert {x["name"] for x in rpc(client, t, "tools/list")["tools"]} == {
        "list_tabs", "get_values", "update_values", "append_values", "query", "run_sql"}
    tabs = tool(client, t, "list_tabs")["structuredContent"]
    assert tabs["families"][0]["spreadsheetId"] == "sheet-usm"
    items = tool(client, t, "get_values", spreadsheetId=S.INDEX_SHEET_ID, range="'Items'!A1:C2")["structuredContent"]
    assert items["values"][0] == ["Item", "Prefix", "Family"]
    r = tool(client, t, "append_values", spreadsheetId=S.INDEX_SHEET_ID, range="'Log'!A1",
             values=[["", "Claude", "Note", "USM-3IV", "from the connector"]], agent="Blue")
    assert not r.get("isError"), r
    q = tool(client, t, "query", sql="SELECT count(*) FROM bomtree.items")["structuredContent"]
    assert q["columns"] == ["count"] and q["rows"][0][0] >= 3
    assert tool(client, t, "query", sql="select 1; delete from bomtree.bom_lines")["isError"]
    assert tool(client, t, "query", sql="delete from bomtree.bom_lines")["isError"]
    assert tool(client, t, "query", sql="COMMIT")["isError"]
    r = tool(client, t, "run_sql", sql="SELECT bomtree.add_user('mcp@partner.org', 'Via connector', 'viewer')", agent="Blue")
    assert not r.get("isError"), r
    refreshed = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                                   "client_id": client_id}).json()
    assert rpc(client, refreshed["access_token"], "ping") == {}


def test_viewer_connector_reads_only_and_switched_off_users_lose_it(client):
    tok, _ = sign_in_connector(client, "guest@partner.org")
    t = tok["access_token"]
    assert tool(client, t, "get_values", spreadsheetId=S.INDEX_SHEET_ID, range="'Items'!A1:A1")["structuredContent"]["values"] == [["Item"]]
    assert tool(client, t, "query", sql="SELECT 1")["isError"]
    assert tool(client, t, "run_sql", sql="SELECT 1", agent="Blue")["isError"]
    r = tool(client, t, "update_values", spreadsheetId="sheet-usm", range="'BOMs'!F2", values=[["Archived"]], agent="Blue")
    assert r["isError"] and "can't change" in r["content"][0]["text"]
    with psycopg.connect(TEST_URL, autocommit=True) as c:
        c.execute("UPDATE hippo.users SET active = false WHERE email = 'guest@partner.org'")
    try:
        r = tool(client, t, "get_values", spreadsheetId=S.INDEX_SHEET_ID, range="'Items'!A1:A1")
        assert r["isError"] and "switched off" in r["content"][0]["text"]
    finally:
        with psycopg.connect(TEST_URL, autocommit=True) as c:
            c.execute("UPDATE hippo.users SET active = true WHERE email = 'guest@partner.org'")


def test_every_change_names_its_agent_and_only_writers_change_bomtree(client):
    """Agents share sign-ins, so a change says which agent made it; hippo.writers keeps BOMTree to a few of them."""
    t = sign_in_connector(client, "admin@taraz.tech")[0]["access_token"]
    tools = {x["name"]: x for x in rpc(client, t, "tools/list")["tools"]}
    assert all("agent" in tools[n]["inputSchema"]["required"] for n in ("update_values", "append_values", "run_sql"))
    note = dict(spreadsheetId=S.INDEX_SHEET_ID, range="'Log'!A1", values=[["", "Flow", "Note", "USM-3IV", "agent test"]])

    r = tool(client, t, "append_values", **note)                                       # no agent: nothing saved
    assert r["isError"] and "Say who is making the change" in r["content"][0]["text"]
    r = tool(client, t, "append_values", **note, agent="Flow")                         # not a BOMTree writer
    assert r["isError"] and "Flow may not change bomtree.audit_log" in r["content"][0]["text"]
    assert tool(client, t, "run_sql", sql="UPDATE bomtree.items SET notes = 'x' WHERE code = 'USM-3IV'",
                agent="Flow")["isError"]
    assert not tool(client, t, "run_sql", sql="SELECT count(*) FROM bomtree.items", agent="Flow").get("isError")   # reads stay open

    r = tool(client, t, "append_values", **note, agent=" blue ")                       # names match without regard to case
    assert not r.get("isError"), r
    with psycopg.connect(TEST_URL) as c:
        assert c.execute("SELECT agent FROM bomtree.audit_log WHERE detail = 'agent test'").fetchall() == [("blue",)]
        assert c.execute("SELECT count(*) FROM bomtree.audit_log WHERE agent = 'Flow'").fetchone() == (0,)


def test_a_sign_in_for_an_app_works_only_in_its_exchange(client, monkeypatch):
    """resource (RFC 8707) binds a sign-in to an app. Its token works nowhere in Hippo but the app's token exchange,
    and a refresh keeps it the app's."""
    add_test_apps(monkeypatch)
    client.cookies.clear()
    cid = client.post("/oauth/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude"}).json()["client_id"]
    q = {"client_id": cid, "redirect_uri": CALLBACK, "state": "s2", "code_challenge": "c" * 43, "code_challenge_method": "S256"}
    r = client.get("/oauth/authorize", params={**q, "resource": "https://evil.example/mcp"}, follow_redirects=False)
    back = parse_qs(urlparse(r.headers["location"]).query)                     # an address Hippo doesn't know
    assert r.headers["location"].startswith(CALLBACK) and back["error"] == ["invalid_target"] and back["state"] == ["s2"]
    r = client.get("/oauth/authorize", params={**q, "resource": [TEST_APP["resource"], S.PUBLIC_URL]},
                   follow_redirects=False)                                     # two targets: a token is for one
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_target"]
    assert client.post("/api/v1/auth/dev-login", json={"email": "writer@taraz.tech"}).status_code == 200
    page = client.get("/oauth/authorize", params={**q, "resource": "HTTPS://Test-App.example/"}).text   # its bare origin
    assert "Test app" in page and "MongoDB database hippo_app" in page and "test-app/" in page     # what it reaches
    client.cookies.clear()

    # Hippo's own address: today's token. It refreshes with each form of the address clients send, and so does a
    # refresh token from before apps (no "a")
    plain = sign_in_connector(client, "writer@taraz.tech", f"{S.PUBLIC_URL}/hippo/mcp")[0]
    assert rpc(client, plain["access_token"], "ping") == {}
    old = connector.signed("refresh", plain["refresh_token"])
    old = connector.SIGN.dumps({"u": old["u"], "c": old["c"]}, salt="refresh")
    for rt, res in ((plain["refresh_token"], S.PUBLIC_URL), (plain["refresh_token"], S.PUBLIC_URL + "/"),
                    (plain["refresh_token"], S.PUBLIC_URL.upper() + "/mcp"), (old, f"{S.PUBLIC_URL}/hippo/mcp")):
        t = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt, "resource": res})
        assert rpc(client, t.json()["access_token"], "ping") == {}, res
    # the app's address: a token for the app's exchange only, signed so that a Hippo from before apps (a rollback)
    # refuses it rather than taking it for one of its own
    tok = sign_in_connector(client, "writer@taraz.tech", TEST_APP["resource"])[0]
    assert not connector.signed("access", tok["access_token"]) and not connector.signed("refresh", tok["refresh_token"])
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    def refused(t):
        h = {"Authorization": f"Bearer {t}"}
        return [client.post("/mcp", json=ping, headers=h).status_code,
                client.post("/hippo/mcp", json=ping, headers=h).status_code,
                client.get("/api/v1/mongo/databases", headers=h).status_code,
                client.get("/api/v1/storage/objects", headers=h).status_code] == [401] * 4
    assert refused(tok["access_token"])
    # a refresh keeps the app; asked for another resource (another app's, or Hippo's own), invalid_target
    refresh = {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}
    for other in (OTHER_APP["resource"], f"{S.PUBLIC_URL}/mcp", "https://evil.example/mcp",
                  [S.PUBLIC_URL, TEST_APP["resource"]]):
        assert client.post("/oauth/token", data={**refresh, "resource": other}).json()["error"] == "invalid_target", other
    for again in ({}, {"resource": ""}, {"resource": TEST_APP["resource"]}):
        t = client.post("/oauth/token", data={**refresh, **again}).json()["access_token"]
        assert refused(t) and exchange(client, t).status_code == 200


def test_token_exchange(client, monkeypatch):
    """The app swaps its person's sign-in (T1) for its own token (T2), with its secret. T2 is for the MongoDB and
    object store APIs only (test_mongo.py, test_storage.py)."""
    add_test_apps(monkeypatch)
    t1 = sign_in_connector(client, "writer@taraz.tech", TEST_APP["resource"])[0]["access_token"]
    for bad in ({"client_secret": "wrong"}, {"client_secret": ""}, {"client_id": "nope"}, {"client_id": "otherapp"}):
        r = exchange(client, t1, **bad)
        assert r.status_code == 401 and r.json()["error"] == "invalid_client", bad
    for r in (exchange(client, ""), exchange(client, t1, subject_token_type="urn:ietf:params:oauth:token-type:id_token")):
        assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    other = sign_in_connector(client, "writer@taraz.tech", OTHER_APP["resource"])[0]["access_token"]
    plain = sign_in_connector(client, "writer@taraz.tech")[0]["access_token"]
    for bad in (other, plain, "forged"):                     # another app's sign-in, today's token
        r = exchange(client, bad)
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

    r = exchange(client, t1)
    assert r.headers["cache-control"] == "no-store"          # it carries a token
    body = r.json()
    t2 = body.pop("access_token")
    assert body == {"issued_token_type": ACCESS, "token_type": "Bearer", "expires_in": 900, "scope": "testapp"}
    for path in ("/mcp", "/hippo/mcp"):                      # T2 is no connector token
        assert client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                           headers={"Authorization": f"Bearer {t2}"}).status_code == 401
    assert exchange(client, t2).json()["error"] == "invalid_grant"
    with psycopg.connect(TEST_URL, autocommit=True) as c:    # its person switched off: no new T2, and T2 stops
        c.execute("UPDATE hippo.users SET active = false WHERE email = 'writer@taraz.tech'")
        try:
            assert exchange(client, t1).json()["error"] == "invalid_grant"
            assert client.get("/api/v1/mongo/databases", headers={"Authorization": f"Bearer {t2}"}).status_code == 401
        finally:
            c.execute("UPDATE hippo.users SET active = true WHERE email = 'writer@taraz.tech'")
