"""The object store (a Railway bucket, S3-compatible), at /api/v1/storage, by the person's Hippo level.

- read: list objects and folders, read an object's details, download it, get a download link.
- write: also upload, copy, move and delete objects, and get upload links.
- admin: also delete whole folders and set the bucket's CORS rules (for browsers uploading through links).
Downloads through Hippo always come as attachments, never shown as a page: an uploaded web page must never run on
Hippo's own address. Links (presign) go straight to the bucket and cost Hippo no traffic: use them for big files.
Every change goes in hippo.change_log under the person (hippo.changed).
"""
import asyncio
import base64
import io
import json
import logging
import mimetypes
import tempfile
from datetime import timezone
from email.utils import format_datetime
from typing import Literal
from urllib.parse import quote

import anyio
import boto3
from boto3.exceptions import Boto3Error
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import connector
from .hippo import (ADMIN, MORE_TOOLS, READ, TOOLS, WRITE, Busy, arg, busy_limited, changed, inside, need, once, pick,
                    run_tool)
from .settings import S

router = APIRouter(prefix="/api/v1/storage", route_class=busy_limited("The object store", 8))
log = logging.getLogger("bomtree")
MAX_UPLOAD = 100 << 20           # through Hippo; bigger files go up through an upload link, straight to the bucket
# Links work without signing in until they expire, even after the person is switched off: kept short
LINK_SECONDS = {"GET": 86400, "PUT": 3600}
# one streamed PUT: boto3's default sends 8 MB parts, up to 10 read into memory on 10 threads (+107 MB for 100 MB)
UPLOAD = TransferConfig(multipart_threshold=MAX_UPLOAD + 1)


@once
def s3():
    if not (S.S3_ENDPOINT and S.S3_BUCKET and S.S3_KEY_ID and S.S3_SECRET):
        raise HTTPException(503, "Object storage is not set up on this server yet (AWS_* variables)")
    return boto3.session.Session().client(
        "s3", endpoint_url=S.S3_ENDPOINT, region_name=S.S3_REGION, aws_access_key_id=S.S3_KEY_ID,
        aws_secret_access_key=S.S3_SECRET,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path" if S.S3_URL_STYLE == "path" else "virtual"},
                      # newer SDKs put CRC checksums on every upload; S3-compatible stores may refuse them
                      request_checksum_calculation="when_required", response_checksum_validation="when_required",
                      connect_timeout=5, read_timeout=60, retries={"mode": "standard", "max_attempts": 3}))


def valid(key):
    if not key or "\x00" in key:
        raise HTTPException(422, "Give the object's key (no NUL characters)")
    return key


def head(key):
    return s3().head_object(Bucket=S.S3_BUCKET, Key=valid(key))


def attachment(key):
    return f"attachment; filename*=UTF-8''{quote(key.rsplit('/', 1)[-1])}"


