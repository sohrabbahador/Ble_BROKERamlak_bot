# main.py
import sys

# لاگ‌های Render بدون تأخیر نوشته شوند (پیش‌فرض پایتون روی پایپ بافر می‌شود و پیام‌ها دیر یا اصلاً دیده نمی‌شوند).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(line_buffering=True)
    except Exception:
        pass

from fastapi import FastAPI, Request
import uvicorn
import os
from config import db
from core import init_db
from handlers import process_bale_webhook

app = FastAPI()

# آدرس‌های عمومی فهرست و عکس فایل‌های فروش برای سایت
try:
    from sale_public import router as sale_public_router
    app.include_router(sale_public_router)
except Exception as _sale_public_error:
    print("Sale public API disabled:", repr(_sale_public_error))

# آدرس محافظت‌شده‌ی همگام‌سازی فایل‌ها با اپ (CRM)
try:
    from crm_api import router as crm_router
    app.include_router(crm_router)
except Exception as _crm_error:
    print("CRM API disabled:", repr(_crm_error))

# درخواست‌های اپ کاربران و مدیریت آن‌ها از پنل مدیر
try:
    from requests_api import router as requests_router
    app.include_router(requests_router)
except Exception as _requests_error:
    print("Requests API disabled:", repr(_requests_error))

# پشتیبان ابری پنل مدیر (ذخیره و بازیابی اطلاعات پنل)
try:
    from backup_api import router as backup_router
    app.include_router(backup_router)
except Exception as _backup_error:
    print("Backup API disabled:", repr(_backup_error))

def _start_keep_alive():
    """سرویس رایگان Render بعد از چند دقیقه بی‌کاری می‌خوابد و پست‌های بله در آن فاصله ممکن است گم شوند؛
    هر ۱۰ دقیقه یک بار آدرس عمومی خود سرویس صدا زده می‌شود."""
    url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not url:
        return
    import threading
    import time
    import urllib.request

    def _loop():
        while True:
            time.sleep(600)
            try:
                urllib.request.urlopen(url + "/", timeout=20).read(64)
            except Exception as exc:
                print("Keep-alive ping failed:", repr(exc))

    threading.Thread(target=_loop, daemon=True).start()
    print("Keep-alive enabled for", url)


def _bale_call(method, payload=None):
    import json
    import urllib.request
    from config import TOKEN

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request("https://tapi.bale.ai/bot%s/%s" % (TOKEN, method), data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ensure_webhook():
    """وضعیت وبهوک بله را هنگام راه‌اندازی و بعد هر ۱۰ دقیقه بررسی می‌کند؛ اگر وبهوک خالی باشد یا آخرین تحویل خطا
    داشته باشد، همان آدرس سرویس را دوباره ثبت می‌کند. اگر وبهوک به آدرس دیگری اشاره کند فقط هشدار می‌دهد.
    توکن هرگز در لاگ نوشته نمی‌شود."""
    url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not url:
        return
    import threading
    import time

    def check():
        want = url + "/"
        try:
            info = _bale_call("getWebhookInfo")
            res = info.get("result") or {}
            current = str(res.get("url") or "")
            print("Webhook info: ok=%s url=%s pending=%s last_error=%s" % (
                info.get("ok"), current or "(empty)", res.get("pending_update_count"),
                res.get("last_error_message") or "-"))
            if not info.get("ok"):
                return
            if not current:
                print("Webhook was empty; registering", want, "->", _bale_call("setWebhook", {"url": want}).get("ok"))
            elif current.rstrip("/") == want.rstrip("/"):
                if res.get("last_error_message"):
                    print("Webhook had delivery errors; re-registering ->", _bale_call("setWebhook", {"url": want}).get("ok"))
            else:
                print("WARNING: webhook points to another address (%s), expected %s" % (current, want))
        except Exception as exc:
            print("Webhook check failed: %s %s" % (type(exc).__name__, getattr(exc, "code", "")))

    def run():
        time.sleep(8)
        while True:
            check()
            time.sleep(600)

    threading.Thread(target=run, daemon=True).start()


@app.get("/webhook-status")
def webhook_status():
    """وضعیت وبهوک بله (بدون توکن) برای عیب‌یابی: آدرس فعلی، تعداد پیام‌های در صف و آخرین خطای تحویل."""
    try:
        info = _bale_call("getWebhookInfo")
        res = info.get("result") or {}
        return {"ok": info.get("ok"), "url": res.get("url"), "pending_update_count": res.get("pending_update_count"),
                "last_error_date": res.get("last_error_date"), "last_error_message": res.get("last_error_message"),
                "expected": os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/") + "/", "raw_keys": list(res.keys())}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "code": getattr(exc, "code", None)}


@app.on_event("startup")
def startup_event():
    # راه‌اندازی اولیه دیتابیس
    init_db()
    _start_keep_alive()
    _ensure_webhook()
    try:
        from sale_listing import init_sale_indexes
        init_sale_indexes()
    except Exception as exc:
        print("Sale indexes skipped:", repr(exc))

@app.get("/")
def home():
    return {"status": "running", "message": "Broker Bot is active!"}

@app.post("/")
async def webhook(req: Request):
    try:
        # دریافت و پردازش پیام ارسالی از بله
        data = await req.json()
        await process_bale_webhook(data)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}

# بخش جدید و حیاتی برای رفع خطای Render
if __name__ == "__main__":
    
    # خواندن پورت از محیط Render یا استفاده از ۸۰۸۰ به صورت پیش‌فرض
    port = int(os.environ.get("PORT", 8080))
    # اجرای برنامه با uvicorn روی پورت مشخص شده
    uvicorn.run(app, host="0.0.0.0", port=port)
