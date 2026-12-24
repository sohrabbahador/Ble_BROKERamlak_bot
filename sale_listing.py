# sale_listing.py
# ثبت فایل‌های فروش از «کانال فایلینگ» بله، انتشار در «کانال بروکر» و آماده‌سازی داده‌ی سایت.
# این ماژول کاملاً جدا از بقیه‌ی ربات است و فقط وقتی SALE_FILING_CHAT_ID تنظیم شده باشد فعال می‌شود.
# هیچ تصویری ذخیره نمی‌شود؛ فقط شناسه‌ی فایل بله (متن) در دیتابیس می‌ماند.
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import httpx

from config import ADMIN_ID, BASE_URL, db

try:
    import crm_common  # اطلاعات خصوصی برای CRM اپ؛ اگر مشکلی داشت بقیه‌ی ربات بدون تغییر کار می‌کند
except Exception as _crm_import_error:
    print("CRM helpers disabled:", repr(_crm_import_error))
    crm_common = None


# ============================== تنظیمات ==============================
def _env_int(name):
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


SALE_FILING_CHAT_ID = _env_int("SALE_FILING_CHAT_ID")    # کانال فایلینگ خصوصی فروش
SALE_PUBLISH_CHAT_ID = _env_int("SALE_PUBLISH_CHAT_ID")  # کانال بروکر (صفحه انتشار)


def _env_int_list(name):
    out = []
    for part in os.getenv(name, "").replace(";", ",").split(","):
        try:
            out.append(int(part.strip()))
        except ValueError:
            continue
    return out


# کانال(های) فایلینگ ویلایی / کلنگی / زمین؛ شناسه‌ها با کاما جدا می‌شوند (مثلاً -1001234,-1005678).
SALE_LAND_FILING_CHAT_IDS = set(_env_int_list("SALE_LAND_FILING_CHAT_IDS"))
_LAND_UNKNOWN_NOTIFIED = set()
SALE_PHONES = [p.strip() for p in os.getenv("SALE_PHONES", "09123692401,09003692401").split(",") if p.strip()]
SALE_CHANNEL_HANDLE = os.getenv("SALE_CHANNEL_HANDLE", "@BROKER_amlak").strip() or "@BROKER_amlak"

# تنظیم پایدار ارسال فایل‌های فروش به کانال عمومی؛ فقط از داشبورد ادمین تغییر می‌کند.
_SALE_SETTINGS = db["sale_settings"]

def is_sale_channel_publish_enabled():
    setting = _SALE_SETTINGS.find_one({"_id": "channel_publish_enabled"}) or {}
    return setting.get("enabled", True) is not False

def set_sale_channel_publish_enabled(enabled):
    _SALE_SETTINGS.update_one(
        {"_id": "channel_publish_enabled"},
        {"$set": {"enabled": bool(enabled), "updated_at": datetime.utcnow()}},
        upsert=True,
    )
    return bool(enabled)

# ============================== ابزار متن ==============================
_LETTERS = str.maketrans({"ي": "ی", "ك": "ک", "\u200f": "", "\u200e": "", "\ufeff": ""})
_TO_EN = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_TO_FA = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def norm(value):
    """یکسان‌سازی حروف و حذف نویسه‌های نامرئی جهت‌دهی (به‌جز نیم‌فاصله) که گاهی کیبورد یا بله اضافه می‌کند."""
    text = str(value or "").translate(_LETTERS)
    return "".join(ch for ch in text if ch in "\u200c\u200d" or unicodedata.category(ch) != "Cf")


def to_en(value):
    return norm(value).translate(_TO_EN)


def to_fa(value):
    return str(value).translate(_TO_FA)


def squash(value):
    """حذف فاصله، نیم‌فاصله و کشیده برای تطبیق دقیق کلمه‌ها."""
    return re.sub(r"[\s\u200c\u0640]+", "", norm(value))


def md_clean(value):
    """نویسه‌های خاص Markdown بله را از مقدار فیلد حذف می‌کند تا ارسال پیام خراب نشود."""
    return re.sub(r"[*_`\[\]]", "", str(value or "")).strip()


_PHONE_RE = re.compile(r"(?<!\d)(?:\+?98|0)?9\d{9}(?!\d)")


def strip_phones(value):
    """هر شماره‌ی موبایل داخل توضیحات عمومی حذف می‌شود."""
    text = str(value or "")
    return _PHONE_RE.sub("", to_en(text)) if _PHONE_RE.search(to_en(text)) else text


def is_blank(value):
    v = str(value or "").strip()
    return not v or re.fullmatch(r"[\s\-—–_ـ.…:؛;|/\\]+", v) is not None


