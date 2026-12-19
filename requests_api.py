# requests_api.py
# ثبت درخواست‌های اپ کاربران (بازدید، خرید، رهن و اجاره، تهاتر، ارتباط با بروکر) و مدیریت آن‌ها از پنل مدیر.
# - POST /public/requests            : ثبت درخواست از اپ کاربران (عمومی، با محدودیت تعداد و جلوگیری از ثبت تکراری)
# - GET  /crm/requests               : فهرست درخواست‌ها (فقط با کلید CRM_API_KEY)
# - POST /crm/requests/status        : تغییر وضعیت / یادداشت مدیر (فقط با کلید)
# - GET  /crm/errors                 : فهرست خطاهای ثبت‌شده در سرور (فقط با کلید)
# - POST /crm/errors/resolve         : تأیید رفع خطا (فقط با کلید)
# هیچ متغیر محیطی جدیدی لازم نیست؛ همان CRM_API_KEY و همان MongoDB فعلی استفاده می‌شود.
import asyncio
import hashlib
import hmac
import json
import os
import re
import time
import uuid

from fastapi import APIRouter, Request, Response

from config import db

router = APIRouter()

ALLOWED_ORIGINS = {"https://broker-amlak.ir", "https://www.broker-amlak.ir", "https://broker-site-ai.onrender.com"}
TYPES = {"visit", "buy", "rent", "barter", "contact", "other"}
STATUSES = ["new", "reviewing", "followed", "done", "canceled"]
MAX_BODY = 12000
RATE_LIMIT = 8      # حداکثر درخواست در هر پنجره برای هر IP
RATE_WINDOW = 60.0  # ثانیه
DUP_WINDOW = 600    # ثانیه؛ درخواست مشابه از یک شماره در این بازه دوباره ثبت نمی‌شود

_RATE = {}
_INDEXED = False
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PHONE = re.compile(r"^\+?\d{10,14}$")
_CID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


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


def _preflight(request, methods):
    return Response(status_code=204, headers=_cors(request, methods))


def _auth_error(request):
    key = os.getenv("CRM_API_KEY", "").strip()
    if not key:
        return _json(request, {"ok": False, "error": "crm disabled"}, 503)
    supplied = request.headers.get("x-crm-key", "")
    if not hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8")):
        return _json(request, {"ok": False, "error": "unauthorized"}, 401)
    return None


def _clip(value, limit):
    return _CTRL.sub("", str(value if value is not None else "")).strip()[:limit]


def _digits(value):
    table = {ord(a): str(i) for i, a in enumerate("۰۱۲۳۴۵۶۷۸۹")}
    table.update({ord(a): str(i) for i, a in enumerate("٠١٢٣٤٥٦٧٨٩")})
    return str(value or "").translate(table)


def _client_ip(request):
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "?")


def _rate_ok(ip):
    now = time.time()
    hits = [t for t in _RATE.get(ip, []) if now - t < RATE_WINDOW]
    if len(hits) >= RATE_LIMIT:
        _RATE[ip] = hits
        return False
    hits.append(now)
    _RATE[ip] = hits
    if len(_RATE) > 5000:  # جلوگیری از رشد حافظه
        for k in [k for k, v in _RATE.items() if not v or now - v[-1] > RATE_WINDOW]:
            _RATE.pop(k, None)
    return True


def _ensure_indexes():
    global _INDEXED
    if _INDEXED:
        return
    col = db["service_requests"]
    col.create_index("rid", unique=True)
    col.create_index("cid", unique=True)
    col.create_index([("created_at", -1)])
    db["error_log"].create_index([("t", -1)])
    _INDEXED = True


