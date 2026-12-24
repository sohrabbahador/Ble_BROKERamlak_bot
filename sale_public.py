# sale_public.py
# آدرس‌های عمومی فقط‌خواندنی برای سایت: فهرست فایل‌های فروش و عکس‌ها.
# عکس‌ها فقط از بله (با شناسه فایل) خوانده می‌شوند؛ چیزی روی دیسک یا دیتابیس ذخیره نمی‌شود.
import asyncio
import hashlib
import json
from collections import OrderedDict
from io import BytesIO
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request, Response

from config import BASE_URL, TOKEN, db

try:
    from PIL import Image, ImageOps
except Exception:  # Pillow نصب نباشد، فقط عکس غیرفعال می‌شود و بقیه ربات سالم می‌ماند
    Image = None
    ImageOps = None

router = APIRouter()

ALLOWED_ORIGINS = {"https://broker-amlak.ir", "https://www.broker-amlak.ir", "https://broker-site-ai.onrender.com"}
PHOTO_CACHE_CONTROL = "public, max-age=31536000, immutable"

# کش موقت در RAM (نه دیسک و نه دیتابیس)
_CACHE = OrderedDict()
_CACHE_BYTES = 0
_CACHE_MAX_BYTES = 32 * 1024 * 1024
_FETCH_LOCKS = {}


def _cors_headers(request):
    headers = {"X-Content-Type-Options": "nosniff"}
    origin = request.headers.get("origin", "")
    if origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    return headers


def _public_base(request):
    host = request.headers.get("host", "")
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http" if host.startswith(("localhost", "127.0.0.1")) else "https"
    return proto + "://" + host


def _options(request, methods="GET, OPTIONS"):
    headers = _cors_headers(request)
    headers["Access-Control-Allow-Methods"] = methods
    headers["Access-Control-Max-Age"] = "600"
    return Response(status_code=204, headers=headers)


# ============================== فهرست فایل‌ها ==============================
def _created_ms(doc):
    """زمان ثبت اولیه‌ی فایل (از شناسه‌ی Mongo) به میلی‌ثانیه؛ برای ترتیب «جدیدترین» در اپ و سایت."""
    try:
        return int(doc["_id"].generation_time.timestamp() * 1000)
    except Exception:
        return 0


def _load_listings(base):
    docs = db["files"].find(
        {"source": "sale_bale", "sale_v2": True, "is_available": {"$ne": False}},
        {"_id": 1, "sale_code": 1, "site_card": 1, "photo_ids": 1, "updated_at": 1}
    ).sort("_id", -1).limit(300)
    listings = []
    for doc in docs:
        card = doc.get("site_card")
        code = str(doc.get("sale_code") or "").strip()
        if not isinstance(card, dict) or not code:
            continue
        ids = doc.get("photo_ids") if isinstance(doc.get("photo_ids"), list) else []
        listing = {
            "id": "sale-" + code,
            "code": code,
            "t": card.get("t", ""),
            "a": card.get("a", ""),
            "ty": "فروش",
            "cat": card.get("cat", "فروش آپارتمان"),
            "p": card.get("p", 0),
            "priceLabel": card.get("priceLabel", ""),
            "unit": card.get("unit", ""),
            "m": card.get("m"),
            "r": card.get("r"),
            "f": card.get("f", "—"),
            "x": card.get("x", ""),
            "am": card.get("am") if isinstance(card.get("am"), list) else None,
            "info": card.get("info") if isinstance(card.get("info"), list) else None,
            "dn": str(card.get("dn") or ""),
            "barter": bool(card.get("barter")),
            "ct": _created_ms(doc),
            "photoUrls": [base + "/public/sale/photo?file_id=" + quote(str(fid), safe="") for fid in ids if fid],
        }
        listings.append(listing)
    return listings


@router.options("/public/sale/listings")
async def sale_listings_options(request: Request):
    return _options(request)


@router.get("/public/sale/listings")
async def sale_listings(request: Request):
    listings = await asyncio.to_thread(_load_listings, _public_base(request))
    headers = _cors_headers(request)
    headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    headers["Pragma"] = "no-cache"
    return Response(
        content=json.dumps({"ok": True, "listings": listings}, ensure_ascii=False),
        media_type="application/json", headers=headers
    )


