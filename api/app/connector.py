"""Hippo's own OAuth, so each person signs in to the Hippo connector (hippo.py) and to apps as themselves, and the MCP
plumbing the Hippo connector answers with.

claude.ai registers itself (/oauth/register), sends the person to /oauth/authorize (Hippo's Google sign-in, then a
consent screen), and swaps the code for tokens at /oauth/token (PKCE S256). Clients, codes and tokens are signed with
SECRET_KEY, so nothing is stored; a token stops working when its user is switched off.
"""
import base64
import hashlib
import html
import json
import secrets
import time
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Body, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from psycopg import pq
from psycopg.rows import tuple_row

from . import sqlwire
from .db import tx
from .settings import S

router = APIRouter()
SIGN = URLSafeTimedSerializer(S.SECRET_KEY)
ACCESS_SECONDS, REFRESH_SECONDS, CODE_SECONDS, APP_SECONDS = 3600, 30 * 86400, 300, 900
VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]


def signed(kind, data, max_age=None):
    try:
        return SIGN.loads(data, salt=kind, max_age=max_age)
    except (BadSignature, TypeError):
        return None


def oauth_error(error, description, status=400):
    return JSONResponse({"error": error, "error_description": description}, status)


# Discovery ----------------------------------------------------------------------

# The scope is still called bomtree, from before Hippo: clients were registered with it.
@router.get("/.well-known/oauth-protected-resource")
def protected_resource():
    return {"resource": f"{S.PUBLIC_URL}/hippo/mcp", "authorization_servers": [S.PUBLIC_URL],
            "bearer_methods_supported": ["header"], "scopes_supported": ["bomtree"]}


@router.get("/.well-known/oauth-authorization-server")
def authorization_server():
    return {"issuer": S.PUBLIC_URL, "authorization_endpoint": f"{S.PUBLIC_URL}/oauth/authorize",
            "token_endpoint": f"{S.PUBLIC_URL}/oauth/token", "registration_endpoint": f"{S.PUBLIC_URL}/oauth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "scopes_supported": ["bomtree"],
            "token_endpoint_auth_methods_supported": ["none"]}


# Registration, consent, tokens ---------------------------------------------------------

# Codes only ever go back to Claude (claude.ai's connector callback, or a Claude app on the person's own computer)
# or to Taraz's Buzz app hub, through which Buzz agents use Hippo.
# Any other https address could be a stranger's site collecting a code from a tricked "Allow".
CALLBACKS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback",
             "https://buzz.taraztechnologies.com/hub/connect/callback")