def headers(o, key):
    """An object's details as headers. Always an attachment, so nothing uploaded ever runs as a page here."""
    return {"Content-Type": o.get("ContentType") or "application/octet-stream", "Content-Length": str(o["ContentLength"]),
            "ETag": o["ETag"], "Last-Modified": format_datetime(o["LastModified"].astimezone(timezone.utc), usegmt=True),
            "Content-Disposition": attachment(key), "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "private, no-store"}


@router.get("/objects")
def list_objects(prefix: str = "", delimiter: str = "", limit: int = Query(1000, ge=1, le=1000), token: str = "",
                 me=READ):
    """A page of objects in key order. With delimiter=/ the next level's folders come apart, as folders.
    next is the token for the following page (null on the last)."""
    inside(me, prefix, folder=True)
    kw = {"Bucket": S.S3_BUCKET, "Prefix": prefix, "MaxKeys": limit}
    if delimiter:
        kw["Delimiter"] = delimiter
    if token:
        kw["ContinuationToken"] = token
    r = s3().list_objects_v2(**kw)
    return {"objects": [{"key": o["Key"], "size": o["Size"], "modified": o["LastModified"], "etag": o["ETag"].strip('"')}
                        for o in r.get("Contents", [])],
            "folders": [p["Prefix"] for p in r.get("CommonPrefixes", [])],
            "next": r.get("NextContinuationToken")}


@router.head("/objects/{key:path}")
def object_details(key: str, me=READ):
    return Response(headers=headers(head(key), key))


# Downloads and uploads are off the busy-limited route class: a slow or stalled client holds no thread, so they
# take a slot only while they use one (each chunk read from the bucket; the upload to it once the file is in).
files = APIRouter()
RECEIVING = asyncio.Semaphore(8)     # uploads whose files are still arriving: 1 MB of memory each, then disk
OVER = "Over 100 MB: upload it through a link (POST /api/v1/storage/presign, method PUT), straight to the bucket"


@files.get("/objects/{key:path}")
async def download(key: str, me=READ):
    Route = router.route_class
    async with Route.take():
        o = await run_in_threadpool(s3().get_object, Bucket=S.S3_BUCKET, Key=valid(key))
    body = o["Body"]

    async def chunks():
        try:
            while True:
                async with Route.slots:     # waits for a slot (never 503 halfway through a file)
                    chunk = await run_in_threadpool(body.read, 1 << 20)
                if not chunk:
                    return
                yield chunk
        finally:
            body.close()
    return StreamingResponse(chunks(), headers=headers(o, key))


@files.put("/objects/{key:path}")
async def upload(key: str, request: Request, me=WRITE):
    """The body is the file as it is (curl -T file), stored with its Content-Type: 201, or 200 when it replaced
    an object already at the key. At most 100 MB, arriving within 15 minutes; bigger files go up through an
    upload link (presign)."""
    valid(key)
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_UPLOAD:
        raise HTTPException(413, OVER)
    if RECEIVING.locked():
        raise HTTPException(503, "Too many uploads are arriving at once. Try again in a few seconds.",
                            headers={"Retry-After": "5"})
    ctype = request.headers.get("content-type") or mimetypes.guess_type(key)[0] or "application/octet-stream"
    async with RECEIVING:
        with tempfile.SpooledTemporaryFile(1 << 20) as f:
            try:
                with anyio.fail_after(900):
                    async for chunk in request.stream():
                        if f.tell() + len(chunk) > MAX_UPLOAD:
                            raise HTTPException(413, OVER)
                        f.write(chunk)
            except TimeoutError:
                raise HTTPException(408, "The file took over 15 minutes to arrive: send big files through an "
                                         "upload link") from None
            size = f.tell()
            f.seek(0)
            async with router.route_class.take():
                replaced = await run_in_threadpool(put, me, request, key, f, size, ctype)
    return JSONResponse({"key": key, "size": size, "content_type": ctype, "replaced": replaced}, 200 if replaced else 201)


router.include_router(files)


def existing(key):
    """What is at the key now, for the log: the bucket keeps no old versions."""
    try:
        return head(key)
    except ClientError as e:
        if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return None
        raise


def was(o):
    return f"; replaced {o['ContentLength']} bytes, ETag {o['ETag']}" if o else ""


def put(me, request, key, f, size, ctype):
    client, old = s3(), existing(key)
    with changed(me, request) as changes:
        changes("storage replace" if old else "storage put", key, f"{size} bytes, {ctype}{was(old)}")
        client.upload_fileobj(f, S.S3_BUCKET, key, ExtraArgs={"ContentType": ctype}, Config=UPLOAD)
    return old is not None


@router.delete("/objects/{key:path}")
def delete(key: str, request: Request, me=WRITE):
    o = head(key)
    with changed(me, request) as changes:
        changes("storage delete", key, f"{o['ContentLength']} bytes, ETag {o['ETag']}")
        s3().delete_object(Bucket=S.S3_BUCKET, Key=key)
    return {"deleted": key}


class Copy(BaseModel):
    source: str
    target: str
    move: bool = False


@router.post("/copy")
def copy(body: Copy, request: Request, me=WRITE):
    """Copies an object to another key (replacing what is there), or moves it: copy, then delete the source.
    ponytail: one CopyObject call, so 5 GB at most; a multipart copy if bigger files ever need moving."""
    inside(me, body.source, body.target)
    if valid(body.target) == body.source:
        raise HTTPException(422, "The target must be another key")
    size, old = head(body.source)["ContentLength"], existing(body.target)
    with changed(me, request) as changes:
        changes("storage copy", f"{body.source} -> {body.target}", f"{size} bytes{was(old)}")
        s3().copy_object(Bucket=S.S3_BUCKET, Key=body.target, CopySource={"Bucket": S.S3_BUCKET, "Key": body.source})
        changes.done()
        if body.move:
            changes("storage delete", body.source, f"{size} bytes, moved to {body.target}")
            s3().delete_object(Bucket=S.S3_BUCKET, Key=body.source)
    return {"moved" if body.move else "copied": body.target, "replaced": old is not None}


class Remove(BaseModel):
    keys: list[str] = []
    prefix: str = ""             # everything under it: a whole folder (admins)


@router.post("/delete")
def delete_many(body: Remove, request: Request, me=WRITE):
    if bool(body.keys) == bool(body.prefix):
        raise HTTPException(422, "Give either keys or a prefix")
    if body.prefix:
        need(me, "admin")
        inside(me, body.prefix, folder=True)
    inside(me, *body.keys)
    keys = body.keys or [o["Key"] for page in s3().get_paginator("list_objects_v2").paginate(Bucket=S.S3_BUCKET,
                                                                                              Prefix=body.prefix)
                         for o in page.get("Contents", [])]
    deleted, failed = 0, []
    with changed(me, request) as changes:
        for i in range(0, len(keys), 1000):                  # 1000 keys per call, S3's limit; a log row for each
            batch = keys[i:i + 1000]
            changes(f"storage delete {len(batch)}", body.prefix or f"{len(batch)} keys", "\n".join(batch))
            r = s3().delete_objects(Bucket=S.S3_BUCKET, Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True})
            errors = {e["Key"]: e.get("Message") or e.get("Code") for e in r.get("Errors", [])}
            failed += [{"key": k, "message": m} for k, m in errors.items()]
            deleted += len(batch) - len(errors)
            changes.done(f"{len(batch) - len(errors)} deleted; not deleted: {', '.join(errors)}" if errors else None)
    return {"deleted": deleted, "failed": failed}


