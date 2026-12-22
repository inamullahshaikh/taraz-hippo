"""MongoDB in Hippo, at /api/v1/mongo: databases, collections, documents and indexes, by the person's Hippo level.

- read: list databases, collections and indexes; find, count, distinct and aggregate documents.
- write: also insert, replace, update and delete documents, in collections that exist.
- admin: also create, rename and drop collections and databases, make and drop indexes, $out/$merge, and run
  any database command (the admin, config and local databases too).
MongoDB's own databases (admin, config, local) and system.* collections are reached only by admins' commands.
Apps act as admin on their own databases (hippo.for_app), without command or $out/$merge, which reach other databases.
Documents go in and out as MongoDB Extended JSON (relaxed): {"$oid": "..."}, {"$date": "..."}, {"$numberDecimal": "..."}.
Every change goes in hippo.change_log under the person (hippo.changed).
ponytail: levels are checked here, over the one MongoDB login in MONGO_URL; a MongoDB login per level (like
HIPPO_*_URL) if people below admin ever get raw commands.
"""
import json
import logging
from contextlib import contextmanager, nullcontext
from datetime import timezone
from typing import Literal

import bson
import pymongo
from bson import DatetimeConversion, ObjectId, json_util
from bson.binary import UuidRepresentation
from bson.errors import BSONError
from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from pymongo.errors import (BulkWriteError, CollectionInvalid, ConfigurationError, ConnectionFailure, PyMongoError,
                            ServerSelectionTimeoutError)

from . import connector
from .hippo import ADMIN, MORE_TOOLS, READ, TOOLS, WRITE, Busy, arg, busy_limited, changed, once, pick, run_tool
from .settings import S

log = logging.getLogger("bomtree")
RESERVED = ("admin", "config", "local")
MAX_DOCS = 1000
MAX_BYTES = 32 << 20
TOOL_BYTES = 1 << 20     # a connector tool's page: a model takes far less than a REST client
TOOL_BATCH = 101         # a tool page's batches: 1001 documents (up to 16 MiB) decoded for a 1 MB page cost +30 MB
MAX_MS = 60_000
DB = "/databases/{db}"
COLL = DB + "/collections/{coll}"
# Other tools' data comes back as it is. Dates outside years 1-9999 (usually a mistake) come as
# {"$date": {"$numberLong": ..}}. UUIDs stay binary, subtype 3 (older drivers) or 4, so a value read can be sent back.
JSON = json_util.JSONOptions(json_mode=json_util.JSONMode.RELAXED, tz_aware=True, tzinfo=timezone.utc,
                             datetime_conversion=DatetimeConversion.DATETIME_AUTO,
                             uuid_representation=UuidRepresentation.UNSPECIFIED)
# admins' commands that only read: not logged as changes
READ_COMMANDS = {"ping", "hello", "isMaster", "buildInfo", "serverStatus", "hostInfo", "dbStats", "collStats",
                 "listDatabases", "listCollections", "listIndexes", "usersInfo", "rolesInfo", "connectionStatus",
                 "getParameter", "getCmdLineOpts", "getLog", "currentOp", "top", "find", "count", "distinct", "explain",
                 "getMore", "validate", "dataSize"}
IdType = Literal["auto", "string", "number", "json"]


# PyMongo and bson check what the caller sent with TypeError, ValueError, OverflowError ...: those are 422s
router = APIRouter(prefix="/api/v1/mongo",
                   route_class=busy_limited("MongoDB", 8, bad_input=(TypeError, ValueError, ArithmeticError)))


@once
def client():
    if not S.MONGO_URL:
        raise HTTPException(503, "MongoDB is not set up on this server yet (MONGO_URL)")
    # MongoDB down: callers hear so in 5 s. Reads and changes stop on the server after MAX_MS (like Hippo's
    # statement_timeout for SQL); not a client-wide timeoutMS, which makes finding the server take the whole minute.
    # a string with bad UTF-8 (another tool's) shows U+FFFD instead of making its document unreadable
    return pymongo.MongoClient(S.MONGO_URL, serverSelectionTimeoutMS=5_000, connectTimeoutMS=5_000,
                               socketTimeoutMS=MAX_MS + 5_000, appname="Hippo", tz_aware=True,
                               datetime_conversion="DATETIME_AUTO", uuidRepresentation="unspecified",
                               unicode_decode_error_handler="replace")