def good_redirect(uri):
    p = urlparse(uri or "")
    return uri in CALLBACKS or (p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1"))


# Apps: services that use Hippo's REST APIs for one signed-in person, each limited to its own data (HIPPO_API.md,
# section 12). A sign-in made with resource=<the app's address> works only in the token exchange (exchange below),
# where the app, with its secret, swaps it for its own token. Only the secret's SHA-256 is here; the secret itself is
# in the app's own settings.
APPS = {"uyumsoft": {
    "title": "Uyumsoft connector", "resource": "https://uyumsoft-connector-production.up.railway.app/mcp",
    "mongo": ("uyumsoft",), "prefix": "uyumsoft/",
    "secret_sha256": "ff5d16ccc31709f2d6890280add874b881286476bc80d24cdaa48227ea47bd75"},
    "fedex": {
    "title": "FedEx connector", "resource": "https://fedex-connector-production.up.railway.app/mcp",
    "mongo": ("fedex",), "prefix": "fedex/",
    "secret_sha256": "ec948998b17b878a51c5fab19e680240f7f9649fcf454cacb8fc2a28a9de954d"},
    # BOMapp's connector: the same client secret as BOMapp's SQL login (sql.py), "a,b" while it changes
    "bomapp": {
    "title": "BOMapp connector", "resource": "https://bomapp-production.up.railway.app/mcp",
    "mongo": ("bomapp",), "prefix": "bomapp/", "secret_sha256": S.BOMAPP_SECRET_SHA256,
    "note": "Through BOMapp it also reads and changes BOMTree's BOMs with your BOMTree roles, and, if BOMapp lists "
            "you as one of its code editors, changes BOMapp's own code on GitHub, which then goes live."}}


def norm(url):
    """A resource as compared: scheme and host in lower case, no trailing slash."""
    p = urlparse(url)
    return p._replace(scheme=p.scheme.lower(), netloc=p.netloc.lower()).geturl().rstrip("/")


def origin(url):
    p = urlparse(norm(url))
    return f"{p.scheme}://{p.netloc}"


def app_for(resource):
    """The app a sign-in is for (RFC 8707): None for Hippo itself (no resource, or one on Hippo's own address); an
    app's name for its address or that address's origin alone; False for anything else (invalid_target)."""
    try:
        if not resource or origin(resource) == origin(S.PUBLIC_URL):
            return None
        for name, app in APPS.items():
            if norm(resource) in (norm(app["resource"]), origin(app["resource"])):
                return name
    except ValueError:                      # not a URL at all
        pass
    return False


def one_app(resources):
    """app_for over every resource value sent (RFC 8707 allows several). A token is for one target only, so values
    that name different ones get invalid_target (False)."""
    found = {app_for(r) for r in resources} or {None}
    return found.pop() if len(found) == 1 else False


@router.post("/oauth/register", status_code=201)
def register(body: dict = Body(...)):
    uris = body.get("redirect_uris") or []
    if not uris or not all(isinstance(u, str) and good_redirect(u) for u in uris):
        return oauth_error("invalid_redirect_uri", "redirect_uris must be Claude's connector callback or the Buzz app hub's")
    name = str(body.get("client_name") or urlparse(uris[0]).hostname)[:80]
    client_id = SIGN.dumps({"r": uris, "n": name}, salt="client")
    return {"client_id": client_id, "client_id_issued_at": int(time.time()), "client_name": name, "redirect_uris": uris,
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"]}


def check_request(client_id, redirect_uri, code_challenge, method):
    client = signed("client", client_id)
    if not client:
        raise HTTPException(400, "Unknown client: add the connector again in claude.ai")
    if redirect_uri not in client["r"] or not good_redirect(redirect_uri):   # also for clients registered earlier
        raise HTTPException(400, "This return address is not registered for the client")
    if not code_challenge or method != "S256":
        raise HTTPException(400, "PKCE (S256) is required")
    return client


def back(redirect_uri, **params):
    """To the client's return address, with the code or an error."""
    return RedirectResponse(redirect_uri + ("&" if "?" in redirect_uri else "?") + urlencode(params), 303)


@router.get("/oauth/authorize")
def authorize(request: Request, client_id: str = "", redirect_uri: str = "", state: str = "", code_challenge: str = "",
              code_challenge_method: str = "", response_type: str = "code", resource: list[str] = Query([])):
    client = check_request(client_id, redirect_uri, code_challenge, code_challenge_method)
    if response_type != "code":
        raise HTTPException(400, "Only response_type=code is supported")
    app = one_app(resource)
    if app is False:
        return back(redirect_uri, error="invalid_target", error_description="Hippo has no app at this resource",
                    state=state)
    uid = request.session.get("uid")
    if not uid:
        return RedirectResponse("/signin?" + urlencode({"next": str(request.url.path) + "?" + request.url.query}))
    with tx() as conn:
        user = conn.execute("SELECT email FROM users WHERE id = %s AND active AND NOT is_system", (uid,)).fetchone()
    if not user:
        request.session.clear()
        return RedirectResponse("/signin?error=denied")
    request.session["oauth_csrf"] = csrf = secrets.token_urlsafe(24)
    fields = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "code_challenge": code_challenge,
              "resource": resource[0] if resource else "", "csrf": csrf}
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(v)}">' for k, v in fields.items())
    who, host = html.escape(user["email"]), html.escape(urlparse(redirect_uri).hostname or "")
    what, reach = "read and change Hippo", "It gets the same rights you have there."
    if app:
        a = APPS[app]
        what = f"use <b>{html.escape(a['title'])}</b>"
        reach = html.escape(f"It reaches only MongoDB database {', '.join(a['mongo'])} and the files under "
                            f"{a['prefix']} in Hippo. There it may create, change and remove collections and files "
                            f"if you may change Hippo, or only read them if you may only read. {a.get('note', '')}")
    return HTMLResponse(CONSENT.format(client=html.escape(client["n"]), host=host, what=what, who=who, reach=reach,
                                       hidden=hidden))


