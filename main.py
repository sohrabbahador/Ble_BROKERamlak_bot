# main.py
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


@app.on_event("startup")
def startup_event():
    # راه‌اندازی اولیه دیتابیس
    init_db()
    _start_keep_alive()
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