@contextmanager
def time_limit():
    """Within it, each change MongoDB makes stops after MAX_MS, as reads do (maxTimeMS). A ping goes first, outside
    it: inside, finding the server would wait the whole MAX_MS when MongoDB is down, instead of 5 s."""
    client().admin.command("ping")
    with pymongo.timeout(MAX_MS / 1000):
        yield


def pairs(items):
    # {"$regex": "^a", "$nin": [...]} is a query: json_util would keep only the regex and drop the rest.
    # {"$regex": "^a", "$options": "i"} alone is a regex value, as json_util has it (also inside $in)
    keys = {k for k, _ in items}
    if "$regex" in keys and keys - {"$regex", "$options"}:
        return dict(items)
    return json_util.object_pairs_hook(items, JSON)


def ejson(value):
    """Request JSON with Extended JSON in it ({"$oid": ...}) -> BSON types."""
    return json.loads(json.dumps(value), object_pairs_hook=pairs)


def parse(text, what):
    """JSON from the query string or the path; its Extended JSON is read with ejson."""
    try:
        return json.loads(text) if text else None
    except ValueError:
        raise HTTPException(422, f"{what} is not valid JSON") from None


def out(value, status=200):
    return Response(json_util.dumps(value, json_options=JSON), status, media_type="application/json")


def page(cursor, n, cap=None):
    """{"documents": [...], "more": ...}: at most n documents and about cap bytes of JSON (MAX_BYTES; a connector
    tool's, TOOL_BYTES), so no reply can fill Hippo's memory (one pipeline can make gigabytes); more is true when
    the rest was left out."""
    parts, size, more, cap = [], 0, False, cap or MAX_BYTES
    with cursor:
        for d in cursor:
            if len(parts) == n or size > cap:
                more = True
                break
            parts.append(json_util.dumps(d, json_options=JSON))
            size += len(parts[-1])
    return Response('{"documents": [' + ", ".join(parts) + '], "more": ' + ("true" if more else "false") + "}",
                    media_type="application/json")


def brief(value, cut=None):
    """What goes in the change log: Extended JSON with passwords blanked. Filters and updates go in whole, so
    nothing can push what a change touched out of the log; only documents' contents are cut."""
    def redact(x):
        if isinstance(x, dict):
            return {k: "***" if str(k).lower() in ("pwd", "password") else redact(v) for k, v in x.items()}
        return [redact(v) for v in x] if isinstance(x, (list, tuple)) else x
    text = json_util.dumps(redact(value), json_options=JSON)
    return text if cut is None or len(text) <= cut else text[:cut - 1] + "…"


def documents(docs):
    """Inserted or replaced documents in the log: every _id, then their contents, cut at 4000 characters. Each takes
    at least 12 of them ({"_id": 1}, ), so the first 400 fill the cut: the rest are never serialized."""
    return brief([d.get("_id") for d in docs]) + "\n" + brief(docs[:400], 4000)


def database(db):
    if db in RESERVED:
        raise HTTPException(403, f"{db} is MongoDB's own database: Hippo admins reach it with a command")
    return client()[db]


def collection(db, coll, must_exist=True):
    """must_exist: True (404 if not there), False (409 if there: MongoDB's create would quietly say yes), None."""
    if coll.startswith("system."):
        raise HTTPException(403, "system collections are MongoDB's own")
    d = database(db)
    if must_exist is not None and bool(d.list_collection_names(filter={"name": coll})) != must_exist:
        if must_exist:
            raise HTTPException(404, f"No collection {db}.{coll}. A Hippo admin creates it: "
                                     f"POST /api/v1/mongo/databases/{db}/collections")
        raise HTTPException(409, f"{db}.{coll} already exists")
    return d[coll]