@router.post("/oauth/authorize")
def consent(request: Request, client_id: str = Form(...), redirect_uri: str = Form(...), state: str = Form(""),
            code_challenge: str = Form(...), csrf: str = Form(...), decision: str = Form(...),
            resource: list[str] = Form([])):
    check_request(client_id, redirect_uri, code_challenge, "S256")
    app = one_app(resource)
    if app is False:
        raise HTTPException(400, "Hippo has no app at this resource")
    uid = request.session.get("uid")
    if not uid or not secrets.compare_digest(csrf, request.session.pop("oauth_csrf", "")):
        raise HTTPException(400, "The sign-in expired. Start again from claude.ai.")
    if decision != "allow":
        return back(redirect_uri, error="access_denied", state=state)
    code = SIGN.dumps({"u": uid, "c": client_id, "r": redirect_uri, "ch": code_challenge, "a": app},
                      salt="app-code" if app else "code")
    return back(redirect_uri, code=code, state=state)


def tokens(uid, client_id, app):
    """app: the app the sign-in is for ("a"), or None for Hippo itself. An app's code and tokens have their own salts
    ("app-..."), so a Hippo from before apps (after a rollback) refuses them instead of taking them for its own."""
    data, kind = {"u": uid, "c": client_id, "a": app}, "app-" if app else ""
    return {"access_token": SIGN.dumps(data, salt=kind + "access"), "token_type": "Bearer",
            "expires_in": ACCESS_SECONDS, "scope": "bomtree",
            "refresh_token": SIGN.dumps(data, salt=kind + "refresh")}


EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"


@router.post("/oauth/token")
def token(response: Response, grant_type: str = Form(...), code: str = Form(""), redirect_uri: str = Form(""),
          client_id: str = Form(""), code_verifier: str = Form(""), refresh_token: str = Form(""),
          resource: list[str] = Form([]), client_secret: str = Form(""), subject_token: str = Form(""),
          subject_token_type: str = Form("")):
    response.headers["Cache-Control"] = "no-store"          # on the replies that carry tokens (RFC 6749 5.1)
    # a sign-in keeps the app it was made for (tokens made before apps have no "a": Hippo itself)
    if grant_type == "authorization_code":
        c = signed("code", code, CODE_SECONDS) or signed("app-code", code, CODE_SECONDS)
        if not c or c["c"] != client_id or c["r"] != redirect_uri:
            return oauth_error("invalid_grant", "The code is wrong or expired")
        digest = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
        if not secrets.compare_digest(digest, c["ch"]):
            return oauth_error("invalid_grant", "PKCE check failed")
        if any(resource) and one_app(resource) != c.get("a"):
            return oauth_error("invalid_target", "The code was given for another resource")
        return tokens(c["u"], client_id, c.get("a"))
    if grant_type == "refresh_token":
        r = signed("refresh", refresh_token, REFRESH_SECONDS) or signed("app-refresh", refresh_token, REFRESH_SECONDS)
        if not r or (client_id and r["c"] != client_id):
            return oauth_error("invalid_grant", "The refresh token is wrong or expired")
        if any(resource) and one_app(resource) != r.get("a"):
            return oauth_error("invalid_target", "The refresh token was given for another resource")
        return tokens(r["u"], r["c"], r.get("a"))
    if grant_type == EXCHANGE:
        return exchange(client_id, client_secret, subject_token, subject_token_type)
    return oauth_error("unsupported_grant_type", grant_type)