# ============================== دسته‌بندی ==============================
CATEGORIES = {
    "آپارتمان": {"aliases": ["آپارتمان"], "site": "فروش آپارتمان", "tag": "#فروش_آپارتمان", "basis": "building"},
    "کلنگی": {"aliases": ["کلنگی", "کلنگ"], "site": "فروش کلنگی", "tag": "#فروش_کلنگی", "basis": "land"},
    "ویلایی": {"aliases": ["ویلایی", "ویلا"], "site": "فروش ویلایی", "tag": "#فروش_ویلایی", "basis": "land"},
    "زمین": {"aliases": ["زمین"], "site": "فروش زمین", "tag": "#فروش_زمین", "basis": "land"},
    "تجاری": {"aliases": ["تجاری", "مغازه"], "site": "فروش تجاری", "tag": "#فروش_تجاری", "basis": "building"},
    "اداری": {"aliases": ["اداری"], "site": "فروش اداری", "tag": "#فروش_اداری", "basis": "building"},
    "پیش‌فروش": {"aliases": ["پیشفروش"], "site": "پیش‌فروش", "tag": "#پیش_فروش", "basis": "building"},
}
_COMPOUNDS = [
    ({"زمین", "کلنگی"}, "کلنگی"),
    ({"زمین", "ویلایی"}, "ویلایی"),
    ({"آپارتمان", "پیش‌فروش"}, "پیش‌فروش"),
]


def detect_category(value):
    """برمی‌گرداند (نام دسته، پیام خطا)."""
    raw = norm(value)
    if is_blank(raw):
        return None, "نوع ملک در خط اول (فروش: ...) مشخص نشده است."
    if re.search(r"[/|،,]", raw):
        return None, "در خط اول فقط یک نوع ملک بنویس (منوی «آپارتمان / کلنگی / ...» باید به یک مورد تبدیل شود)."
    squashed = squash(raw)
    hits = {name for name, c in CATEGORIES.items() if any(squash(a) in squashed for a in c["aliases"])}
    if len(hits) == 1:
        return next(iter(hits)), None
    for combo, chosen in _COMPOUNDS:
        if hits == combo:
            return chosen, None
    if not hits:
        return None, "نوع ملک شناخته نشد؛ یکی از آپارتمان، کلنگی، ویلایی، زمین، تجاری، اداری یا پیش فروش را بنویس."
    return None, "در خط اول بیش از یک نوع ملک نوشته شده است."


# ============================== تجزیه‌ی قالب ==============================
_PRIVATE_RE = re.compile(r"^[\s\-—–_=ـ*#]*بخش\s*خصوصی", re.M)
_ALIASES = {"خواب": "تعداد خواب", "قیمت": "قیمت کل", "زیربنا": "متراژ بنا"}


def public_part(text):
    """هر چیز از «بخش خصوصی» به بعد کنار گذاشته می‌شود و هرگز ذخیره یا منتشر نمی‌شود."""
    text = norm(text)
    m = _PRIVATE_RE.search(text)
    return text[:m.start()] if m else text


def _key(raw):
    key = re.sub(r"\s+", " ", norm(raw).replace("\u200c", " ")).strip()
    return _ALIASES.get(key, key)


def parse_fields(text):
    fields = {}
    for line in public_part(text).splitlines():
        line = line.strip()
        if not line or line.startswith("———"):
            continue
        m = re.match(r"^([^:：\n]{1,40}?)\s*[:：]\s*(.*)$", line)
        if not m:
            continue
        key = _key(m.group(1))
        if key:
            fields[key] = m.group(2).strip()
    return fields


def clean_code(value):
    if is_blank(value):
        return ""
    code = re.sub(r"\s+", "", to_en(value)).upper()
    code = re.sub(r"[^\w\-]", "", code, flags=re.U)
    return code[:40]


def is_yes(value):
    v = str(value or "").strip()
    if not v or "❌" in v:
        return False
    if "✅" in v:
        return True
    # «ندارد» شامل «دارد» است؛ فقط «دارد» بدون «ن» پیش از آن بله حساب می‌شود.
    return re.search(r"(?<!ن)دارد|^بله$|^موجود$", v) is not None


# ============================== قیمت ==============================
_UNIT = {"میلیارد": 10 ** 9, "ملیارد": 10 ** 9, "میلیون": 10 ** 6, "ملیون": 10 ** 6, "هزار": 10 ** 3}
_PRICE_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:(میلیارد|ملیارد|میلیون|ملیون|هزار)ی?)?")