def doc_id(text, id_type):
    """A document's address. auto: 24 hex digits are an ObjectId, anything else a string. Or say what it is:
    string, number, or json (Extended JSON, e.g. {"$numberLong": "7"} or {"$date": ...})."""
    if id_type == "string":
        return text
    if id_type == "number":
        for kind in (int, float):
            try:
                return kind(text)
            except ValueError:
                pass
        raise HTTPException(422, f"{text} is not a number")
    if id_type == "json":
        return ejson(parse(text, "The id"))
    return ObjectId(text) if ObjectId.is_valid(text) else text


def a_document(value, what):
    if not isinstance(value, dict):
        raise HTTPException(422, f"{what} must be a JSON object")
    return value


# Databases and collections -------------------------------------------------------------------

@router.get("/databases")
def databases(me=READ):
    mine = connector.APPS[me["app"]]["mongo"] if me.get("app") else None      # an app sees only its own
    return out([d for d in client().list_databases()
                if d["name"] not in RESERVED and (mine is None or d["name"] in mine)])


@router.delete(DB)
def drop_database(db: str, request: Request, me=ADMIN):
    database(db)
    with changed(me, request) as changes, time_limit():
        changes("mongo drop database", db, "")
        client().drop_database(db)
    return {"dropped": db}


@router.post(DB + "/command")
def command(db: str, request: Request, cmd: dict = Body(...), me=ADMIN):
    """Any database command, on any database: {"collMod": "things", "validator": {...}}, {"createUser": ...} ...
    It stops after 60 s, unless it says otherwise with its own maxTimeMS."""
    if me.get("app"):          # createUser, $out to {db, coll} ...: a command reaches past the app's databases
        raise HTTPException(403, "Apps don't run raw MongoDB commands: use the collection and index calls")
    cmd = a_document(ejson(cmd), "The command")
    if not cmd:
        raise HTTPException(422, "Send the command as a JSON object, its name first")
    name = next(iter(cmd))
    limit = nullcontext() if "maxTimeMS" in cmd else time_limit()
    writes = name == "aggregate" and any(isinstance(s, dict) and {"$out", "$merge"} & s.keys()
                                         for s in cmd.get("pipeline") or [])
    if name in READ_COMMANDS or (name == "aggregate" and not writes):
        with limit:
            return out(client()[db].command(cmd))
    with changed(me, request) as changes, limit:
        changes(f"mongo command {name}", db, brief(cmd))
        result = client()[db].command(cmd)
    return out(result)


@router.get(DB + "/collections")
def collections(db: str, me=READ):
    return out([{"name": c["name"], "type": c["type"], "options": c.get("options", {})}
                for c in database(db).list_collections() if not c["name"].startswith("system.")])


class NewCollection(BaseModel):
    name: str
    options: dict = {}           # MongoDB's create options: validator, capped, size, timeseries, viewOn + pipeline ...


@router.post(DB + "/collections", status_code=201)
def create_collection(db: str, body: NewCollection, request: Request, me=ADMIN):
    collection(db, body.name, must_exist=False)
    options = a_document(ejson(body.options), "options")
    options.pop("create", None)              # would rename what is made, past the system.* check
    if me.get("app"):                        # a view reads as Hippo's login: same rules as a reader's pipeline
        check_pipeline(options.get("pipeline", []))
        if str(options.get("viewOn", "")).startswith("system."):
            raise HTTPException(403, "system collections are MongoDB's own")
    with changed(me, request) as changes, time_limit():
        changes("mongo create collection", f"{db}.{body.name}", brief(options))
        client()[db].command({"create": body.name, **options})
    return {"created": f"{db}.{body.name}"}


class Rename(BaseModel):
    name: str
    drop_target: bool = False


@router.patch(COLL)
def rename_collection(db: str, coll: str, body: Rename, request: Request, me=ADMIN):
    c = collection(db, coll)
    collection(db, body.name, must_exist=None if body.drop_target else False)
    with changed(me, request) as changes, time_limit():
        changes("mongo rename collection", f"{db}.{coll} -> {db}.{body.name}", "")
        c.rename(body.name, dropTarget=body.drop_target)
    return {"renamed": f"{db}.{body.name}"}


