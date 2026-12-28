import os
from urllib.parse import urlparse
from fastapi import HTTPException
from core import db, iso

_app_url = {"v": None}


async def remember_origin(origin, host):
    if not origin or not host or not origin.startswith("https://"):
        return
    if (urlparse(origin).hostname or "") != host.split(":")[0] or origin == _app_url["v"]:
        return
    _app_url["v"] = origin.rstrip("/")
    await db.settings.update_one({"id": "app_url"}, {"$set": {"value": _app_url["v"], "at": iso()}}, upsert=True)


async def app_url():
    if os.environ.get("APP_URL"):
        return os.environ["APP_URL"].rstrip("/")
    if not _app_url["v"]:
        s = await db.settings.find_one({"id": "app_url"}, {"_id": 0})
        _app_url["v"] = s and s["value"]
    if not _app_url["v"]:
        raise HTTPException(503, "App address not known yet. Open the app in a browser once, then try again.")
    return _app_url["v"]