# ============================== عکس‌ها ==============================
def _cache_get(key):
    data = _CACHE.get(key)
    if data is not None:
        _CACHE.move_to_end(key)
    return data


def _cache_put(key, data):
    global _CACHE_BYTES
    old = _CACHE.pop(key, None)
    if old is not None:
        _CACHE_BYTES -= len(old)
    _CACHE[key] = data
    _CACHE_BYTES += len(data)
    while _CACHE_BYTES > _CACHE_MAX_BYTES and len(_CACHE) > 1:
        _, dropped = _CACHE.popitem(last=False)
        _CACHE_BYTES -= len(dropped)


async def _download_bale_photo(file_id):
    timeout = httpx.Timeout(35.0, connect=8.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(0.7)
            try:
                meta = (await client.post(BASE_URL + "/getFile", json={"file_id": file_id})).json() or {}
                path = str((meta.get("result") or {}).get("file_path") or "").lstrip("/")
                if not meta.get("ok") or not path or ".." in path.split("/"):
                    continue
                response = await client.get("https://tapi.bale.ai/file/bot" + TOKEN + "/" + path)
                if response.status_code == 200 and response.content:
                    return response.content
            except Exception as exc:
                print("Sale photo download error:", repr(exc))
    return None


def _optimize_photo(raw, size):
    with Image.open(BytesIO(raw)) as original:
        try:
            original.draft("RGB", (size, size))  # برای JPEG رمزگشایی سریع‌تر
        except Exception:
            pass
        original.load()
        image = ImageOps.exif_transpose(original)
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        output = BytesIO()
        image.save(output, format="WEBP", quality=76, method=4)
        return output.getvalue()


def _photo_allowed(file_id):
    return db["files"].find_one(
        {"source": "sale_bale", "sale_v2": True, "is_available": {"$ne": False}, "photo_ids": file_id},
        {"_id": 1}
    ) is not None


def _photo_headers(request, etag):
    headers = _cors_headers(request)
    headers["Cache-Control"] = PHOTO_CACHE_CONTROL
    headers["ETag"] = etag
    return headers


@router.options("/public/sale/photo")
async def sale_photo_options(request: Request):
    return _options(request)


@router.get("/public/sale/photo")
async def sale_photo(request: Request):
    file_id = (request.query_params.get("file_id") or "").strip()
    if not file_id or len(file_id) > 512:
        return Response(content="شناسه تصویر نامعتبر است", status_code=400, headers=_cors_headers(request))
    if Image is None:
        return Response(content="پردازش تصویر در دسترس نیست", status_code=503, headers=_cors_headers(request))
    if not await asyncio.to_thread(_photo_allowed, file_id):
        return Response(content="تصویر در دسترس نیست", status_code=404, headers=_cors_headers(request))

    size = 640 if (request.query_params.get("w") or "").strip() == "640" else 1100
    key = (file_id, size)
    etag = '"' + hashlib.sha256(("%s:%d" % (file_id, size)).encode("utf-8")).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=_photo_headers(request, etag))

    data = _cache_get(key)
    if data is None:
        lock = _FETCH_LOCKS.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                data = _cache_get(key)  # درخواست هم‌زمان دیگر ممکن است همین عکس را آماده کرده باشد
                if data is None:
                    raw = await _download_bale_photo(file_id)
                    if not raw:
                        return Response(content="دریافت تصویر از بله ناموفق بود", status_code=502, headers=_cors_headers(request))
                    try:
                        data = await asyncio.to_thread(_optimize_photo, raw, size)
                    except Exception as exc:
                        print("Sale image optimization error:", repr(exc))
                        return Response(content="پردازش تصویر ناموفق بود", status_code=415, headers=_cors_headers(request))
                    _cache_put(key, data)
        finally:
            _FETCH_LOCKS.pop(key, None)

    headers = _photo_headers(request, etag)
    headers["Content-Disposition"] = "inline"
    return Response(content=data, media_type="image/webp", headers=headers)
