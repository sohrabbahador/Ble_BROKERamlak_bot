# backup_api.py
# پشتیبان ابری پنل مدیر (مشتریان، بازدیدها، معاملات، فایل‌ها، پروفایل، تنظیمات نمایش و باشگاه).
# - POST /crm/backup : ذخیره‌ی آخرین نسخه‌ی پنل (فقط با کلید CRM_API_KEY)
# - GET  /crm/backup?list=1 : فهرست نسخه‌های موجود
# - GET  /crm/backup?id=<شناسه> : دریافت یک نسخه (id=latest یعنی آخرین)
# هیچ متغیر محیطی جدیدی لازم نیست؛ همان CRM_API_KEY و همان MongoDB فعلی (مجموعه‌ی panel_backups).
# نسخه‌ی قدیمی‌تر هر ۶ ساعت یک بار (و هنگام کاهش ناگهانی اطلاعات) نگه داشته می‌شود؛ حداکثر ۲۰ نسخه.
import asyncio
import hmac
import json
import os
import time
import zlib

from fastapi import APIRouter, Request, Response

from config import db

router = APIRouter()

ALLOWED_ORIGINS = {"https://broker-amlak.ir", "https://www.broker-amlak.ir"}
MAX_RAW = 14 * 1024 * 1024        # حداکثر حجم خام یک نسخه
MAX_COMPRESSED = 15 * 1024 * 1024  # سقف سند MongoDB ۱۶ مگابایت است
KEEP_VERSIONS = 20
VERSION_EVERY = 6 * 3600 * 1000    # میلی‌ثانیه
COLLECTION = "panel_backups"


def _cors(request, methods):
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    origin = request.headers.get("origin", "")
    if origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
        headers["Access-Control-Allow-Methods"] = methods
        headers["Access-Control-Allow-Headers"] = "Content-Type, X-CRM-Key"
        headers["Access-Control-Max-Age"] = "600"
    return headers


def _json(request, payload, status=200, methods="GET, POST, OPTIONS"):
    return Response(content=json.dumps(payload, ensure_ascii=False), status_code=status,
                    media_type="application/json", headers=_cors(request, methods))


def _auth_error(request):
    key = os.getenv("CRM_API_KEY", "").strip()
    if not key:
        return _json(request, {"ok": False, "error": "crm disabled"}, 503)
    supplied = request.headers.get("x-crm-key", "")
    if not hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8")):
        return _json(request, {"ok": False, "error": "unauthorized"}, 401)
    return None


def _count(snapshot):
    """تعداد رکوردهای مهم (مشتری، بازدید، معامله، فایل دستی)؛ فقط برای تشخیص کاهش ناگهانی."""
    app = snapshot.get("app") if isinstance(snapshot, dict) else None
    if not isinstance(app, dict):
        return 0
    total = 0
    for key in ("cus", "vis", "deals"):
        value = app.get(key)
        if isinstance(value, list):
            total += len(value)
    files = app.get("files")
    if isinstance(files, list):
        total += len([f for f in files if isinstance(f, dict) and not f.get("bk")])
    return total


def _valid(snapshot):
    if not isinstance(snapshot, dict):
        return False
    app = snapshot.get("app")
    if not isinstance(app, dict):
        return False
    for key in ("files", "cus", "vis", "deals"):
        if key in app and not isinstance(app[key], list):
            return False
    return isinstance(app.get("files"), list) or isinstance(app.get("cus"), list)


def store_snapshot(col, snapshot, keep=False, now_ms=None):
    """نسخه‌ی تازه را ذخیره می‌کند. نسخه‌ی قبلی در صورت لزوم به‌عنوان یک نسخه‌ی قدیمی نگه داشته می‌شود."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    raw = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_RAW:
        return {"ok": False, "error": "too large"}, 413
    packed = zlib.compress(raw, 6)
    if len(packed) > MAX_COMPRESSED:
        return {"ok": False, "error": "too large"}, 413
    count = _count(snapshot)

    old = col.find_one({"_id": "latest"})
    if old:
        last_ver = list(col.find({"_id": {"$ne": "latest"}}, {"t": 1}).sort("t", -1).limit(1))
        last_ver_t = last_ver[0].get("t", 0) if last_ver else 0
        shrank = (old.get("count", 0) >= 5) and (count < old.get("count", 0) * 0.5)
        if keep or shrank or (now_ms - last_ver_t) >= VERSION_EVERY:
            version = dict(old)
            version["_id"] = "v-%d" % int(old.get("t", now_ms))
            col.replace_one({"_id": version["_id"]}, version, upsert=True)

    col.replace_one({"_id": "latest"},
                    {"_id": "latest", "t": now_ms, "size": len(raw), "count": count, "data": packed},
                    upsert=True)

    versions = list(col.find({"_id": {"$ne": "latest"}}, {"t": 1}).sort("t", -1))
    stale = [v["_id"] for v in versions[KEEP_VERSIONS:]]
    if stale:
        col.delete_many({"_id": {"$in": stale}})
    return {"ok": True, "t": now_ms, "size": len(raw), "count": count}, 200


def list_snapshots(col):
    items = []
    latest = col.find_one({"_id": "latest"}, {"t": 1, "size": 1, "count": 1})
    if latest:
        items.append({"id": "latest", "t": latest.get("t", 0), "size": latest.get("size", 0), "count": latest.get("count", 0)})
    for doc in col.find({"_id": {"$ne": "latest"}}, {"t": 1, "size": 1, "count": 1}).sort("t", -1):
        items.append({"id": doc["_id"], "t": doc.get("t", 0), "size": doc.get("size", 0), "count": doc.get("count", 0)})
    return items


def read_snapshot(col, snap_id):
    doc = col.find_one({"_id": snap_id})
    if not doc or not doc.get("data"):
        return None
    return {"id": doc["_id"], "t": doc.get("t", 0), "snapshot": json.loads(zlib.decompress(bytes(doc["data"])).decode("utf-8"))}


@router.options("/crm/backup")
async def crm_backup_options(request: Request):
    return Response(status_code=204, headers=_cors(request, "GET, POST, OPTIONS"))


@router.post("/crm/backup")
async def crm_backup_save(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_RAW + 4096:
        return _json(request, {"ok": False, "error": "too large"}, 413)
    try:
        body = await request.body()
        if len(body) > MAX_RAW + 4096:
            return _json(request, {"ok": False, "error": "too large"}, 413)
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return _json(request, {"ok": False, "error": "bad request"}, 400)
    snapshot = payload.get("snapshot") if isinstance(payload, dict) else None
    if not _valid(snapshot):
        return _json(request, {"ok": False, "error": "invalid snapshot"}, 400)
    keep = bool(payload.get("keep"))
    try:
        result, status = await asyncio.to_thread(store_snapshot, db[COLLECTION], snapshot, keep)
    except Exception as exc:
        print("Backup save error:", repr(exc))
        return _json(request, {"ok": False, "error": "save failed"}, 500)
    return _json(request, result, status)


@router.get("/crm/backup")
async def crm_backup_read(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        if request.query_params.get("list"):
            items = await asyncio.to_thread(list_snapshots, db[COLLECTION])
            return _json(request, {"ok": True, "items": items})
        snap_id = str(request.query_params.get("id") or "latest")[:64]
        found = await asyncio.to_thread(read_snapshot, db[COLLECTION], snap_id)
    except Exception as exc:
        print("Backup read error:", repr(exc))
        return _json(request, {"ok": False, "error": "read failed"}, 500)
    if not found:
        return _json(request, {"ok": False, "error": "not found"}, 404)
    return _json(request, dict(found, ok=True))