# ---------------------------- ثبت خطا ----------------------------
def _log_error(place, sev, msg, cause="", fix=""):
    """ثبت خطا (بدون ایجاد خطای تازه)؛ خطای تکراری فقط شمارنده را زیاد می‌کند."""
    try:
        now = time.time()
        msg = _clip(msg, 300)
        key = hashlib.sha1((place + "|" + msg[:120]).encode("utf-8")).hexdigest()
        db["error_log"].update_one(
            {"key": key, "resolved": False},
            {"$inc": {"count": 1},
             "$set": {"t": now, "msg": msg, "sev": sev, "cause": cause, "fix": fix},
             "$setOnInsert": {"eid": uuid.uuid4().hex[:12], "key": key, "place": place,
                              "first_t": now, "resolved": False}},
            upsert=True)
    except Exception as exc:  # pragma: no cover
        print("Error log failed:", repr(exc))


# ---------------------------- ثبت درخواست ----------------------------
def _build_doc(data):
    """None اگر نامعتبر؛ وگرنه (doc, خطا)."""
    rtype = _clip(data.get("type"), 20)
    if rtype not in TYPES:
        return None, "type"
    cid = _clip(data.get("cid"), 64)
    if not _CID.match(cid):
        return None, "cid"
    name = _clip(data.get("name"), 80)
    phone = re.sub(r"[^\d+]", "", _digits(_clip(data.get("phone"), 30)))
    if rtype != "contact":
        if len(name) < 2:
            return None, "name"
        if not _PHONE.match(phone):
            return None, "phone"
    elif phone and not _PHONE.match(phone):
        phone = ""
    listing = data.get("listing") if isinstance(data.get("listing"), dict) else {}
    details_in = data.get("details") if isinstance(data.get("details"), dict) else {}
    details = {}
    for k, v in list(details_in.items())[:20]:
        k = _clip(k, 40)
        v = _clip(v, 400)
        if k and v:
            details[k] = v
    note = _clip(data.get("note"), 1500)
    if rtype == "contact" and not note:
        return None, "note"
    now = time.time()
    return {
        "rid": uuid.uuid4().hex[:12], "cid": cid, "type": rtype, "name": name, "phone": phone,
        "listing": {k: _clip(listing.get(k), 160) for k in ("id", "key", "title", "loc", "type") if listing.get(k)},
        "details": details, "note": note, "status": "new", "manager_note": "",
        "history": [{"s": "new", "t": now}], "created_at": now, "updated_at": now,
    }, None


def _save_request(doc):
    from pymongo.errors import DuplicateKeyError
    _ensure_indexes()
    col = db["service_requests"]
    same = col.find_one({"cid": doc["cid"]}, {"rid": 1, "_id": 0})
    if same:
        return same["rid"], True
    if doc["phone"] and doc["type"] != "contact":
        recent = col.find_one(
            {"phone": doc["phone"], "type": doc["type"], "listing.key": doc["listing"].get("key", ""),
             "created_at": {"$gte": time.time() - DUP_WINDOW}, "status": {"$in": ["new", "reviewing"]}},
            {"rid": 1, "_id": 0})
        if recent:
            return recent["rid"], True
    try:
        col.insert_one(doc)
    except DuplicateKeyError:
        again = col.find_one({"cid": doc["cid"]}, {"rid": 1, "_id": 0})
        return (again or {}).get("rid", doc["rid"]), True
    return doc["rid"], False


@router.options("/public/requests")
async def public_requests_options(request: Request):
    return _preflight(request, "POST, OPTIONS")


@router.post("/public/requests")
async def public_requests(request: Request):
    methods = "POST, OPTIONS"
    if not _rate_ok(_client_ip(request)):
        return _json(request, {"ok": False, "error": "rate"}, 429, methods)
    try:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _json(request, {"ok": False, "error": "too large"}, 413, methods)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not object")
    except Exception:
        return _json(request, {"ok": False, "error": "bad json"}, 400, methods)
    doc, bad = _build_doc(data)
    if doc is None:
        return _json(request, {"ok": False, "error": "invalid " + str(bad)}, 400, methods)
    try:
        rid, dup = await asyncio.to_thread(_save_request, doc)
    except Exception as exc:
        print("Request save error:", repr(exc))
        _log_error("ثبت درخواست کاربر", "high", repr(exc),
                   "اتصال به دیتابیس MongoDB برقرار نیست یا خطای داخلی سرور",
                   "متغیر MONGODB_URI و وضعیت سرویس دیتابیس را بررسی کنید")
        return _json(request, {"ok": False, "error": "server"}, 500, methods)
    return _json(request, {"ok": True, "id": rid, "dup": dup}, 200, methods)