@router.delete(COLL)
def drop_collection(db: str, coll: str, request: Request, me=ADMIN):
    c = collection(db, coll)
    with changed(me, request) as changes, time_limit():
        changes("mongo drop collection", f"{db}.{coll}", "")
        c.drop()
    return {"dropped": f"{db}.{coll}"}


# Indexes -------------------------------------------------------------------------------------

@router.get(COLL + "/indexes")
def indexes(db: str, coll: str, me=READ):
    return out(list(collection(db, coll).list_indexes()))


class NewIndex(BaseModel):
    keys: dict                   # {"code": 1, "made": -1}; or "text", "2dsphere", "hashed"
    options: dict = {}           # name, unique, sparse, expireAfterSeconds, partialFilterExpression ...


@router.post(COLL + "/indexes", status_code=201)
def create_index(db: str, coll: str, body: NewIndex, request: Request, me=ADMIN):
    collection(db, coll)
    if not body.keys:
        raise HTTPException(422, "keys: at least one field")
    spec = {"key": ejson(body.keys), **a_document(ejson(body.options), "options")}
    spec.setdefault("name", "_".join(f"{k}_{v}" for k, v in body.keys.items()))
    with changed(me, request) as changes, time_limit():
        changes("mongo create index", f"{db}.{coll}", brief(spec))
        client()[db].command({"createIndexes": coll, "indexes": [spec]})
    return {"created": spec["name"]}


@router.delete(COLL + "/indexes/{name}")
def drop_index(db: str, coll: str, name: str, request: Request, me=ADMIN):
    c = collection(db, coll)
    with changed(me, request) as changes, time_limit():
        changes("mongo drop index", f"{db}.{coll}", name)
        c.drop_index(name)
    return {"dropped": name}


# Reading documents ---------------------------------------------------------------------------

class Find(BaseModel):
    filter: dict = {}
    projection: dict | None = None
    sort: dict | None = None     # {"made": -1, "code": 1}
    skip: int = Field(0, ge=0)
    limit: int = Field(100, ge=1, le=MAX_DOCS)


def find(db, coll, f: Find, cap=None):
    sort = a_document(ejson(f.sort), "sort") if f.sort else None
    return page(collection(db, coll).find(ejson(f.filter), ejson(f.projection), skip=f.skip, limit=f.limit + 1,
                                          sort=list(sort.items()) if sort else None, max_time_ms=MAX_MS), f.limit, cap)


@router.get(COLL + "/documents")
def list_documents(db: str, coll: str, filter_: str = Query("", alias="filter"), projection: str = "", sort: str = "",
                   skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=MAX_DOCS), me=READ):
    """The same as find, with filter, projection and sort as JSON in the query string."""
    return find(db, coll, Find(filter=parse(filter_, "filter") or {}, projection=parse(projection, "projection"),
                               sort=parse(sort, "sort"), skip=skip, limit=limit))


@router.post(COLL + "/find")
def find_documents(db: str, coll: str, body: Find, me=READ):
    return find(db, coll, body)


@router.get(COLL + "/documents/{id:path}")
def get_document(db: str, coll: str, id: str, id_type: IdType = "auto", me=READ):
    d = collection(db, coll).find_one({"_id": doc_id(id, id_type)}, max_time_ms=MAX_MS)
    if d is None:
        raise HTTPException(404, f"No document {id} in {db}.{coll}")
    return out(d)


class Count(BaseModel):
    filter: dict = {}


@router.post(COLL + "/count")
def count_documents(db: str, coll: str, body: Count, me=READ):
    return {"count": collection(db, coll).count_documents(ejson(body.filter), maxTimeMS=MAX_MS)}


class Distinct(BaseModel):
    key: str
    filter: dict = {}


@router.post(COLL + "/distinct")
def distinct(db: str, coll: str, body: Distinct, me=READ):
    return out({"values": collection(db, coll).distinct(body.key, ejson(body.filter), maxTimeMS=MAX_MS)})


