import httpx
from config import ADMIN_ID, MAIN_CHANNEL_URL, TOKEN, db
from core import (
    get_session, 
    register_user, 
    save_file, 
    send_msg,
    set_session,
    search_files_by_keyword,
    remove_file_by_content,
    is_maintenance,
    set_maintenance,
    GEMINI_API_KEY,
    AI_HISTORY,
    ask_gemini_admin
)
from archive import (
    add_to_favorites,
    get_bot_stats,
    get_users_list,
    handle_back_step,
    handle_membership_flow,
    register_alert,
    remove_from_favorites,
    send_welcome_message,
    show_favorites,
    show_support,
    show_results
)
from keyboards import kb_main
from property import handle_user_actions
from rent_property import handle_rent_flow

# ثبت و انتشار فایل‌های فروش از کانال فایلینگ؛ اگر ماژول مشکل داشته باشد بقیه‌ی ربات بدون تغییر کار می‌کند.
try:
    from sale_listing import handle_sale_channel_post
except Exception as _sale_import_error:
    print("Sale listing module disabled:", repr(_sale_import_error))

    async def handle_sale_channel_post(msg, is_edit=False):
        return False


async def is_member(user_id):
    try:
        u = f"@{MAIN_CHANNEL_URL.split('/')[-1].lstrip('@')}"
        async with httpx.AsyncClient(timeout=3.0) as c:
            r = await c.post(
                f"https://tapi.bale.ai/bot{TOKEN}/getChatMember",
                json={"chat_id": u, "user_id": user_id},
            )
            data = r.json()
            is_ok = data.get("ok") and data["result"].get("status") in [
                "member",
                "administrator",
                "creator",
            ]
            db["users"].update_one(
                {"user_id": user_id}, 
                {"$set": {"is_channel_member": is_ok}}, 
                upsert=True
            )
            return is_ok
    except:
        user_doc = db["users"].find_one({"user_id": user_id})
        if user_doc and user_doc.get("is_channel_member"):
            return True
        return False