class Link(BaseModel):
    key: str
    method: Literal["GET", "PUT"] = "GET"
    expires: int = Field(3600, ge=1)               # seconds: a day at most for GET, an hour for PUT
    content_type: str | None = None                # PUT: the upload must then send this Content-Type


@router.post("/presign")
def presign(body: Link, request: Request, me=READ):
    """A link straight to the bucket, usable without signing in until it expires (switching the person off does
    not stop it): GET downloads the object, as an attachment; PUT uploads the request body to the key (write)."""
    inside(me, body.key)
    if body.expires > LINK_SECONDS[body.method]:
        raise HTTPException(422, f"A {body.method} link lasts {LINK_SECONDS[body.method]} seconds at most")
    params = {"Bucket": S.S3_BUCKET, "Key": body.key}
    if body.method == "GET":
        head(body.key)
        # the bucket would show an uploaded web page as a page, on its own address: always a download
        params["ResponseContentDisposition"] = attachment(body.key)
        return {"url": s3().generate_presigned_url("get_object", Params=params, ExpiresIn=body.expires),
                "method": "GET", "expires_in": body.expires}
    need(me, "write")
    # the type is signed into the link, so a link for a .pdf can't put up a web page
    params["ContentType"] = ctype = body.content_type or mimetypes.guess_type(valid(body.key))[0] or "application/octet-stream"
    with changed(me, request) as changes:
        changes("storage upload link", body.key, f"valid {body.expires} s, {ctype}")
        url = s3().generate_presigned_url("put_object", Params=params, ExpiresIn=body.expires)
    return {"url": url, "method": "PUT", "expires_in": body.expires, "headers": {"Content-Type": ctype}}


