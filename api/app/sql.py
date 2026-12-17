"""SQL for relational apps (HIPPO_API.md §12a): the apps, their secrets' hashes, logins, slots and port. An app
reaches Postgres only here, as its own login, whose password only Hippo's settings hold; one WebSocket is one
transaction (sqlwire.py). Private apps reach it only on SQL_PORT, which has no public domain."""
import asyncio
import base64
import binascii
import hashlib
import logging
import secrets
import socket
import threading

import uvicorn
from fastapi import APIRouter, FastAPI, WebSocket
from psycopg_pool import ConnectionPool

from . import sqlwire
from .settings import S

router, log = APIRouter(), logging.getLogger("bomtree")
# url, hashes: the settings with the app's login URL and the SHA-256 (hex) of its client secret, two comma-separated
# while it changes. agent: every session's hippo.agent. slots: transactions at once. private: SQL_PORT only.
SQL_APPS = {
    "bomapp": {"title": "BOMapp", "url": "BOMAPP_DATABASE_URL", "hashes": "BOMAPP_SECRET_SHA256",
               "agent": "BOMTree app", "slots": 7, "private": True},
    "bomapp-dev": {"title": "BOMapp on a laptop", "url": "BOMAPP_DATABASE_URL", "hashes": "BOMAPP_DEV_SECRET_SHA256",
                   "agent": "BOMTree app", "slots": 2, "private": False},
}
SLOTS = {name: threading.BoundedSemaphore(a["slots"]) for name, a in SQL_APPS.items()}
POOLS, LOCK, LISTENER = {}, threading.Lock(), {}


class Quiet(logging.Filter):       # uvicorn logs three INFO lines per socket on the SQL port; serve() logs what matters
    def filter(self, r): return r.levelno > logging.INFO or threading.current_thread().name != "sql"  # noqa: E704


logging.getLogger("uvicorn.error").addFilter(Quiet())


def app_of(ws):
    kind, _, cred = (ws.headers.get("authorization") or "").partition(" ")
    try:
        name, _, secret = base64.b64decode(cred, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    app = SQL_APPS.get(name)
    if kind.lower() != "basic" or app is None:
        return None
    digest = hashlib.sha256(secret.encode()).hexdigest()
    if not any(secrets.compare_digest(digest, h.strip().lower()) for h in getattr(S, app["hashes"]).split(",")
               if h.strip()):
        return None
    if app["private"] and not getattr(ws.app.state, "private", False):
        return None
    return name


def pool(name):
    with LOCK:
        if name not in POOLS:
            a = SQL_APPS[name]
            POOLS[name] = ConnectionPool(getattr(S, a["url"]), min_size=1, max_size=a["slots"], timeout=5, open=True,
                                         check=ConnectionPool.check_connection, configure=sqlwire.configure,
                                         reset=sqlwire.reset, kwargs=sqlwire.connect_kwargs(a["agent"], name))
        return POOLS[name]


@router.websocket("/api/v1/sql")
async def sql(ws: WebSocket):
    name = app_of(ws)
    if name is None:
        log.warning("sql: refused a socket (unknown app, wrong secret, or a private app on the public port)")
        return await ws.close(1008)                    # before accept: HTTP 403, nothing else said
    await ws.accept()
    app, slot = SQL_APPS[name], SLOTS[name]
    for _ in range(20):                                # up to 2 s on the event loop: no worker thread waits
        if slot.acquire(blocking=False):
            break
        await asyncio.sleep(0.1)
    else:
        return await sqlwire.refuse(ws, "53300", f"{app['title']}'s {app['slots']} connections are all in use")
    try:
        if not getattr(S, app["url"]):
            return await sqlwire.refuse(ws, "08006", f"{app['title']} has no database login here ({app['url']})")
        await sqlwire.serve(ws, pool(name), app["agent"], name)
    finally:
        slot.release()


private_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
private_app.include_router(router)
private_app.state.private = True


async def start():
    """SQL_PORT, dual-stack, in a thread with its own event loop and worker threads: only Railway's private network
    reaches it (no domain points at it), and SQL apps never wait on the threads sign-in and the connectors use."""
    if not S.SQL_PORT:
        return
    try:   # our own socket: uvicorn's --host :: would be IPv6-only (asyncio sets IPV6_V6ONLY)
        sock = (socket.create_server(("::", S.SQL_PORT), family=socket.AF_INET6, dualstack_ipv6=True)
                if socket.has_dualstack_ipv6() else socket.create_server(("0.0.0.0", S.SQL_PORT)))
    except OSError as e:
        return log.error("sql: can't listen on port %s: %s", S.SQL_PORT, e)
    server = uvicorn.Server(uvicorn.Config(private_app, lifespan="off", log_config=None, access_log=False,
                                           ws_max_size=sqlwire.MAX_FRAME + (1 << 20)))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name="sql", daemon=True)
    thread.start()
    LISTENER.update(server=server, thread=thread, port=sock.getsockname()[1])
    for _ in range(50):
        if server.started or not thread.is_alive():
            break
        await asyncio.sleep(0.1)
    if server.started:
        log.info("sql: listening on port %s", LISTENER["port"])
    else:
        log.error("sql: port %s did not start", LISTENER["port"])


def listening():
    s = LISTENER.get("server")
    return bool(s and s.started and LISTENER["thread"].is_alive())


def down():
    """An SQL app is set up here but its port is not listening: this deploy must not go live."""
    return bool(S.SQL_PORT) and any(getattr(S, a["url"]) for a in SQL_APPS.values()) and not listening()


def stop():
    if (s := LISTENER.get("server")) is not None:
        s.should_exit = True            # uvicorn closes the sockets; each serve() rolls back and gives its connection
        LISTENER["thread"].join(10)
    for p in list(POOLS.values()):
        p.close()
