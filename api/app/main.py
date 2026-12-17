import logging
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from . import auth, connector, hippo, mongo, sql, storage
from .db import pool
from .settings import S, startup_problems

log = logging.getLogger("bomtree")
log.setLevel(logging.INFO)            # INFO lines too: the SQL port starting, each SQL commit that names a person
log.addHandler(logging.StreamHandler())
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app):
    problems = startup_problems()
    if problems:   # refuse to serve production with settings that would let the wrong people in
        raise RuntimeError("Unsafe settings for " + S.ENVIRONMENT + ": " + "; ".join(problems))
    pool.open()
    await sql.start()      # SQL_PORT: SQL for apps on the private network
    yield
    sql.stop()
    pool.close()


app = FastAPI(title="Hippo", lifespan=lifespan, docs_url=None, openapi_url=None, redoc_url=None)
# the cookie keeps its old name: a new one would sign everyone out
app.add_middleware(SessionMiddleware, secret_key=S.SECRET_KEY, session_cookie="bomtree", same_site="lax",
                   https_only=S.ENVIRONMENT != "local", max_age=int(S.SESSION_HOURS * 3600))


@app.exception_handler(psycopg.Error)
def db_error(request: Request, e: psycopg.Error):
    """Database rules (BT4xx codes from file 2, checks) become clear answers; anything else is a logged 500."""
    msg = e.diag.message_primary or str(e)
    if isinstance(e, (psycopg.errors.RaiseException, psycopg.errors.CheckViolation, psycopg.errors.UniqueViolation)) \
            or (e.sqlstate or "").startswith("BT"):
        status = {"BT403": 403, "BT404": 404, "BT409": 409}.get(e.sqlstate, 422)
        return JSONResponse({"detail": {"code": e.sqlstate, "message": msg}}, status)
    log.error("database error on %s %s: %s", request.method, request.url.path, msg)
    return JSONResponse({"detail": {"code": "database", "message": "Database error"}}, 500)


app.include_router(auth.router, prefix="/api/v1")
app.include_router(connector.router)   # /oauth/*, /.well-known/*: sign-in for the Hippo connector and apps
app.include_router(hippo.router)       # /hippo/mcp: the Hippo connector; /admin: the People page
app.include_router(mongo.router)       # /api/v1/mongo: MongoDB
app.include_router(storage.router)     # /api/v1/storage: the object store (a Railway bucket)
app.include_router(sql.router)         # /api/v1/sql: SQL apps on a laptop; private apps only on SQL_PORT (sql.py)
for part in (mongo, storage):          # their refusals as clear 4xx answers, not 500s
    for exc in part.ERRORS:
        app.add_exception_handler(exc, part.error)


@app.get("/")
def index():
    return RedirectResponse("/admin")


@app.get("/signin")
def signin():
    return HTMLResponse((STATIC / "signin.html").read_text("utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/health")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    if sql.down():         # an SQL app is set up but its port is not listening: keep the old deploy live
        return JSONResponse({"ok": False}, 503)
    return {"ok": True}