@router.get("/cors")
def cors(me=READ):
    inside(me, "")                          # the bucket's own settings: no app's (403 for an app's token)
    try:
        return {"rules": s3().get_bucket_cors(Bucket=S.S3_BUCKET)["CORSRules"]}
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "NoSuchCORSConfiguration":
            return {"rules": []}
        raise


class Cors(BaseModel):
    rules: list[dict]            # S3 CORS rules: AllowedOrigins, AllowedMethods, AllowedHeaders, ExposeHeaders, MaxAgeSeconds


@router.put("/cors")
def set_cors(body: Cors, request: Request, me=ADMIN):
    """Replaces the bucket's CORS rules; no rules removes them."""
    inside(me, "")                          # the whole bucket's: no app's
    with changed(me, request) as changes:
        changes("storage cors", "bucket CORS rules", json.dumps(body.rules))
        if body.rules:
            s3().put_bucket_cors(Bucket=S.S3_BUCKET, CORSConfiguration={"CORSRules": body.rules})
        else:
            s3().delete_bucket_cors(Bucket=S.S3_BUCKET)
    return {"rules": body.rules}


def error(request, e):
    """The bucket's refusals as clear HTTP answers; nothing about keys or the endpoint is shown."""
    if isinstance(e, ClientError):
        err = e.response.get("Error", {})
        code, status = err.get("Code", ""), e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if code == "NoSuchBucket":
            log.error("object storage: the bucket in AWS_S3_BUCKET_NAME does not exist")
            return JSONResponse({"detail": "Object storage is not set up right on this server"}, 503)
        if code in ("NoSuchKey", "404", "NotFound") or status == 404:
            return JSONResponse({"detail": "No such object"}, 404)
        if status in (400, 409, 411, 412, 413, 416):
            return JSONResponse({"detail": err.get("Message") or code}, 422)
        log.error("object storage refused %s %s: %s %s", request.method, request.url.path, status, code)
        return JSONResponse({"detail": f"Object storage error: {code or status}"}, 502)
    if isinstance(e, ParamValidationError):
        return JSONResponse({"detail": str(e)}, 422)
    log.error("object storage failed on %s %s: %s", request.method, request.url.path, e)
    return JSONResponse({"detail": "Object storage is not reachable" if isinstance(e, BotoCoreError)
                         else "Object storage error"}, 503 if isinstance(e, BotoCoreError) else 502)


ERRORS = (ClientError, BotoCoreError, Boto3Error)


# The Hippo connector's storage tool: the same code, levels and change log as the REST API ------------------

MAX_INLINE = 1 << 20     # a file read or written inside a tool call; bigger ones go through links


def info(me, n, a):
    o = head(arg(a, "key"))
    return {"key": a["key"], "size": o["ContentLength"], "content_type": o.get("ContentType"),
            "etag": o["ETag"].strip('"'), "modified": o["LastModified"]}


def read_inline(me, n, a):
    key = valid(arg(a, "key"))
    o = s3().get_object(Bucket=S.S3_BUCKET, Key=key)
    with o["Body"] as body:
        if o["ContentLength"] > MAX_INLINE:
            raise HTTPException(422, "Over 1 MB: get a download link (action link) instead")
        data = body.read()
    try:
        return {"key": key, "size": len(data), "content_type": o.get("ContentType"), "text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"key": key, "size": len(data), "content_type": o.get("ContentType"),
                "base64": base64.b64encode(data).decode()}