class Aggregate(BaseModel):
    pipeline: list
    allow_disk_use: bool | None = None       # None: MongoDB's own default (yes, since 6.0)


def check_pipeline(pipeline):
    """For read and write: no stage writes ($out, $merge: admins) or reads another database ($lookup's "from"
    as {db, coll}) or a system.* collection (system.profile holds other people's commands). The pipelines inside
    $lookup, $unionWith and $facet are checked the same way."""
    if not isinstance(pipeline, list):
        raise HTTPException(422, "A pipeline is a list of stages")
    for stage in pipeline:
        if not isinstance(stage, dict) or len(stage) != 1:
            raise HTTPException(422, "Each pipeline stage is one {\"$stage\": ...} object")
        (name, spec), = stage.items()
        if name in ("$out", "$merge"):
            raise HTTPException(403, f"{name} writes into a collection: Hippo admins only")
        if name in ("$lookup", "$graphLookup", "$unionWith"):
            target = spec if isinstance(spec, str) else spec.get("from", spec.get("coll", "")) if isinstance(spec, dict) else ""
            if not isinstance(target, str) or (isinstance(spec, dict) and "db" in spec):
                raise HTTPException(403, f"{name} reads only collections in the same database")
            if target.startswith("system."):
                raise HTTPException(403, "system collections are MongoDB's own")
            if isinstance(spec, dict):
                check_pipeline(spec.get("pipeline", []))
        if name == "$facet" and isinstance(spec, dict):
            for sub in spec.values():
                check_pipeline(sub)


@router.post(COLL + "/aggregate")
def aggregate(db: str, coll: str, body: Aggregate, request: Request, me=READ):
    """Read pipelines give at most 1000 documents (and about 32 MB). Admins' pipelines may end in $out or $merge,
    which is logged."""
    return aggregated(db, coll, body, request, me)


def aggregated(db, coll, body: Aggregate, request, me, cap=None):
    c, pipeline = collection(db, coll), ejson(body.pipeline)
    if me["level"] != "admin" or me.get("app"):
        check_pipeline(pipeline)
    kw = {"maxTimeMS": MAX_MS} if body.allow_disk_use is None else {"maxTimeMS": MAX_MS, "allowDiskUse": body.allow_disk_use}
    writes = [k for s in pipeline if isinstance(s, dict) for k in s if k in ("$out", "$merge")]
    if writes:
        with changed(me, request) as changes:
            changes(f"mongo aggregate {writes[0]}", f"{db}.{coll}", brief(pipeline))
            c.aggregate(pipeline, **kw).close()
        return out({"documents": [], "more": False})
    return page(c.aggregate(pipeline, batchSize=TOOL_BATCH if cap else MAX_DOCS + 1, **kw), MAX_DOCS, cap)


# Changing documents --------------------------------------------------------------------------

@router.post(COLL + "/documents", status_code=201)
def insert_documents(db: str, coll: str, request: Request, body: dict | list = Body(...), me=WRITE):
    """One document (an object) or several (an array); _id is made for documents without one."""
    c, docs = collection(db, coll), ejson(body if isinstance(body, list) else [body])
    if not docs or not all(isinstance(d, dict) for d in docs):
        raise HTTPException(422, "Send a document (a JSON object) or a list of them")
    for d in docs:
        d.setdefault("_id", ObjectId())      # so the log row, written first, has every _id
        bson.encode(d, codec_options=c.codec_options)   # a value BSON can't hold fails here, before any batch went in
    with changed(me, request) as changes, time_limit():
        changes(f"mongo insert {len(docs)}", f"{db}.{coll}", documents(docs))
        try:
            ids = c.insert_many(docs).inserted_ids
        except BulkWriteError as e:          # in order: the documents before the bad one went in
            n = e.details.get("nInserted", 0)
            changes.done(f"{n} went in, then it stopped") if n else changes.drop()
            raise
    return out({"inserted_id": ids[0]} if isinstance(body, dict) else {"inserted_ids": ids}, 201)


