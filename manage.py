"""RC.EVA911 administration commands.

  python manage.py set-password EMAIL          Set a user's password (prompts securely). Works for Super Admin.
  python manage.py migrate-files [--from emergent]  Copy every stored file into the current STORAGE_BACKEND (same paths).
  python manage.py check-files                 Verify every file referenced in the database exists in storage.
  python manage.py export-json DIR             Export all collections to DIR as MongoDB Extended JSON.
  python manage.py import-json DIR             Import collections from DIR (skips documents that already exist).
"""
import asyncio
import getpass
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

from bson import json_util  # noqa: E402
from core import db, iso  # noqa: E402
from auth_core import check_policy, hash_pw  # noqa: E402
import storage  # noqa: E402


async def file_paths():
    paths = set()
    async for f in db.files.find({}, {"_id": 0, "storage_path": 1}):
        paths.add(f.get("storage_path"))
    async for c in db.companies.find({"logo_path": {"$type": "string"}}, {"_id": 0, "logo_path": 1}):
        paths.add(c["logo_path"])
    async for ld in db.loads.find({"rc_versions.0": {"$exists": True}}, {"_id": 0, "rc_versions": 1}):
        for v in ld["rc_versions"]:
            paths.update([v.get("path"), v.get("signed_path")])
    return sorted(p for p in paths if p)


async def set_password(email):
    u = await db.users.find_one({"email": email.strip().lower()}, {"_id": 0})
    if not u:
        sys.exit(f"No user with email {email}. They can register first, or be invited by a company administrator.")
    pw = sys.stdin.readline().strip() if not sys.stdin.isatty() else getpass.getpass("New password: ")
    if sys.stdin.isatty() and pw != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match")
    try:
        check_policy(pw)
    except Exception as e:
        sys.exit(getattr(e, "detail", str(e)))
    await db.users.update_one({"user_id": u["user_id"]}, {"$set": {"password_hash": hash_pw(pw), "password_changed_at": iso(), "email_verified": True,
                                                                  "failed_attempts": 0, "locked": False, "lock_reason": None}})
    await db.user_sessions.delete_many({"user_id": u["user_id"]})
    print(f"Password set for {u['email']}. All existing sessions were signed out.")


async def migrate_files(source):
    target = storage.backend()
    if source == target:
        sys.exit("Source and target storage are the same")
    ok = skipped = failed = 0
    for p in await file_paths():
        try:
            storage.get_sync(p)
            skipped += 1
            continue
        except Exception:
            pass
        try:
            data, ct = storage.get_sync(p, source)
            storage.put_sync(p, data, ct)
            if len(storage.get_sync(p)[0]) != len(data):
                raise IOError("size mismatch after copy")
            ok += 1
        except Exception as e:
            failed += 1
            print(f"FAILED {p}: {e}")
    print(f"Copied {ok}, already present {skipped}, failed {failed} (target: {target})")


async def check_files():
    missing = 0
    paths = await file_paths()
    for p in paths:
        try:
            storage.get_sync(p)
        except Exception:
            missing += 1
            print(f"MISSING {p}")
    print(f"{len(paths) - missing}/{len(paths)} files present in {storage.backend()} storage")
    if missing:
        sys.exit(1)


async def export_json(out):
    d = Path(out)
    d.mkdir(parents=True, exist_ok=True)
    for name in sorted(await db.list_collection_names()):
        docs = await db[name].find({}).to_list(None)
        (d / f"{name}.json").write_text(json_util.dumps(docs, json_options=json_util.CANONICAL_JSON_OPTIONS))
        print(f"{name}: {len(docs)}")


async def import_json(src):
    for f in sorted(Path(src).glob("*.json")):
        docs = json_util.loads(f.read_text())
        added = 0
        for doc in docs:
            if not await db[f.stem].find_one({"_id": doc["_id"]}, {"_id": 1}):
                await db[f.stem].insert_one(doc)
                added += 1
        print(f"{f.stem}: {added} imported, {len(docs) - added} already present")


def main():
    a = sys.argv[1:]
    cmds = {"set-password": lambda: set_password(a[1]), "migrate-files": lambda: migrate_files(a[2] if len(a) > 2 and a[1] == "--from" else "emergent"),
            "check-files": check_files, "export-json": lambda: export_json(a[1]), "import-json": lambda: import_json(a[1])}
    if not a or a[0] not in cmds:
        print(__doc__)
        sys.exit(1)
    asyncio.run(cmds[a[0]]())


if __name__ == "__main__":
    main()