def write_inline(me, n, a):
    key = valid(arg(a, "key"))
    if a.get("text") is not None:
        data = str(a["text"]).encode("utf-8")
    elif a.get("base64"):
        data = base64.b64decode(a["base64"], validate=True)
    else:
        raise HTTPException(422, "Give the file as text or base64")
    if len(data) > MAX_INLINE:
        raise HTTPException(422, "Over 1 MB: upload it through a link (action link, method PUT)")
    ctype = a.get("content_type") or mimetypes.guess_type(key)[0] or (
        "text/plain; charset=utf-8" if a.get("text") is not None else "application/octet-stream")
    replaced = put(me, n, key, io.BytesIO(data), len(data), ctype)
    return {"key": key, "size": len(data), "content_type": ctype, "replaced": replaced}


def delete_tool(me, n, a):
    if sum(bool(a.get(k)) for k in ("key", "keys", "prefix")) != 1:     # prefix is list's argument too: never a guess
        raise HTTPException(422, "Give one of key, keys or prefix")
    if a.get("key"):
        return delete(a["key"], n, me=me)
    return delete_many(Remove(**pick(a, "keys", "prefix")), n, me=me)


def cors_tool(me, n, a):
    if "rules" not in a:
        return cors(me=me)
    need(me, "admin")
    return set_cors(Cors(rules=a["rules"]), n, me=me)


ACTIONS = {    # name: (level, run(me, notes, args), changes(args) for a read-level action that may change something)
    "list": ("read", lambda me, n, a: list_objects(a.get("prefix") or "", a.get("delimiter") or "",
                                                   min(max(int(a.get("limit") or 1000), 1), 1000), a.get("token") or "",
                                                   me=me), None),
    "info": ("read", info, None),
    "read": ("read", read_inline, None),
    "link": ("read", lambda me, n, a: presign(Link(**pick(a, "key", "method", "expires", "content_type")), n, me=me),
             lambda a: a.get("method") == "PUT"),
    "write": ("write", write_inline, None),
    "copy": ("write", lambda me, n, a: copy(Copy(source=arg(a, "source"), target=arg(a, "target"),
                                                 move=bool(a.get("move"))), n, me=me), None),
    "delete": ("write", delete_tool, None),
    "cors": ("read", cors_tool, lambda a: "rules" in a),
}

TOOL = {"name": "storage", "description": (
    "Files in Hippo's object store (a private bucket), by your Hippo level. read: list, info, read (up to 1 MB, as "
    "text or base64), link (method GET: a download link, a day at most). write: also write (up to 1 MB, from text "
    "or base64), copy (move: true to move), delete (key, or keys), link (method PUT: an upload link, an hour at "
    "most; the uploader sends the headers it gives). admin: also delete a whole prefix and cors (rules sets them). "
    "Bigger files go through links. Changes are saved at once: they name the agent and go in hippo.change_log."),
    "inputSchema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "key": {"type": "string", "description": "the file's key, e.g. reports/2026/q4.pdf"},
        "prefix": {"type": "string", "description": "list: only keys starting with it; delete: everything under it (admins)"},
        "delimiter": {"type": "string", "description": "list: \"/\" to list one folder level"},
        "limit": {"type": "integer"}, "token": {"type": "string", "description": "list: next, from the page before"},
        "text": {"type": "string", "description": "write: the file's content as text"},
        "base64": {"type": "string", "description": "write: the file's content as base64"},
        "content_type": {"type": "string"},
        "method": {"type": "string", "enum": ["GET", "PUT"]},
        "expires": {"type": "integer", "description": "link: seconds"},
        "source": {"type": "string"}, "target": {"type": "string"}, "move": {"type": "boolean"},
        "keys": {"type": "array", "items": {"type": "string"}, "description": "delete: several keys"},
        "rules": {"type": "array", "items": {"type": "object"}, "description": "cors: the new rules ([] removes them)"},
        "reason": {"type": "string", "description": "Why, in one sentence: it goes in the change log"},
        "books_note": {"type": "string", "description": "The Books note that records the decision, if there is one"},
        **connector.AGENT},
        "required": ["action"]}}
BUSY = Busy("The object store", 4)


def tool(me, args):
    return run_tool(me, args, ACTIONS, BUSY, ERRORS, error)


TOOLS.append(TOOL)
MORE_TOOLS["storage"] = tool