def exchange(client_id, client_secret, subject_token, subject_token_type):
    """RFC 8693: an app (client_id, with its secret) swaps the token a person signed in to it with (made for that
    app) for its own: 15 minutes, no refresh token, for Hippo's MongoDB and object store APIs only (app_user).
    email: who signed in, so the app can decide what that person may do in it."""
    app = APPS.get(client_id)
    digest = hashlib.sha256(client_secret.encode()).hexdigest()
    if not app or not any(h.strip() and secrets.compare_digest(digest, h.strip().lower())
                          for h in app["secret_sha256"].split(",")):
        return oauth_error("invalid_client", "Unknown app or wrong secret", 401)
    if not subject_token or subject_token_type != ACCESS_TOKEN:
        return oauth_error("invalid_request", f"Send subject_token, an access token ({ACCESS_TOKEN})")
    t = signed("app-access", subject_token, ACCESS_SECONDS)
    user = t and t.get("a") == client_id and switched_on(t["u"])
    if not user:
        return oauth_error("invalid_grant", "The token is wrong or expired, was not made for this app, or its person "
                                            "was switched off")
    return {"access_token": SIGN.dumps({"u": t["u"], "a": client_id}, salt="app"), "issued_token_type": ACCESS_TOKEN,
            "token_type": "Bearer", "expires_in": APP_SECONDS, "scope": client_id, "email": user["email"]}


def switched_on(uid):
    with tx() as conn:
        return conn.execute("SELECT email FROM users WHERE id = %s AND active AND NOT is_system", (uid,)).fetchone()