@router.put(COLL + "/documents/{id:path}")
def replace_document(db: str, coll: str, id: str, request: Request, body: dict = Body(...), id_type: IdType = "auto",
                     upsert: bool = False, me=WRITE):
    """Replaces the document; with upsert=true, adds it with this _id if there is none."""
    c, key = collection(db, coll), doc_id(id, id_type)
    doc = a_document(ejson(body), "The document")
    if doc.pop("_id", key) != key:
        raise HTTPException(422, "The body's _id is not the one in the address")
    if any(k.startswith("$") for k in doc):
        raise HTTPException(422, "A whole document has no update operators: to change some fields, use PATCH")
    with changed(me, request) as changes, time_limit():
        changes("mongo replace 1", f"{db}.{coll}", documents([{"_id": key, **doc}]))
        r = c.replace_one({"_id": key}, doc, upsert=upsert)
        if r.upserted_id is not None:
            changes.done("there was none, so it was added")
        elif not r.matched_count:
            changes.drop()
    if not r.matched_count and r.upserted_id is None:
        raise HTTPException(404, f"No document {id} in {db}.{coll} (upsert=true adds it)")
    created = r.upserted_id is not None
    return out({"_id": key, "created": created}, 201 if created else 200)


def update_spec(body):
    """{"$set": ..., "$inc": ...} as it is; plain fields mean $set; a list is an update pipeline."""
    if not body:
        raise HTTPException(422, "Nothing to change")
    if isinstance(body, list) or all(k.startswith("$") for k in body):
        return body
    if any(k.startswith("$") for k in body):
        raise HTTPException(422, "Use either update operators ($set, $inc ...) or plain fields, not both")
    return {"$set": body}


@router.patch(COLL + "/documents/{id:path}")
def update_document(db: str, coll: str, id: str, request: Request, body: dict | list = Body(...),
                    id_type: IdType = "auto", me=WRITE):
    c, key, update = collection(db, coll), doc_id(id, id_type), update_spec(ejson(body))
    with changed(me, request) as changes, time_limit():
        changes("mongo update 1", f"{db}.{coll}", brief({"_id": key, "update": update}))
        r = c.update_one({"_id": key}, update)
        changes.done() if r.modified_count else changes.drop()
    if not r.matched_count:
        raise HTTPException(404, f"No document {id} in {db}.{coll}")
    return {"matched": r.matched_count, "modified": r.modified_count}


@router.delete(COLL + "/documents/{id:path}")
def delete_document(db: str, coll: str, id: str, request: Request, id_type: IdType = "auto", me=WRITE):
    c, key = collection(db, coll), doc_id(id, id_type)
    with changed(me, request) as changes, time_limit():
        changes("mongo delete 1", f"{db}.{coll}", brief({"_id": key}))
        r = c.delete_one({"_id": key})
        changes.done() if r.deleted_count else changes.drop()
    if not r.deleted_count:
        raise HTTPException(404, f"No document {id} in {db}.{coll}")
    return {"deleted": 1}


class Update(BaseModel):
    filter: dict                 # required: {} means every document
    update: dict | list
    many: bool = False
    upsert: bool = False
    array_filters: list | None = None


@router.post(COLL + "/update")
def update_documents(db: str, coll: str, body: Update, request: Request, me=WRITE):
    c, f, update = collection(db, coll), ejson(body.filter), update_spec(ejson(body.update))
    with changed(me, request) as changes, time_limit():
        changes("mongo update many" if body.many else "mongo update 1", f"{db}.{coll}",
                brief({"filter": f, "update": update, "many": body.many, "upsert": body.upsert}))
        r = (c.update_many if body.many else c.update_one)(f, update, upsert=body.upsert,
                                                              array_filters=ejson(body.array_filters))
        if r.upserted_id is not None:
            changes.done("none matched, so one was added")
        elif not r.modified_count:
            changes.drop()
        else:
            changes.done(f"{r.modified_count} changed" if body.many else None)
    return out({"matched": r.matched_count, "modified": r.modified_count, "upserted_id": r.upserted_id})


class Delete(BaseModel):
    filter: dict                 # required: {} with many deletes every document
    many: bool = False


