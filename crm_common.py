# crm_common.py
# توابع مشترک ثبت اطلاعات خصوصی فایل برای CRM اپ (بدون دیتابیس و بدون شبکه).
# بخش خصوصی پست کانال فایلینگ فقط در یک مجموعه‌ی جدا و محافظت‌شده نگه‌داری می‌شود،
# هرگز در آدرس‌های عمومی و سایت نمی‌آید و با ناموجود شدن فایل حذف می‌شود.
import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_LETTERS = str.maketrans({"ي": "ی", "ك": "ک", "\u200f": "", "\u200e": "", "\ufeff": ""})
_TO_EN = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def norm(value):
    text = str(value or "").translate(_LETTERS)
    return "".join(ch for ch in text if ch in "\u200c\u200d" or unicodedata.category(ch) != "Cf")


def to_en(value):
    return norm(value).translate(_TO_EN)


def is_blank(value):
    v = str(value or "").strip()
    return not v or re.fullmatch(r"[\s\-—–_ـ.…:؛;|/\\]+", v) is not None


# ============================== بخش خصوصی ==============================
_PRIVATE_RE = re.compile(r"^[\s\-—–_=ـ*#]*بخش\s*خصوصی[^\n]*$", re.M)

_PRIVATE_ALIASES = {
    "owner": ("مالک", "نام مالک", "نام و نام خانوادگی مالک"),
    "phone": ("تلفن مالک", "شماره مالک", "موبایل مالک", "تلفن", "تلفن1", "شماره تماس", "موبایل", "شماره موبایل"),
    "address": ("آدرس دقیق", "آدرس"),
    "visit": ("نحوه بازدید",),
    "commission": ("کمیسیون",),
    "notes": ("توضیحات", "توضیحات داخلی", "یادداشت", "توضیحات خصوصی"),
    "listed": ("زمان درج آگهی یا گفتگو", "زمان درج"),
    # فیلدهای بخش خصوصی قالب ویلایی / کلنگی / زمین
    "owners_count": ("تعداد مالکین",),
    "other_owners": ("مشخصات سایر مالکین",),
    "agreed": ("قیمت مورد توافق",),
    "minprice": ("حداقل قیمت فروش",),
    "docs": ("وضعیت مدارک",),
    "source": ("منبع فایل",),
    "result": ("نتیجه",),
}
_ALIAS_TO_FIELD = {alias: field for field, aliases in _PRIVATE_ALIASES.items() for alias in aliases}
PRIVATE_FIELDS = tuple(_PRIVATE_ALIASES)


def private_part(text):
    """متن بعد از «بخش خصوصی»؛ None اگر پست بخش خصوصی نداشته باشد."""
    text = norm(text)
    match = _PRIVATE_RE.search(text)
    return text[match.end():] if match else None


def normalize_phone(value):
    digits = re.sub(r"[\s\-]+", "", to_en(value))
    mobile = re.search(r"(?<!\d)(?:\+?98|0)?(9\d{9})(?!\d)", digits)
    if mobile:
        return "0" + mobile.group(1)
    return re.sub(r"[^\d+]", "", digits)[:20]


def parse_private(text):
    """فیلدهای بخش خصوصی؛ None اگر پست بخش خصوصی نداشته باشد."""
    part = private_part(text)
    if part is None:
        return None
    data = {field: "" for field in PRIVATE_FIELDS}
    for line in part.splitlines():
        line = line.strip()
        match = re.match(r"^([^:：\n]{1,40}?)\s*[:：]\s*(.*)$", line)
        if not match:
            continue
        key = re.sub(r"\s+", " ", match.group(1).replace("\u200c", " ")).strip()
        field = _ALIAS_TO_FIELD.get(key)
        if not field:
            continue
        value = match.group(2).strip()
        data[field] = "" if is_blank(value) else value[:500]
    if data["phone"]:
        data["phone"] = normalize_phone(data["phone"])
    return data


# ============================== مبلغ و کمیسیون ==============================
_UNIT = {"میلیارد": 10 ** 9, "ملیارد": 10 ** 9, "میلیون": 10 ** 6, "ملیون": 10 ** 6, "هزار": 10 ** 3}
_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:(میلیارد|ملیارد|میلیون|ملیون|هزار)ی?)?")


