import hashlib
import re
import secrets
from datetime import timedelta
from html import escape

import bcrypt
from fastapi import HTTPException

from core import db, iso, now, parse_dt

PW_RULE = "Password must be 10-128 characters and include at least one letter and one number."
TTL = {"verify": timedelta(hours=24), "reset": timedelta(minutes=30), "invite": timedelta(hours=72)}


def check_policy(pw):
    if not pw or not (10 <= len(pw) <= 128) or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        raise HTTPException(422, PW_RULE)


def hash_pw(pw):
    return bcrypt.hashpw(pw.encode()[:72], bcrypt.gensalt(rounds=12)).decode()


def verify_pw(pw, hashed):
    return bool(hashed) and bcrypt.checkpw((pw or "").encode()[:72], hashed.encode())


def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_token(user_id, kind):
    token = secrets.token_urlsafe(32)
    await db.auth_tokens.update_many({"user_id": user_id, "kind": {"$in": [kind, "invite"] if kind == "reset" else [kind]}, "used": False}, {"$set": {"used": True}})
    await db.auth_tokens.insert_one({"hash": _h(token), "user_id": user_id, "kind": kind, "used": False, "created_at": iso(), "expires_at": iso(now() + TTL[kind])})
    return token


async def consume_token(token, kinds):
    t = await db.auth_tokens.find_one({"hash": _h(token or ""), "kind": {"$in": kinds}, "used": False}, {"_id": 0})
    if not t or parse_dt(t["expires_at"]) < now():
        raise HTTPException(400, "This link is invalid or has expired. Request a new one.")
    await db.auth_tokens.update_one({"hash": t["hash"]}, {"$set": {"used": True, "used_at": iso()}})
    return t