@router.post(COLL + "/delete")
def delete_documents(db: str, coll: str, body: Delete, request: Request, me=WRITE):
    c, f = collection(db, coll), ejson(body.filter)
    with changed(me, request) as changes, time_limit():
        changes("mongo delete many" if body.many else "mongo delete 1", f"{db}.{coll}",
                brief({"filter": f, "many": body.many}))
        r = (c.delete_many if body.many else c.delete_one)(f)
        if not r.deleted_count:
            changes.drop()
        else:
            changes.done(f"{r.deleted_count} deleted" if body.many else None)
    return {"deleted": r.deleted_count}


# Errors --------------------------------------------------------------------------------------

def error(request, e):
    """MongoDB's refusals as clear HTTP answers; connection trouble never shows hosts or logins."""
    details = getattr(e, "details", None) or {}
    first = (details.get("writeErrors") or [details])[0]
    code = first.get("code")
    if isinstance(e, (ServerSelectionTimeoutError, ConfigurationError)) or code == 18 or \
            (isinstance(e, ConnectionFailure) and not getattr(e, "timeout", False)):
        log.error("MongoDB unreachable or refused Hippo's login on %s %s: %s", request.method, request.url.path, e)
        return JSONResponse({"detail": "MongoDB is not reachable"}, 503)
    if getattr(e, "timeout", False):
        return JSONResponse({"detail": "MongoDB took longer than 60 s and stopped" + (
            "" if request.method == "GET" else ". If this was a change, part of it may have happened: "
                                               "hippo.change_log says what was tried")}, 504)
    body = {"detail": first.get("errmsg") or str(e)}
    if "nInserted" in details:
        body["inserted"] = details["nInserted"]
    # 11000 duplicate key, 48 namespace exists; 26 namespace not found, 27 index not found; 13 not allowed
    status = (409 if code in (11000, 48) or isinstance(e, CollectionInvalid) else 404 if code in (26, 27)
              else 403 if code == 13 else 422)
    return JSONResponse(body, status)


ERRORS = (PyMongoError, BSONError)


# The Hippo connector's mongo tool: the same code, levels and change log as the REST API --------------------

def db_coll(a):
    return arg(a, "db"), arg(a, "collection")


def writes(a):
    return any(isinstance(s, dict) and {"$out", "$merge"} & s.keys() for s in a.get("pipeline") or [])


ACTIONS = {    # name: (level, run(me, notes, args), changes(args) for a read-level action that may change something)
    "databases": ("read", lambda me, n, a: databases(me=me), None),
    "collections": ("read", lambda me, n, a: collections(arg(a, "db"), me=me), None),
    "indexes": ("read", lambda me, n, a: indexes(*db_coll(a), me=me), None),
    "find": ("read", lambda me, n, a: find(
        *db_coll(a), Find(**pick(a, "filter", "projection", "sort", "skip", "limit")), TOOL_BYTES), None),
    "get": ("read", lambda me, n, a: get_document(*db_coll(a), json.dumps(arg(a, "id")), "json", me=me), None),
    "count": ("read", lambda me, n, a: count_documents(*db_coll(a), Count(**pick(a, "filter")), me=me), None),
    "distinct": ("read", lambda me, n, a: distinct(*db_coll(a), Distinct(key=arg(a, "key"), **pick(a, "filter")),
                                                   me=me), None),
    "aggregate": ("read", lambda me, n, a: aggregated(
        *db_coll(a), Aggregate(pipeline=arg(a, "pipeline"), **pick(a, "allow_disk_use")), n, me, TOOL_BYTES), writes),
    "insert": ("write", lambda me, n, a: insert_documents(*db_coll(a), n, arg(a, "document"), me=me), None),
    "replace": ("write", lambda me, n, a: replace_document(
        *db_coll(a), json.dumps(arg(a, "id")), n, arg(a, "document"), "json", bool(a.get("upsert")), me=me), None),
    "update": ("write", lambda me, n, a: update_documents(
        *db_coll(a), Update(**pick(a, "filter", "update", "many", "upsert", "array_filters")), n, me=me), None),
    "delete": ("write", lambda me, n, a: delete_documents(*db_coll(a), Delete(**pick(a, "filter", "many")), n,
                                                          me=me), None),
    "create_collection": ("admin", lambda me, n, a: create_collection(
        arg(a, "db"), NewCollection(name=arg(a, "name"), **pick(a, "options")), n, me=me), None),
    "rename_collection": ("admin", lambda me, n, a: rename_collection(
        *db_coll(a), Rename(name=arg(a, "name"), **pick(a, "drop_target")), n, me=me), None),
    "drop_collection": ("admin", lambda me, n, a: drop_collection(*db_coll(a), n, me=me), None),
    "drop_database": ("admin", lambda me, n, a: drop_database(arg(a, "db"), n, me=me), None),
    "create_index": ("admin", lambda me, n, a: create_index(
        *db_coll(a), NewIndex(keys=arg(a, "keys"), **pick(a, "options")), n, me=me), None),
    "drop_index": ("admin", lambda me, n, a: drop_index(*db_coll(a), arg(a, "name"), n, me=me), None),
    "command": ("admin", lambda me, n, a: command(arg(a, "db"), n, arg(a, "command"), me=me), None),
}