def parse_toman(value):
    """مبلغ به تومان (int) یا None."""
    s = re.split(r"[(\[]|قابل|مذاکره|توافق", to_en(value))[0]
    if is_blank(s) or "ریال" in s:
        return None
    s = re.sub(r"(?<=\d)[/٫](?=\d)", ".", s)
    s = re.sub(r"(?<=\d)[,٬،](?=\d{3}(?!\d))", "", s)
    tokens = _TOKEN.findall(s)
    if not tokens:
        return None
    if not any(unit for _, unit in tokens) and len(tokens) > 1:
        return None
    total, prev = Decimal(0), None
    try:
        for number, unit in tokens:
            amount = Decimal(number)
            if unit:
                mult = prev = _UNIT[unit]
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
        return None
    value_int = int(total.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return value_int if value_int >= 1_000_000 else None


def to_million(toman):
    return int((Decimal(int(toman)) / Decimal(10 ** 6)).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if toman else 0


def commission_million(text, base_million=0):
    """کمیسیون به میلیون تومان؛ ۰ اگر قابل تشخیص نباشد (متن اصلی جدا نگه داشته می‌شود)."""
    raw = to_en(text)
    if is_blank(raw):
        return 0
    if "درصد" in raw or "%" in raw:
        if not base_million:
            return 0
        if re.search(r"نیم\s*درصد", raw):
            percent = Decimal("0.5")
        else:
            m = re.search(r"(\d+(?:[./]\d+)?)\s*(?:درصد|%)", raw)
            if not m:
                return 0
            try:
                percent = Decimal(m.group(1).replace("/", "."))
            except InvalidOperation:
                return 0
        return int((Decimal(base_million) * percent / Decimal(100)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    amount = parse_toman(raw)
    return to_million(amount) if amount else 0


# ============================== رکورد خروجی ==============================
def build_record(src, ty, code, base, private, updated_ms):
    """رکورد متنی فایل برای اپ؛ private می‌تواند خالی باشد."""
    private = private or {}
    price_million = int(base.get("p") or 0)
    extra_notes = [
        "%s: %s" % (label, private[key]) for key, label in (
            ("owners_count", "تعداد مالکین"), ("other_owners", "مشخصات سایر مالکین"),
            ("agreed", "قیمت مورد توافق"), ("minprice", "حداقل قیمت فروش"),
            ("docs", "وضعیت مدارک"), ("source", "منبع فایل"), ("result", "نتیجه")) if private.get(key)]
    notes_text = "\n".join(x for x in [str(private.get("notes") or "")] + extra_notes if x)
    record = {
        "code": str(code),
        "src": src,
        "ty": ty,
        "t": str(base.get("t") or ""),
        "a": str(base.get("a") or ""),
        "p": price_million,
        "m": base.get("m") or 0,
        "r": base.get("r") or 0,
        "f": base.get("f") if base.get("f") not in (None, "") else "—",
        "x": str(base.get("x") or "")[:200],
        "pl": str(base.get("pl") or ""),
        "ow": str(private.get("owner") or ""),
        "op": str(private.get("phone") or ""),
        "cm": commission_million(private.get("commission", ""), price_million if ty == "فروش" else 0),
        "cmt": str(private.get("commission") or ""),
        "ad": str(private.get("address") or ""),
        "vm": str(private.get("visit") or ""),
        "nt": notes_text,
        "u": int(updated_ms or 0),
    }
    if base.get("bt"):
        record["bt"] = 1  # فایل تهاتری: در دسته‌ی تهاتر هم نمایش داده می‌شود
    if base.get("ct"):
        record["ct"] = int(base["ct"])
    if base.get("y"):
        record["y"] = str(base["y"])[:20]  # سال ساخت (متن؛ پنل آن را به سال شمسی تبدیل می‌کند)
    if base.get("dn"):
        record["dn"] = str(base["dn"])[:800]  # توضیحات نمایشی برای پنل
    return record
