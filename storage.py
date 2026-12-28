import os
from pathlib import Path

import requests
from starlette.concurrency import run_in_threadpool

APP_NAME = "rceva911"
MIME_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif",
              "pdf": "application/pdf", "csv": "text/csv", "txt": "text/plain", "heic": "image/heic",
              "doc": "application/msword", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
              "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "zip": "application/zip"}
MAX_BYTES = 15 * 1024 * 1024


def backend():
    return (os.environ.get("STORAGE_BACKEND") or "local").lower()


def ext_of(filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return ext if ext in MIME_TYPES else "bin"


def _ctype(path):
    return MIME_TYPES.get(path.rsplit(".", 1)[-1].lower(), "application/octet-stream")


# ---------- local disk (default, self-hosted) ----------
def _local_path(path):
    root = Path(os.environ["STORAGE_DIR"]).resolve()
    p = (root / path).resolve()
    if root not in p.parents:
        raise ValueError("Invalid storage path")
    return p


def _local_put(path, data, content_type):
    p = _local_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, p)
    return {"path": path, "size": len(data)}


def _local_get(path):
    return _local_path(path).read_bytes(), _ctype(path)


# ---------- S3-compatible (MinIO, AWS S3, Cloudflare R2, Backblaze B2) ----------
def _s3():
    import boto3
    return boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT_URL") or None, region_name=os.environ.get("S3_REGION") or None,
                        aws_access_key_id=os.environ["S3_ACCESS_KEY"], aws_secret_access_key=os.environ["S3_SECRET_KEY"])


def _s3_put(path, data, content_type):
    _s3().put_object(Bucket=os.environ["S3_BUCKET"], Key=path, Body=data, ContentType=content_type)
    return {"path": path, "size": len(data)}


def _s3_get(path):
    o = _s3().get_object(Bucket=os.environ["S3_BUCKET"], Key=path)
    return o["Body"].read(), o.get("ContentType") or _ctype(path)


# ---------- Emergent object storage (development only, used by `manage.py migrate-files`) ----------
def _em_url():
    base = (os.environ.get("INTEGRATION_PROXY_URL") or "").strip() or "https://integrations.emergentagent.com"
    return base.rstrip("/") + "/objstore/api/v1/storage"


def _em_put(path, data, content_type):
    r = requests.put(f"{_em_url()}/objects/{path}", headers={"X-Storage-Key": os.environ["EMERGENT_STORAGE_KEY"], "Content-Type": content_type}, data=data, timeout=120)
    r.raise_for_status()
    return r.json()


def _em_get(path):
    r = requests.get(f"{_em_url()}/objects/{path}", headers={"X-Storage-Key": os.environ["EMERGENT_STORAGE_KEY"]}, timeout=60)
    r.raise_for_status()
    return r.content, r.headers.get("Content-Type", "application/octet-stream")


# ---------- MongoDB GridFS (files inside the database; ideal for free hosting without a persistent disk) ----------
_gfs = {}


def _grid():
    if "fs" not in _gfs:
        import gridfs
        from pymongo import MongoClient
        _gfs["fs"] = gridfs.GridFS(MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]], collection="stored_files")
    return _gfs["fs"]


def _grid_put(path, data, content_type):
    _grid().put(data, filename=path, content_type=content_type)
    return {"path": path, "size": len(data)}


def _grid_get(path):
    f = _grid().get_last_version(filename=path)
    return f.read(), getattr(f, "content_type", None) or _ctype(path)


BACKENDS = {"local": (_local_put, _local_get), "s3": (_s3_put, _s3_get), "emergent": (_em_put, _em_get), "gridfs": (_grid_put, _grid_get)}


def put_sync(path, data, content_type, name=None):
    return BACKENDS[name or backend()][0](path, data, content_type)


def get_sync(path, name=None):
    return BACKENDS[name or backend()][1](path)


async def put_object(path, data, content_type):
    return await run_in_threadpool(put_sync, path, data, content_type)


async def get_object(path):
    return await run_in_threadpool(get_sync, path)