TOOL = {"name": "mongo", "description": (
    "MongoDB in Hippo, by your Hippo level. read: databases, collections, indexes, find, get, count, distinct, "
    "aggregate. write: also insert, replace, update, delete, in collections that exist. admin: also "
    "create_collection, rename_collection, drop_collection, drop_database, create_index, drop_index, and command "
    "(any MongoDB command, on any database). Values are MongoDB Extended JSON: {\"$oid\": \"...\"}, "
    "{\"$date\": \"2026-12-01T00:00:00Z\"}. Changes are saved at once, with no preview: they name the agent and go "
    "in hippo.change_log. find and aggregate give at most 1000 documents and about 1 MB a call; more: true means "
    "there are more (page with skip and limit)."),
    "inputSchema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "db": {"type": "string"}, "collection": {"type": "string"},
        "filter": {"type": "object", "description": "find, count, distinct; update and delete need it ({} = every document)"},
        "projection": {"type": "object"}, "sort": {"type": "object", "description": "{\"field\": 1 or -1}"},
        "skip": {"type": "integer"}, "limit": {"type": "integer", "description": "find: 1-1000, 100 if left out"},
        "id": {"description": "get, replace: the document's _id as Extended JSON ({\"$oid\": \"...\"} for an ObjectId)"},
        "document": {"description": "insert: a document or a list of them; replace: the whole new document"},
        "update": {"description": "update: {\"$set\": {...}, \"$inc\": {...}}, plain fields (meaning $set), or a pipeline"},
        "many": {"type": "boolean", "description": "update, delete: every match, not just the first"},
        "upsert": {"type": "boolean", "description": "update, replace: add it when nothing matches"},
        "array_filters": {"type": "array"},
        "key": {"type": "string", "description": "distinct: the field"},
        "pipeline": {"type": "array", "description": "aggregate: the stages ($out and $merge: admins)"},
        "name": {"type": "string", "description": "create_collection, rename_collection: the (new) name; drop_index: the index's"},
        "options": {"type": "object", "description": "create_collection: MongoDB's create options; create_index: unique, name ..."},
        "keys": {"type": "object", "description": "create_index: {\"field\": 1}"},
        "drop_target": {"type": "boolean", "description": "rename_collection: replace a collection already at the name"},
        "command": {"type": "object", "description": "command: the command document, its name first"},
        "reason": {"type": "string", "description": "Why, in one sentence: it goes in the change log"},
        "books_note": {"type": "string", "description": "The Books note that records the decision, if there is one"},
        **connector.AGENT},
        "required": ["action"]}}
BUSY = Busy("MongoDB", 4)


def tool(me, args):
    return run_tool(me, args, ACTIONS, BUSY, ERRORS, error)


TOOLS.append(TOOL)
MORE_TOOLS["mongo"] = tool