async def process_bale_webhook(d: dict):
    try:
        cb = d.get("callback_query")
        # پیام‌های کانال بله نیز مانند پیام‌های خصوصی ویرایش‌شده پردازش شوند.
        channel_msg = d.get("channel_post") or d.get("edited_channel_post")
        msg = channel_msg or d.get("message") or d.get("edited_message") or d.get("body")
        if cb:
            cid, ct, txt = (
                cb["message"]["chat"]["id"],
                cb["message"]["chat"]["type"],
                cb.get("data", ""),
            )
        elif msg:
            cid, ct, txt = (
                msg.get("chat", {}).get("id"),
                msg.get("chat", {}).get("type"),
                msg.get("text", "") or msg.get("caption", ""),
            )
        else:
            print("Update ignored (no message):", list(d.keys())[:6])
            return
        if not cid:
            return
        if ct != "private":
            # فقط برای عیب‌یابی کانال و گروه: شناسه چت در لاگ Render نوشته می‌شود.
            print("Non-private update: keys=%s chat_id=%s type=%s text=%r" % (list(d.keys())[:6], cid, ct, (txt or "")[:30]))
        uid, adm = cid, cid == ADMIN_ID

        # فایل‌های فروش کانال فایلینگ به حالت تعمیرات وابسته نیستند (فقط کار مدیر است).
        if ct == "channel" and msg and await handle_sale_channel_post(msg, bool(d.get("edited_channel_post"))):
            return

        # ========== حالت تعمیرات (قفل کامل برای کاربران عادی) ==========
        if is_maintenance() and not adm:
            if ct == "private":
                remove_kb = {"remove_keyboard": True}
                await send_msg(
                    cid,
                    "🔧 *سیستم در حال به‌روزرسانی است*\n\n"
                    "در سریع‌ترین زمان ممکن به خدمات بهینه و هوشمند «بروکر املاک» بازخواهید گشت.\n\n"
                    "از شکیبایی شما سپاسگزاریم 🙏",
                    remove_kb
                )
            return
        # =============================================================

        if ct == "channel":
            if msg:
                photos = [msg["photo"][-1]["file_id"]] if msg.get("photo") else []
                # «ناموجود» نباید به‌اشتباه به‌عنوان «موجود» تشخیص داده شود.
                is_available = ("موجود" in txt) and ("ناموجود" not in txt)
                source_chat_id = msg.get("chat", {}).get("id")
                source_message_id = msg.get("message_id")
                if is_available and txt.strip():
                    await save_file(
                        txt, photos,
                        source_chat_id=source_chat_id,
                        source_message_id=source_message_id
                    )
                else:
                    remove_file_by_content(
                        txt,
                        source_chat_id=source_chat_id,
                        source_message_id=source_message_id
                    )
            return

        if ct == "private":
            if txt == "/start":
                name = (
                    (msg.get("from", {}) if msg else {})
                    .get("first_name", "کاربر")
                )
                register_user(cid, name)
                await send_welcome_message(
                    cid, name, uid, adm, MAIN_CHANNEL_URL, kb_main
                )
                return

        if cb and txt == "check_membership":
            ok = await is_member(uid)
            await send_msg(
                cid,
                "✅ عضویت شما تایید شد. اکنون می‌توانید از تمامی خدمات استفاده کنید." if ok else "❌ شما هنوز عضو نشده‌اید! لطفاً ابتدا عضو شوید و سپس دکمه تایید را بزنید.",
                kb_main(adm) if ok else None,
            )
            return

        if await handle_membership_flow(
            cid, uid, adm, cb, txt, MAIN_CHANNEL_URL, kb_main, is_member
        ):
            return

        if cb and txt.startswith("fav:"):
            await add_to_favorites(cid, uid, int(txt.split(":")[1]))
            return
        if cb and txt.startswith("del_fav:"):
            await remove_from_favorites(cid, uid, int(txt.split(":")[1]))
            return

        s = get_session(uid) or {}

        # دستیار هوشمند اختصاصی فروش؛ فقط مدیر به آن دسترسی دارد.
        ai_state = db["admin_state"].find_one({"_id": cid}) or {}
        ai_mode = bool(ai_state.get("ai_sale_mode")) if adm else False
        if adm and txt in ["🤖 دستیار هوشمند فروش", "/ai"]:
            if not GEMINI_API_KEY:
                await send_msg(cid, "کلید GEMINI_API_KEY در Environment تنظیم نشده است.", kb_main(adm))
                return
            db["admin_state"].update_one({"_id": cid}, {"$set": {"ai_sale_mode": True}}, upsert=True)
            await send_msg(cid, "🤖 دستیار هوشمند فروش فعال شد. سؤال خودت را بفرست. برای خروج /ai_off را بزن.", kb_main(adm))
            return
        if adm and txt in ["/ai_off", "⏹ خروج از دستیار"]:
            db["admin_state"].update_one({"_id": cid}, {"$set": {"ai_sale_mode": False}}, upsert=True)
            AI_HISTORY.clear()
            await send_msg(cid, "حالت دستیار فروش خاموش شد و تاریخچه موقت پاک شد.", kb_main(adm))
            return
        if ai_mode and txt and not txt.startswith("/"):
            answer = await ask_gemini_admin(txt)
            await send_msg(cid, answer, kb_main(adm))
            return

        if adm:
            if txt in ["📢 ارسال به کانال فروش: روشن", "📢 ارسال به کانال فروش: خاموش"]:
                from sale_listing import is_sale_channel_publish_enabled, set_sale_channel_publish_enabled
                new_state = not is_sale_channel_publish_enabled()
                set_sale_channel_publish_enabled(new_state)
                status = "روشن" if new_state else "خاموش"
                await send_msg(
                    cid,
                    "✅ ارسال فایل‌های فروش به کانال نمایش بله اکنون *%s* است.\n\nثبت و نمایش فایل در سایت و اپ‌ها مستقل از این کلید ادامه دارد." % status,
                    kb_main(adm),
                )
                return
            if "🔒 فعال‌سازی حالت تعمیرات" in txt:
                set_maintenance(True)
                await send_msg(cid, "🔒 *حالت تعمیرات فعال شد.*\n\nکاربران عادی دیگر به ربات دسترسی ندارند و کیبورد آن‌ها حذف می‌شود.")
                return
            if "🔓 غیرفعال‌سازی حالت تعمیرات" in txt:
                set_maintenance(False)
                await send_msg(cid, "🔓 *حالت تعمیرات غیرفعال شد.*\n\nربات برای تمام کاربران دوباره فعال است.")
                return
            if "📊 آمار ربات" in txt:
                stats_text = await get_bot_stats()
                await send_msg(cid, stats_text)
                return
            elif "👥 لیست کاربران" in txt:
                await send_msg(cid, get_users_list())
                return
            elif "📢 ارسال همگانی" in txt or "ارسال پیام همگانی" in txt:
                db["admin_state"].update_one(
                    {"_id": cid},
                    {"$set": {"waiting_broadcast": True}},
                    upsert=True,
                )
                await send_msg(cid, "✍️ متن پیام را بفرستید:")
                return

        state_adm = db["admin_state"].find_one({"_id": cid}) or {}
        if state_adm.get("waiting_broadcast"):
            if "بازگشت به منو اصلی" in txt:
                db["admin_state"].update_one(
                    {"_id": cid},
                    {"$set": {"waiting_broadcast": False}},
                    upsert=True,
                )
                await send_msg(cid, "به منوی اصلی بازگشتید:", kb_main(adm))
            else:
                users = list(db["users"].find({}, {"user_id": 1}))
                sc = 0
                for u in users:
                    try:
                        await send_msg(u["user_id"], f"📢 پیام مدیریت:\n\n{txt}")
                        sc += 1
                    except:
                        pass
                db["admin_state"].update_one(
                    {"_id": cid},
                    {"$set": {"waiting_broadcast": False}},
                    upsert=True,
                )
                await send_msg(cid, f"✅ پیام به {sc} کاربر ارسال شد.")
            return

        if "🔙 مرحله قبل" in txt:
            await handle_back_step(cid, uid, adm)
        elif "علاقه‌مندی‌ها" in txt:
            await show_favorites(cid, uid, adm)
        elif "پشتیبانی" in txt:
            await show_support(cid)
        elif "گوش‌به‌زنگ" in txt:
            await register_alert(cid, uid, s)
            
        elif txt == "🔑 رهن و اجاره":
            set_session(uid, flow="rent", khab=None)
            await handle_rent_flow(cid, uid, s, txt)
        elif txt == "🏠 خرید":
            set_session(uid, flow="buy", khab=None)
            from core import handle_start_flow
            await handle_start_flow(cid, uid, "فروش")
            return

        # اضافه شدن مدیریت اختصاصی کلید «جستجوی سریع»
        elif "جستجوی سریع" in txt:
            set_session(uid, flow=None)
            await send_msg(
                cid, 
                "🔍 *جستجوی سریع ملک*\n\n لطفاً کلمات کلیدی مانند؛ محدوده ، تعداد خواب را صحیح تایپ و ارسال کنید\n ( مثال: جنت‌آباد)"
            )
            return
        elif "بازگشت به منو اصلی" in txt or txt == "منوی اصلی":
            set_session(uid, flow=None, khab=None)
            await send_msg(cid, "به منوی اصلی بازگشتید:", kb_main(adm))
            return
            
        else:
            # دریافت آخرین وضعیت سشن
            s = get_session(uid) or {}
            if s.get("flow") == "buy":
                await handle_user_actions(cid, uid, txt, s, adm)
            elif s.get("flow") == "rent":
                await handle_rent_flow(cid, uid, s, txt)
            else:
                # جستجوی متنی آزاد (مثل تایپ کردن عبارت جنت‌آباد)
                keyword = txt.strip()
                res = search_files_by_keyword(keyword, page=1)
                
                if res:
                    await show_results(cid, res, adm)
                else:
                    await send_msg(cid, "❌ متأسفانه موردی با این مشخصات یا کلمه کلیدی یافت نشد.")

    except Exception as e:
        print(f"Error in process_bale_webhook: {e}")
