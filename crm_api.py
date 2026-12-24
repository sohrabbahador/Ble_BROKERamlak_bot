# crm_api.py
# آدرس مدیریتی محافظت‌شده برای اپ (CRM): فهرست متنیِ فایل‌های موجود فروش به‌همراه اطلاعات خصوصی.
# فقط با کلید محرمانه (CRM_API_KEY) و فقط برای دامنه‌ی سایت؛ هیچ تصویری ارسال نمی‌شود.
import asyncio
import re
import hmac
import json
import os

from fastapi import APIRouter, Request, Response

from config import db

try:
    import crm_common
except Exception as _crm_import_error:  # pragma: no cover
    print("CRM API helpers disabled:", repr(_crm_import_error))
    crm_common = None

router = APIRouter()
ALLOWED_ORIGINS = {"https://broker-amlak.ir", "https://www.broker-amlak.ir"}


def _headers(request, extra=None):
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    origin = request.headers.get("origin", "")
    if origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    headers.update(extra or {})
    return headers


def _json(request, payload, status=200):
    return Response(content=json.dumps(payload, ensure_ascii=False), status_code=status,
                    media_type="application/json", headers=_headers(request))


def _auth_error(request):
    """None اگر مجاز باشد، وگرنه پاسخ خطا."""
    key = os.getenv("CRM_API_KEY", "").strip()
    if not key:
        return _json(request, {"ok": False, "error": "crm disabled"}, 503)
    supplied = request.headers.get("x-crm-key", "")
    if not hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8")):
        return _json(request, {"ok": False, "error": "unauthorized"}, 401)
    return None


def _created_ms(doc):
    """زمان ثبت اولیه‌ی فایل (از شناسه‌ی Mongo) به میلی‌ثانیه؛ برای ترتیب «جدیدترین»."""
    try:
        return int(doc["_id"].generation_time.timestamp() * 1000)
    except Exception:
        return 0


def _year_from_info(info):
    """فایل‌های قدیمی سال ساخت را فقط داخل فهرست «info» دارند (مثلاً «سال ساخت ۱۴۰۰»)."""
    for item in info or []:
        match = re.match(r"^\s*سال\s*ساخت\s*[:：]?\s*(.+?)\s*$", str(item))
        if match:
            return match.group(1)
    return ""


def _build_records():
    docs = db["files"].find(
        {"source": "sale_bale", "sale_v2": True, "is_available": {"$ne": False}},
        {"_id": 1, "sale_code": 1, "site_card": 1, "updated_at": 1}
    ).sort("_id", -1).limit(2000)
    private = {d["_id"]: d for d in db["sale_crm_private"].find({})}
    records = []
    for doc in docs:
        card = doc.get("site_card")
        code = str(doc.get("sale_code") or "").strip()
        if not isinstance(card, dict) or not code:
            continue
        floor = card.get("f")
        base = {
            "t": card.get("t"), "a": card.get("a"), "p": card.get("p"), "m": card.get("m"), "r": card.get("r"),
            "f": floor, "x": card.get("x"), "pl": card.get("priceLabel"),
            "bt": 1 if card.get("barter") else 0, "ct": _created_ms(doc),
            "dn": card.get("dn"), "y": card.get("y") or _year_from_info(card.get("info")),
        }
        records.append(crm_common.build_record(
            "sale", "فروش", code, base, private.get(code), int(float(doc.get("updated_at") or 0) * 1000)))
    return records


@router.options("/crm/files")
async def crm_files_options(request: Request):
    return Response(status_code=204, headers=_headers(request, {
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "X-CRM-Key",
        "Access-Control-Max-Age": "600",
    }))


@router.get("/crm/files")
async def crm_files(request: Request):
    denied = _auth_error(request)
    if denied is not None:
        return denied
    if crm_common is None:
        return _json(request, {"ok": False, "error": "crm helpers unavailable"}, 503)
    try:
        records = await asyncio.to_thread(_build_records)
    except Exception as exc:
        print("CRM export error:", repr(exc))
        return _json(request, {"ok": False, "error": "export failed"}, 500)
    return _json(request, {"ok": True, "src": "sale", "total": len(records), "files": records})


def _delete_sale_file(code):
    """حذف کامل فایل فروش با کد داده‌شده از دیتابیس؛ تعداد رکوردهای حذف‌شده را برمی‌گرداند."""
    docs = list(db["files"].find({"source": "sale_bale", "sale_v2": True, "sale_code": code}))
    return docs


@router.options("/crm/file/delete")
async def crm_file_delete_options(request: Request):
    return Response(status_code=204, headers=_headers(request, {
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "X-CRM-Key, Content-Type",
        "Access-Control-Max-Age": "600",
    }))


@router.post("/crm/file/delete")
async def crm_file_delete(request: Request):
    """حذف کامل یک فایل فروش (دیتابیس، اطلاعات خصوصی و پست کانال بروکر)؛ فقط با کلید CRM."""
    denied = _auth_error(request)
    if denied is not None:
        return denied
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    code = str((payload or {}).get("code") or "").strip()
    if not code:
        return _json(request, {"ok": False, "error": "code required"}, 400)
    try:
        docs = await asyncio.to_thread(_delete_sale_file, code)
        for doc in docs:
            try:
                import sale_listing
                await sale_listing._unpublish(doc)  # پست کانال بروکر هم برداشته شود
            except Exception as exc:
                print("CRM delete unpublish error:", repr(exc))
        result = await asyncio.to_thread(
            lambda: db["files"].delete_many({"source": "sale_bale", "sale_v2": True, "sale_code": code}))
        await asyncio.to_thread(lambda: db["sale_crm_private"].delete_one({"_id": code}))
    except Exception as exc:
        print("CRM delete error:", repr(exc))
        return _json(request, {"ok": False, "error": "delete failed"}, 500)
    return _json(request, {"ok": True, "deleted": result.deleted_count})