def parse_price(value):
    """قیمت را به تومان برمی‌گرداند: (عدد یا None، پیام خطا)."""
    s = re.split(r"[(\[]|قابل|مذاکره|توافق", to_en(value))[0]
    if is_blank(s):
        return None, "قیمت کل خالی یا توافقی است."
    if "ریال" in s:
        return None, "قیمت به ریال نوشته شده؛ لطفاً به تومان بنویس."
    s = re.sub(r"(?<=\d)[/٫](?=\d)", ".", s)
    s = re.sub(r"(?<=\d)[,٬،](?=\d{3}(?!\d))", "", s)
    tokens = _PRICE_TOKEN.findall(s)
    if not tokens:
        return None, "قیمت قابل تشخیص نیست."
    total, prev, units_seen = Decimal(0), None, any(u for _, u in tokens)
    if not units_seen and len(tokens) > 1:
        return None, "واحد قیمت (میلیارد/میلیون) مشخص نیست."
    try:
        for num, unit in tokens:
            amount = Decimal(num)
            if unit:
                mult = _UNIT[unit]
                prev = mult
            elif prev == 10 ** 9:
                mult = prev = 10 ** 6
            elif prev == 10 ** 6:
                mult = prev = 10 ** 3
            elif prev is None:
                mult = 1
            else:
                continue
            total += amount * mult
    except InvalidOperation:
        return None, "قیمت قابل تشخیص نیست."
    value_int = int(total.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if value_int < 1_000_000:
        return None, "واحد قیمت مشخص نیست (مثلاً: 12 میلیارد و 500 میلیون)."
    return value_int, None


def split_price_line(value):
    """مقدار خط «قیمت کل» را به قیمت کل و مقدار دستی «متری» تقسیم می‌کند."""
    parts = re.split(r"[\s|،,;]*متری\s*[:：]?", norm(value), maxsplit=1)
    total = parts[0].strip()
    manual = parts[1].strip() if len(parts) > 1 else ""
    return total, ("" if is_blank(manual) else manual)


def first_number(value):
    m = re.search(r"\d+(?:\.\d+)?", to_en(value))
    if not m:
        return None
    try:
        number = Decimal(m.group(0))
    except InvalidOperation:
        return None
    return number if number > 0 else None


def per_meter(price, meter):
    """قیمت هر متر با ریاضی دقیق و گرد‌شده به ۱۰۰ هزار تومان."""
    if not price or not meter or meter <= 0:
        return None
    raw = Decimal(price) / meter
    step = Decimal(100000)
    rounded = (raw / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step
    if rounded <= 0:
        rounded = raw.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(rounded)


def toman_words(amount, with_unit=True):
    amount = int(amount)
    billions, rest = divmod(amount, 10 ** 9)
    millions, rest = divmod(rest, 10 ** 6)
    thousands, units = divmod(rest, 10 ** 3)
    parts = []
    if billions:
        parts.append("%d میلیارد" % billions)
    if millions:
        parts.append("%d میلیون" % millions)
    if thousands:
        parts.append("%d هزار" % thousands)
    if units:
        parts.append("%d" % units)
    text = to_fa(" و ".join(parts) or "0")
    return text + (" تومان" if with_unit else "")


# ============================== ساخت رکورد و متن انتشار ==============================
def _value(fields, *keys):
    for key in keys:
        val = fields.get(key)
        if val is not None and not is_blank(val):
            return md_clean(strip_phones(val))
    return ""


def _strip_meter_unit(text):
    return re.sub(r"\s*(?:متر(?:ی)?(?:\s*مربع)?|m2|م)\s*$", "", text.strip(), flags=re.I).strip()


def build_record(fields, category, code):
    """همه‌ی مقدارهای محاسبه‌شده؛ برمی‌گرداند (dict، فهرست هشدارها)."""
    cat = CATEGORIES[category]
    warnings = []

    if cat["basis"] == "land":
        meter_text = _value(fields, "متراژ زمین", "عرصه", "متراژ")
    else:
        meter_text = _value(fields, "متراژ", "متراژ بنا", "زیربنا")
    meter_dec = first_number(meter_text)
    if meter_dec is None:
        warnings.append("متراژ پیدا نشد؛ قیمت هر متر محاسبه نمی‌شود.")

    price_raw, manual_unit = split_price_line(fields.get("قیمت کل", ""))
    price, price_error = parse_price(price_raw)
    if price is None:
        warnings.append("قیمت کل: " + price_error + " قیمت هر متر محاسبه نمی‌شود.")

    unit_price = per_meter(price, meter_dec) if (price and meter_dec) else None
    if manual_unit and unit_price:
        manual_value, _ = parse_price(manual_unit)
        if manual_value and abs(manual_value - unit_price) > max(unit_price // 20, 1):
            warnings.append("عدد «متری» نوشته‌شده با محاسبه‌ی ربات (%s) تفاوت دارد؛ محاسبه‌ی ربات ملاک است." % toman_words(unit_price))

    rooms_dec = first_number(_value(fields, "تعداد خواب"))
    rooms = int(rooms_dec) if rooms_dec else None
    khab = ("%s خواب" % to_fa(rooms)) if rooms else None

    floor_text = _value(fields, "طبقه")
    floors_total = _value(fields, "تعداد طبقه")
    units_per_floor = _value(fields, "تعداد واحد در هر طبقه")
    region = _value(fields, "منطقه")
    location = _value(fields, "موقعیت") or region or "موقعیت ثبت نشده"
    header_place = region or location

    amenities = [name for name in ("آسانسور", "پارکینگ", "انباری", "تراس") if is_yes(fields.get(name, ""))]
    deed = _value(fields, "سند")
    living = _value(fields, "وضعیت سکونت")
    description = _value(fields, "توضیحات")
    display_note = re.sub(r"[ \t]{2,}", " ", _value(fields, "توضیحات نمایشی")).strip()[:800]  # فقط برای سایت و اپ‌ها؛ هرگز وارد متن کانال عمومی نمی‌شود
    total_label = md_clean(price_raw)
    if total_label and "تومان" not in total_label:
        total_label += " تومان"

    lines = ["%s «%s»" % (cat["tag"], header_place), "کد %s" % code, "", "📍موقعیت: *%s*" % location, "", "📋 *مشخصات ملک*؛"]
    meter_main = _strip_meter_unit(meter_text)
    if meter_main:
        label = "متراژ زمین" if (cat["basis"] == "land" and (fields.get("متراژ زمین") or fields.get("عرصه"))) else "متراژ"
        extra = (" | %s خواب" % rooms_dec_text(rooms_dec)) if rooms_dec else ""
        lines.append("📏 %s: * %s متر%s *" % (label, meter_main, extra))
    elif rooms_dec:
        lines.append("🛏 تعداد خواب: *%s*" % rooms_dec_text(rooms_dec))
    building = _strip_meter_unit(_value(fields, "متراژ بنا")) if cat["basis"] == "land" else ""
    if building:
        lines.append("🏠 متراژ بنا: * %s متر *" % building)
    if floor_text and floors_total:
        lines.append("🏢 طبقه:* %s (ساختمان %s طبقه)*" % (floor_text, floors_total))
    elif floor_text:
        lines.append("🏢 طبقه: *%s*" % floor_text)
    elif floors_total:
        lines.append("🏢 تعداد طبقات: *%s*" % floors_total)
    if units_per_floor:
        lines.append("👥 تعداد واحد: *%s واحد در هر طبقه*" % units_per_floor)
    for key, emoji in (("سال ساخت", "🏗"), ("بر", "📐"), ("کاربری", "🧭"), ("دهنه", "🪟"),
                       ("تاریخ تحویل", "📅"), ("درصد پیشرفت", "📈"), ("نحوه پرداخت", "💳")):
        val = _value(fields, key)
        if val:
            lines.append("%s %s: *%s*" % (emoji, key, val))
    if amenities:
        lines.append("".join("✅" + name for name in amenities))
    if deed:
        lines.append("📜 سند: *%s*" % deed)
    if living:
        lines.append("🏠 وضعیت سکونت: *%s*" % living)
    lines += ["", "💰 شرایط :"]
    lines.append("  🟢قیمت کل؛* %s*" % (md_clean(total_label) if total_label else "ثبت نشده"))
    if unit_price:
        lines.append("🔹قیمت هر متر؛* %s*" % toman_words(unit_price))
    if description:
        lines += ["", "🌟 *توضیحات*:[%s]" % description]
    lines += ["", " وضعیت: ✅* موجود* است ", "", "📞 *مشاهده تصاویر بیشتر ، اطلاعات تکمیلی و بازدید*"]
    lines += ["📱 " + phone for phone in SALE_PHONES]
    lines += ["", "⚖️ *صفحه خرید و فروش و اطلاعات ملکی:*👇", "🆔 *%s*" % SALE_CHANNEL_HANDLE]
    public_text = "\n".join(lines).strip()

    title_parts = []
    if meter_main:
        title_parts.append(meter_main + " متری")
    if rooms_dec:
        title_parts.append("%s خواب" % rooms_dec_text(rooms_dec))
    title_parts.append(category)
    title = " ".join(title_parts)  # آدرس در خط جداگانه‌ی کارت نمایش داده می‌شود
    floor_digits = re.findall(r"\d+", to_en(floor_text))

    # خط جزئیات زیر امکانات روی کارت سایت (متراژ و خواب در عنوان هستند و تکرار نمی‌شوند)
    info = []
    year = _value(fields, "سال ساخت")
    if year:
        info.append("سال ساخت " + year)
    if floor_text and floors_total:
        info.append("طبقه %s از %s" % (floor_text, floors_total))
    elif floor_text:
        info.append("طبقه " + floor_text)
    elif floors_total:
        info.append("%s طبقه" % floors_total)
    if units_per_floor:
        info.append("%s واحد در هر طبقه" % units_per_floor)
    if building:
        info.append("متراژ بنا %s متر" % building)
    for key in ("بر", "دهنه", "کاربری", "تاریخ تحویل", "درصد پیشرفت", "نحوه پرداخت"):
        val = _value(fields, key)
        if val:
            info.append("%s %s" % (key, val))
    if deed:
        info.append("سند " + deed)
    if living:
        info.append("وضعیت سکونت " + living)
    info = [to_fa(_short(item)) for item in info]

    site_card = {
        "code": code,
        "t": title,
        "a": location,
        "cat": cat["site"],
        "p": int(price // 1_000_000) if price else 0,
        "priceLabel": total_label or "قیمت ثبت نشده",
        "unit": toman_words(unit_price, with_unit=False) if unit_price else "",
        "m": int(meter_dec.quantize(Decimal(1), rounding=ROUND_HALF_UP)) if meter_dec else None,
        "r": rooms,
        "f": int(floor_digits[0]) if floor_digits else "—",
        "x": "، ".join(x for x in ("، ".join(amenities), ("سند " + deed) if deed else "", description) if x),
        "am": amenities,
        "info": info,
        "dn": display_note,
        "y": year or "",
    }
    record = {
        "text": public_text,
        "kind": "فروش",
        "khab": khab,
        "price": price,
        "meter": site_card["m"],
        "location": location,
        "sale_code": code,
        "sale_category": category,
        "unit_price": unit_price,
        "site_card": site_card,
        "display_note": display_note,
    }
    return record, warnings


def _short(text, limit=38):
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def rooms_dec_text(value):
    return to_fa(int(value)) if value == int(value) else to_fa(str(value))


# ============================== ارتباط با بله ==============================
async def _bale(method, payload):
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0)) as client:
            response = await client.post("%s/%s" % (BASE_URL, method), json=payload)
            result = response.json()
            if not (isinstance(result, dict) and result.get("ok")) and method != "deleteMessage":
                print("Sale Bale API not ok (%s): %s" % (method, str(result)[:300]))
            return result
    except Exception as exc:
        print("Sale Bale API error (%s): %r" % (method, exc))
        return None


def _ok(result):
    return bool(result and result.get("ok"))


def _not_modified(result):
    return bool(result) and "not modified" in str(result.get("description", "")).lower()


async def _notify_admin(text):
    await _bale("sendMessage", {"chat_id": ADMIN_ID, "text": text})


def _plain(text):
    return str(text).replace("*", "")


async def _send_with_fallback(method, payload, text_key):
    """اول با Markdown، اگر بله رد کرد بدون Markdown ارسال می‌شود تا فایل منتشرنشده نماند."""
    result = await _bale(method, dict(payload, parse_mode="Markdown"))
    if _ok(result) or _not_modified(result):
        return result
    plain = dict(payload)
    plain[text_key] = _plain(payload[text_key])
    return await _bale(method, plain)


# ============================== دیتابیس ==============================
SALE_FILTER = {"source": "sale_bale", "sale_v2": True}
_pending = db["sale_pending_photos"]
_crm_private = db["sale_crm_private"]  # اطلاعات خصوصی مالک؛ فقط تا زمانی که فایل موجود است و هرگز عمومی نمی‌شود


def _drop_private(code):
    try:
        if code:
            _crm_private.delete_one({"_id": code})
    except Exception as exc:
        print("Sale CRM private delete error:", repr(exc))


def _sync_private(existing, code, text):
    """ذخیره‌ی بخش خصوصی پست؛ اگر پست بخش خصوصی نداشته باشد داده‌ی قبلی دست نمی‌خورد."""
    if crm_common is None:
        return
    try:
        old = (existing or {}).get("sale_code")
        data = crm_common.parse_private(text)
        if old and old != code:  # کد فایل عوض شده است
            previous = _crm_private.find_one({"_id": old})
            _crm_private.delete_one({"_id": old})
            if data is None and previous:
                previous = {k: v for k, v in previous.items() if k != "_id"}
                _crm_private.update_one({"_id": code}, {"$set": previous}, upsert=True)
        if data is not None:
            _crm_private.update_one({"_id": code}, {"$set": dict(data, updated_at=time.time())}, upsert=True)
    except Exception as exc:
        print("Sale CRM private error:", repr(exc))


def init_sale_indexes():
    print("Sale module ready: filing=%s publish=%s" % (SALE_FILING_CHAT_ID, SALE_PUBLISH_CHAT_ID))
    try:
        _pending.create_index("created_at", expireAfterSeconds=86400)
        db["files"].create_index([("sale_v2", 1), ("sale_code", 1)])
        db["files"].create_index([("source_chat_id", 1), ("source_message_id", 1)])
    except Exception as exc:
        print("Sale index error:", repr(exc))


def _best_photo_id(photo_variants):
    variants = [p for p in (photo_variants or []) if isinstance(p, dict) and p.get("file_id")]
    if not variants:
        return None
    return str(max(variants, key=lambda p: p.get("file_size", 0) or 0)["file_id"])


def _merge_photo_ids(doc_filter, new_ids):
    """افزودن اتمی شناسه عکس‌ها؛ لیست قبلی هرگز بازنویسی نمی‌شود."""
    new_ids = [str(x) for x in (new_ids or []) if x]
    if not new_ids:
        return False
    doc = db["files"].find_one(doc_filter, {"_id": 1})
    if not doc:
        return False
    db["files"].update_one({"_id": doc["_id"]}, {"$addToSet": {"photo_ids": {"$each": new_ids}}})
    fresh = db["files"].find_one({"_id": doc["_id"]}, {"photo_ids": 1})
    ids = (fresh or {}).get("photo_ids")
    if isinstance(ids, list):
        db["files"].update_one(
            {"_id": doc["_id"]},
            {"$set": {"photos": json.dumps(ids, ensure_ascii=False), "updated_at": time.time()}}
        )
    return True


def _group_key(chat_id, group_id):
    return "%s:%s" % (chat_id, group_id)


def _append_album_photo(msg):
    """عکس‌های بعدی آلبوم (بدون متن) به فایل مربوط وصل می‌شوند یا موقتاً نگه داشته می‌شوند."""
    group_id = msg.get("media_group_id")
    photo_id = _best_photo_id(msg.get("photo"))
    if not group_id or not photo_id:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    doc_filter = dict(SALE_FILTER, source_chat_id=chat_id, source_media_group_id=str(group_id), is_available=True)
    if _merge_photo_ids(doc_filter, [photo_id]):
        return
    _pending.update_one(
        {"_id": _group_key(chat_id, group_id)},
        {"$addToSet": {"file_ids": photo_id}, "$set": {"created_at": datetime.utcnow()}},
        upsert=True
    )
    _merge_photo_ids(doc_filter, [photo_id])  # اگر فایل همان لحظه ثبت شده باشد


# ============================== انتشار در کانال بروکر ==============================
async def _unpublish(doc):
    target = doc.get("target_message_id")
    if SALE_PUBLISH_CHAT_ID and target:
        await _bale("deleteMessage", {"chat_id": SALE_PUBLISH_CHAT_ID, "message_id": target})
    db["files"].update_one({"_id": doc["_id"]}, {"$set": {"target_message_id": None, "target_has_media": False}})


async def _publish(doc_id, public_text, photo_id):
    """ارسال یا ویرایش پیام فایل فروش در کانال بروکر، در صورت فعال بودن تنظیم ادمین."""
    if not SALE_PUBLISH_CHAT_ID or not is_sale_channel_publish_enabled():
        return False
    doc = db["files"].find_one({"_id": doc_id}) or {}
    chat = SALE_PUBLISH_CHAT_ID
    target = doc.get("target_message_id")
    had_media = bool(doc.get("target_has_media"))
    if not photo_id:
        ids = doc.get("photo_ids") or []
        photo_id = ids[0] if ids else None

    if target:
        done = False
        if had_media:
            result = await _send_with_fallback("editMessageCaption", {"chat_id": chat, "message_id": target, "caption": public_text}, "caption")
            done = _ok(result) or _not_modified(result)
            if not done and photo_id:
                result = await _bale("editMessageMedia", {
                    "chat_id": chat, "message_id": target,
                    "media": {"type": "photo", "media": photo_id, "caption": public_text, "parse_mode": "Markdown"}})
                done = _ok(result) or _not_modified(result)
        else:
            result = await _send_with_fallback("editMessageText", {"chat_id": chat, "message_id": target, "text": public_text}, "text")
            done = _ok(result) or _not_modified(result)
        if done:
            return True
        await _bale("deleteMessage", {"chat_id": chat, "message_id": target})
        db["files"].update_one({"_id": doc_id}, {"$set": {"target_message_id": None, "target_has_media": False}})

    if photo_id:
        result = await _send_with_fallback("sendPhoto", {"chat_id": chat, "photo": photo_id, "caption": public_text}, "caption")
        has_media = True
    else:
        result = await _send_with_fallback("sendMessage", {"chat_id": chat, "text": public_text}, "text")
        has_media = False
    if _ok(result):
        db["files"].update_one(
            {"_id": doc_id},
            {"$set": {"target_message_id": result["result"]["message_id"], "target_has_media": has_media}}
        )
        return True
    print("Sale publish failed:", result)
    return False


# ============================== پردازش پست کانال فایلینگ ==============================
def _find_existing(chat_id, message_id, code):
    doc = db["files"].find_one(dict(SALE_FILTER, source_chat_id=chat_id, source_message_id=message_id))
    if doc:
        return doc
    return db["files"].find_one(dict(SALE_FILTER, sale_code=code))


async def _process_filing(msg, is_edit):
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    print("Sale filing post: message_id=%s text_len=%d photo=%s group=%s edit=%s" % (
        message_id, len(text), bool(msg.get("photo")), msg.get("media_group_id"), is_edit))
    if not text:
        if chat_id in SALE_LAND_FILING_CHAT_IDS:
            # عیب‌یابی کانال ویلایی/کلنگی: ساختار واقعی پیام خالی (بدون متن و عکس) در لاگ نوشته می‌شود.
            try:
                import json as _json
                print("Land channel empty post, raw=%s" % _json.dumps(msg, ensure_ascii=False)[:900])
            except Exception:
                print("Land channel empty post, keys=%s" % list(msg)[:12])
        _append_album_photo(msg)
        return

    fields = parse_fields(text)
    if not any(k in fields for k in ("فروش", "وضعیت", "کد")):
        print("Sale ignored: post is not a template (keys=%s)" % list(fields)[:8])
        return  # پیام عادی کانال، قالب فایل نیست
    code = clean_code(fields.get("کد", ""))
    if not code:
        await _notify_admin("⚠️ پست فروش بدون «کد» بود و ثبت نشد. خط «کد: F-101» را اضافه کن.")
        return

    if is_blank(fields.get("وضعیت", "")):
        await _notify_admin("⚠️ فایل %s بدون خط «وضعیت: موجود / ناموجود» بود؛ تغییری انجام نشد." % code)
        return
    status = squash(fields.get("وضعیت", ""))
    available = ("موجود" in status) and ("ناموجود" not in status)
    existing = _find_existing(chat_id, message_id, code)

    # ---------- ناموجود ----------
    if not available:
        if existing and existing.get("source_chat_id") == chat_id and (
                existing.get("source_message_id") == message_id or existing.get("sale_code") == code):
            await _unpublish(existing)
            db["files"].update_one({"_id": existing["_id"]}, {"$set": {"is_available": False, "updated_at": time.time()}})
            _drop_private(existing.get("sale_code") or code)  # با ناموجود شدن، اطلاعات خصوصی هم حذف می‌شود
            await _notify_admin("🗑 فایل %s ناموجود شد؛ از کانال بروکر و سایت برداشته شد." % code)
        else:
            await _notify_admin("ℹ️ فایل %s در ربات ثبت‌شده نبود؛ تغییری انجام نشد." % code)
        return

    # ---------- موجود ----------
    land_mode = "نوع ملک" in fields  # قالب جدید ویلایی / کلنگی / زمین
    if land_mode:
        import land_listing
        category, category_error = land_listing.detect_land_category(fields.get("نوع ملک", ""))
    else:
        category, category_error = detect_category(fields.get("فروش", ""))
    if not category:
        await _notify_admin("⚠️ فایل %s ثبت نشد: %s" % (code, category_error))
        return

    if existing:
        same_post = existing.get("source_chat_id") == chat_id and existing.get("source_message_id") == message_id
        if not same_post and existing.get("is_available") is not False:
            await _notify_admin("⚠️ کد %s قبلاً برای فایل دیگری ثبت شده و هنوز موجود است؛ فایل قبلی بازنویسی نشد. کد یکتا بنویس." % code)
            return
        if same_post and existing.get("sale_code") != code:
            other = db["files"].find_one(dict(SALE_FILTER, sale_code=code))
            if other and other["_id"] != existing["_id"] and other.get("is_available") is not False:
                await _notify_admin("⚠️ کد %s برای فایل دیگری استفاده شده؛ ویرایش اعمال نشد." % code)
                return

    if land_mode:
        record, warnings = land_listing.build_land_record(fields, category, code)
    else:
        record, warnings = build_record(fields, category, code)
    photo_id = _best_photo_id(msg.get("photo"))
    group_id = msg.get("media_group_id")
    now = time.time()
    base = dict(record, source="sale_bale", sale_v2=True, is_available=True, updated_at=now,
                source_chat_id=chat_id, source_message_id=message_id,
                source_media_group_id=str(group_id) if group_id else None)

    created = False
    try:
        if existing:
            db["files"].update_one({"_id": existing["_id"]}, {"$set": base})
            doc_id = existing["_id"]
            _merge_photo_ids({"_id": doc_id}, [photo_id] if photo_id else [])
        else:
            from core import get_next_sequence_value
            base["id"] = get_next_sequence_value("file_id")
            base["photo_ids"] = [photo_id] if photo_id else []
            base["photos"] = json.dumps(base["photo_ids"], ensure_ascii=False)
            base["target_message_id"] = None
            base["target_has_media"] = False
            doc_id = db["files"].insert_one(base).inserted_id
            created = True
    except Exception as exc:
        print("Sale save error:", repr(exc))
        await _notify_admin("❌ ذخیره فایل %s ناموفق بود: %s" % (code, str(exc)[:160]))
        return

    _sync_private(existing, code, text)

    if group_id:
        pending = _pending.find_one({"_id": _group_key(chat_id, group_id)})
        if pending and pending.get("file_ids"):
            _merge_photo_ids({"_id": doc_id}, pending["file_ids"])

    published = await _publish(doc_id, record["text"], photo_id)
    print("Sale saved: code=%s category=%s created=%s published=%s" % (code, category, created, published))

    if created:
        try:
            from core import check_alerts_and_notify
            fresh = db["files"].find_one({"_id": doc_id}) or {}
            ids = fresh.get("photo_ids") or []
            await check_alerts_and_notify(record["text"], "فروش", record["khab"], record["price"], record["meter"], ids[:1])
        except Exception as exc:
            print("Sale alerts error:", repr(exc))

    summary = ["✅ فایل %s %s شد (%s%s)." % (code, "ثبت" if created else "به‌روزرسانی", category, " + تهاتر" if record.get("barter") else "")]
    summary.append("قیمت کل: %s" % record["site_card"]["priceLabel"])
    summary.append("قیمت هر متر: %s" % (toman_words(record["unit_price"]) if record["unit_price"] else "محاسبه نشد"))
    if not SALE_PUBLISH_CHAT_ID:
        summary.append("انتشار در کانال بروکر: غیرفعال (SALE_PUBLISH_CHAT_ID تنظیم نشده)")
    elif not is_sale_channel_publish_enabled():
        summary.append("انتشار در کانال بروکر: طبق تنظیم ادمین خاموش است؛ فایل در سایت و اپ‌ها ثبت شد.")
    else:
        summary.append("انتشار در کانال بروکر: %s" % ("انجام شد" if published else "ناموفق؛ گزارش اجرا را ببین"))
    summary += ["⚠️ " + w for w in warnings]
    await _notify_admin("\n".join(summary))


# ============================== نقطه‌ی ورود از handlers ==============================
async def handle_sale_channel_post(msg, is_edit=False):
    """True یعنی این پست کانال کامل پردازش شد و مسیر قدیمی نباید اجرا شود."""
    chat = (msg or {}).get("chat") or {}
    chat_id = chat.get("id")
    try:
        text = ((msg or {}).get("text") or (msg or {}).get("caption") or "").strip()
        if text in ("/chatid", "شناسه کانال"):
            print("Sale /chatid -> chat_id=%s title=%s" % (chat_id, chat.get("title", "—")))
            await _notify_admin("شناسه این کانال: %s\nنام: %s" % (chat_id, chat.get("title", "—")))
            return True
        if chat_id in SALE_LAND_FILING_CHAT_IDS:
            await _process_filing(msg, is_edit)
            return True
        if (chat_id is not None and chat_id not in (SALE_FILING_CHAT_ID, SALE_PUBLISH_CHAT_ID)
                and chat_id not in _LAND_UNKNOWN_NOTIFIED and "نوع ملک" in text and re.search(r"کد\s*[:：]", text)):
            _LAND_UNKNOWN_NOTIFIED.add(chat_id)
            await _notify_admin(
                "پستی با قالب ویلایی/کلنگی/زمین از کانالی دریافت شد که برای ثبت فعال نیست.\n"
                "نام: %s\nشناسه: %s\nبرای فعال‌سازی، این شناسه را به متغیر SALE_LAND_FILING_CHAT_IDS در Render اضافه کن "
                "و سرویس را دوباره اجرا کن." % (chat.get("title", "—"), chat_id))
        if SALE_FILING_CHAT_ID is None:
            return False
        if chat_id == SALE_FILING_CHAT_ID:
            await _process_filing(msg, is_edit)
            return True
        if SALE_PUBLISH_CHAT_ID is not None and chat_id == SALE_PUBLISH_CHAT_ID:
            return True  # پست‌های خود ربات در کانال بروکر دوباره ثبت نشوند
        return False
    except Exception as exc:
        print("Sale channel handler error:", repr(exc))
        return chat_id is not None and (chat_id in (SALE_FILING_CHAT_ID, SALE_PUBLISH_CHAT_ID) or chat_id in SALE_LAND_FILING_CHAT_IDS)