# ---------------------------- مدیریت (با کلید) ----------------------------
def _public_view(doc):
    return {
        "rid": doc.get("rid"), "type": doc.get("type"), "name": doc.get("name", ""),
        "phone": doc.get("phone", ""), "listing": doc.get("listing", {}), "details": doc.get("details", {}),
        "note": doc.get("note", ""), "status": doc.get("status", "new"),
        "manager_note": doc.get("manager_note", ""), "reply": doc.get("reply", ""),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def _list_requests(limit):
    _ensure_indexes()
    col = db["service_requests"]
    docs = list(col.find({}, {"_id": 0, "cid": 0, "history": 0}).sort("created_at", -1).limit(limit))
    counts = {s: 0 for s in STATUSES}
    for row in col.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        if row["_id"] in counts:
            counts[row["_id"]] = row["n"]
    return [_public_view(d) for d in docs], counts


@router.options("/crm/requests")
async def crm_requests_options(request: Request):
    return _preflight(request, "GET, OPTIONS")


@router.get("/crm/requests")
async def crm_requests(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        limit = max(1, min(500, int(request.query_params.get("limit") or 300)))
    except ValueError:
        limit = 300
    try:
        rows, counts = await asyncio.to_thread(_list_requests, limit)
    except Exception as exc:
        print("Requests list error:", repr(exc))
        _log_error("دریافت فهرست درخواست‌ها", "high", repr(exc),
                   "خطای دیتابیس یا سرور", "وضعیت MongoDB و لاگ سرویس را بررسی کنید")
        return _json(request, {"ok": False, "error": "server"}, 500)
    return _json(request, {"ok": True, "requests": rows, "counts": counts, "now": time.time()})


def _update_request(rid, status, note, reply=None):
    _ensure_indexes()
    now = time.time()
    sets = {"updated_at": now}
    if reply is not None:
        sets["reply"] = reply  # پاسخ عمومی مدیر؛ کاربر آن را در اپ می‌بیند (جدا از یادداشت داخلی)
        sets["reply_at"] = now
    push = None
    if status:
        sets["status"] = status
        push = {"history": {"s": status, "t": now}}
    if note is not None:
        sets["manager_note"] = note
    update = {"$set": sets}
    if push:
        update["$push"] = push
    result = db["service_requests"].find_one_and_update(
        {"rid": rid}, update, projection={"_id": 0, "cid": 0, "history": 0}, return_document=True)
    return _public_view(result) if result else None


@router.options("/crm/requests/status")
async def crm_status_options(request: Request):
    return _preflight(request, "POST, OPTIONS")


@router.post("/crm/requests/status")
async def crm_status(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _json(request, {"ok": False, "error": "too large"}, 413)
        data = json.loads(raw.decode("utf-8"))
        rid = _clip(data.get("rid"), 40)
        status = _clip(data.get("status"), 20) or None
        note = _clip(data.get("note"), 1500) if "note" in data else None
        reply = _clip(data.get("reply"), 1500) if "reply" in data else None
        if not rid or (status is None and note is None and reply is None) or (status is not None and status not in STATUSES):
            raise ValueError("bad fields")
    except Exception:
        return _json(request, {"ok": False, "error": "bad request"}, 400)
    try:
        updated = await asyncio.to_thread(_update_request, rid, status, note, reply)
    except Exception as exc:
        print("Request status error:", repr(exc))
        _log_error("تغییر وضعیت درخواست", "high", repr(exc), "خطای دیتابیس یا سرور",
                   "وضعیت MongoDB و لاگ سرویس را بررسی کنید")
        return _json(request, {"ok": False, "error": "server"}, 500)
    if updated is None:
        return _json(request, {"ok": False, "error": "not found"}, 404)
    return _json(request, {"ok": True, "request": updated})


def _list_errors():
    docs = db["error_log"].find({}, {"_id": 0, "key": 0}).sort("t", -1).limit(100)
    return list(docs)


@router.options("/crm/errors")
async def crm_errors_options(request: Request):
    return _preflight(request, "GET, OPTIONS")


@router.get("/crm/errors")
async def crm_errors(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        rows = await asyncio.to_thread(_list_errors)
    except Exception as exc:
        print("Error list failed:", repr(exc))
        return _json(request, {"ok": False, "error": "server"}, 500)
    return _json(request, {"ok": True, "errors": rows})


@router.options("/crm/errors/resolve")
async def crm_errors_resolve_options(request: Request):
    return _preflight(request, "POST, OPTIONS")


@router.post("/crm/errors/resolve")
async def crm_errors_resolve(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        data = json.loads((await request.body()).decode("utf-8"))
        eid = _clip(data.get("eid"), 40)
        if not eid:
            raise ValueError("eid")
    except Exception:
        return _json(request, {"ok": False, "error": "bad request"}, 400)
    try:
        result = await asyncio.to_thread(
            lambda: db["error_log"].update_one({"eid": eid}, {"$set": {"resolved": True, "resolved_at": time.time()}}))
    except Exception as exc:
        print("Error resolve failed:", repr(exc))
        return _json(request, {"ok": False, "error": "server"}, 500)
    if not result.matched_count:
        return _json(request, {"ok": False, "error": "not found"}, 404)
    return _json(request, {"ok": True})


# ---------------------------- پاسخ مدیر برای کاربر (عمومی، فقط با شناسه‌ی درخواست) ----------------------------
_RID = re.compile(r"^[a-f0-9]{12}$")


def _replies_for(ids):
    _ensure_indexes()
    docs = db["service_requests"].find(
        {"rid": {"$in": ids}},
        {"_id": 0, "rid": 1, "status": 1, "reply": 1, "type": 1, "listing": 1, "updated_at": 1, "reply_at": 1})
    return [{"rid": d["rid"], "status": d.get("status", "new"), "reply": d.get("reply", ""), "type": d.get("type", ""),
             "title": (d.get("listing") or {}).get("title", ""), "updated_at": d.get("updated_at"),
             "reply_at": d.get("reply_at")} for d in docs]


@router.options("/public/requests/replies")
async def public_replies_options(request: Request):
    return _preflight(request, "GET, OPTIONS")


@router.get("/public/requests/replies")
async def public_replies(request: Request):
    """وضعیت و پاسخ مدیر برای درخواست‌هایی که همین دستگاه ثبت کرده است (شناسه‌ها تصادفی و غیرقابل حدس‌اند؛
    نام و شماره‌ی هیچ کاربری برگردانده نمی‌شود)."""
    methods = "GET, OPTIONS"
    if not _rate_ok(_client_ip(request)):
        return _json(request, {"ok": False, "error": "rate"}, 429, methods)
    ids = [x.strip() for x in str(request.query_params.get("ids") or "").split(",")]
    ids = [x for x in dict.fromkeys(ids) if _RID.match(x)][:20]
    if not ids:
        return _json(request, {"ok": True, "items": []}, 200, methods)
    try:
        items = await asyncio.to_thread(_replies_for, ids)
    except Exception as exc:
        print("Replies read error:", repr(exc))
        return _json(request, {"ok": False, "error": "server"}, 500, methods)
    return _json(request, {"ok": True, "items": items}, 200, methods)