CONSENT = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hippo · Allow access</title><style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:16px;background:#F2F5F4;color:#13201E;font:15px/1.5 system-ui,sans-serif}}
main{{max-width:400px;background:#fff;border:1px solid #D6DFDB;border-radius:14px;padding:26px 24px;display:flex;flex-direction:column;gap:12px}}
h1{{margin:0;font-size:1.4rem;color:#0B6B66}}p{{margin:0}}.m{{color:#5A6B67;font-size:.9rem}}
form{{display:flex;gap:8px}}button{{flex:1;padding:10px;border-radius:10px;border:1px solid #D6DFDB;background:#fff;font:inherit;font-weight:600;cursor:pointer}}
button[value=allow]{{background:#0B6B66;color:#fff;border-color:#0B6B66}}button:focus-visible{{outline:2px solid #A85B0C;outline-offset:2px}}
</style></head><body><main><h1>Hippo</h1>
<p><b>{client}</b> ({host}) wants to {what} as <b>{who}</b>.</p>
<p class="m">{reach} Allow only if you started this yourself, from claude.ai or Buzz.</p>
<form method="post">{hidden}<button name="decision" value="deny">Deny</button><button name="decision" value="allow">Allow</button></form>
</main></body></html>"""


# MCP ----------------------------------------------------------------------------------

AGENT = {"agent": {"type": "string", "description": "Who is making the change: your agent name (Blue, Flow ...). It is "
                                                  "saved with the change; hippo.writers lists which agents may change "
                                                  "which schema."}}


def bearer_user(authorization):
    """The signed-in person's id, from the Hippo connector's token. A sign-in made for an app ("a") is refused: it is
    only for the app to swap in the token exchange."""
    tok = (authorization or "").removeprefix("Bearer ").strip()
    data = signed("access", tok, ACCESS_SECONDS) if tok else None
    if not data or data.get("a"):
        raise HTTPException(401, "Sign in first", headers={
            "WWW-Authenticate": f'Bearer resource_metadata="{S.PUBLIC_URL}/.well-known/oauth-protected-resource/hippo/mcp"'})
    return data["u"]


def app_user(authorization):
    """An app's own token (from the token exchange): (the person's id, the app), or None for any other token."""
    tok = (authorization or "").removeprefix("Bearer ").strip()
    data = signed("app", tok, APP_SECONDS) if tok else None
    return (data["u"], data["a"]) if data and data.get("a") in APPS else None


def reply(body, info, tools, run):
    """Answers one JSON-RPC message or a batch. run(name, args) runs a tool and returns its data."""
    msgs = body if isinstance(body, list) else [body]
    out = [r for r in (answer(m, info, tools, run) for m in msgs) if r is not None]
    if not out:
        return Response(status_code=202)
    return JSONResponse(out if isinstance(body, list) else out[0])


def answer(m, info, tools, run):
    mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}
    if mid is None:                                    # a notification: nothing to answer
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0], "capabilities": {"tools": {}},
                  "serverInfo": {"name": info["name"], "version": "1.0"}, "instructions": info["instructions"]}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tools}
    elif method == "tools/call":
        result = tool_result(run, params.get("name"), params.get("arguments") or {})
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def agent_of(args):
    """Several agents may share one sign-in, so every change names its agent: it goes in the history, and
    hippo.writers (file 7) decides which agents may change which schema."""
    agent = str(args.get("agent") or "").strip()[:80]
    if not agent:
        raise HTTPException(422, "Say who is making the change: give agent, your agent name (e.g. Blue)")
    return agent


def tool_result(run, name, args):
    try:
        text = json.dumps(run(name, args), default=str)       # numeric, dates ... as text, exactly as Postgres has them
        data = json.loads(text)                               # MCP wants an object here: a list comes wrapped
        return {"content": [{"type": "text", "text": text}],
                "structuredContent": data if isinstance(data, dict) else {"result": data}}
    except HTTPException as e:
        d = e.detail
        msg = d.get("message") if isinstance(d, dict) else str(d)
        return {"content": [{"type": "text", "text": msg}], "isError": True}
    except Exception as e:  # noqa: BLE001 - database rules and SQL mistakes go back to the caller as text
        msg = getattr(getattr(e, "diag", None), "message_primary", None) or str(e)
        return {"content": [{"type": "text", "text": msg}], "isError": True}


TOOL_BYTES = 1 << 20     # a query's answer at most, as the mongo tool's pages: a model takes far less


def sql_rows(conn, sql, limit=500, to_the_end=False):
    """Runs one statement, reading its rows one at a time as the SQL route does (sqlwire.Cursor): Hippo holds the
    answer, never the whole result (500 rows of a 2,000,000-row SELECT used to cost ~300 MB). It goes by the extended
    protocol, so Postgres itself refuses a second statement after a ';'. A query stops after limit rows or TOOL_BYTES
    (truncated) and Postgres cancels the rest. A change (to_the_end) runs to its end, keeping limit rows, so all of it
    is done and its status counts every row."""
    if not (sql or "").strip():
        raise HTTPException(422, "Send one SQL statement")
    cur, rows, size, more = sqlwire.Cursor(conn, row_factory=tuple_row), [], 0, False
    it = cur.checked_rows(sql, None, float("inf") if to_the_end else sqlwire.MAX_FRAME)
    try:
        for row, _ in it:
            if len(rows) == limit or size > TOOL_BYTES:      # the row that crosses TOOL_BYTES still comes, as in mongo
                more = True
                if not to_the_end:
                    break
            else:
                rows.append(row)
                size += len(json.dumps(row, default=str))
    except sqlwire.Broken:          # a query's row past 64 MiB; a change past the SQL route's 1,000,000 rows or values
        if to_the_end:
            raise
        more = True
    finally:
        it.close()                  # stopped early: the statement is cancelled
    if not more and conn.info.transaction_status != pq.TransactionStatus.INTRANS:
        raise HTTPException(422, "Transaction commands (COMMIT, ROLLBACK ...) are not allowed: each call is one transaction")
    done = cur.pgresult             # the closing result: a query cut short has none, so no status
    status = done.command_status.decode() if done is not None and done.command_status else None
    if cur.description is None:
        return {"status": status, "rowcount": -1 if done is None or done.command_tuples is None else done.command_tuples}
    return {"status": status, "columns": [c.name for c in cur.description], "rows": rows, "truncated": more}
