# land_listing.py
# ثبت فایل‌های «ویلایی، کلنگی و زمین» با قالب اختصاصی (کد K-، بخش خصوصی جدا، تهاتر).
# این ماژول فقط از sale_listing.py فراخوانی می‌شود و مسیر فروش آپارتمان و رهن و اجاره را تغییر نمی‌دهد.
import re
from decimal import Decimal, ROUND_HALF_UP

from sale_listing import (
    CATEGORIES, SALE_CHANNEL_HANDLE, SALE_PHONES, _short, _strip_meter_unit, _value, first_number,
    is_blank, md_clean, norm, parse_price, per_meter, split_price_line, squash, to_fa, toman_words,
)

LAND_TYPES = ("ویلایی", "کلنگی", "زمین")
_HEADER_RE = re.compile(r"^(?:فروش|تهاتر)(?:\s*/\s*(?:فروش|تهاتر))?$")


def is_land_template(fields):
    """قالب جدید با خط «نوع ملک:» شناخته می‌شود؛ قالب قدیمی فروش آن را ندارد."""
    return "نوع ملک" in fields


def detect_land_category(value):
    raw = norm(value)
    if is_blank(raw):
        return None, "نوع ملک مشخص نشده است (ویلایی، کلنگی یا زمین)."
    sq = squash(raw)
    hits = {name for name in LAND_TYPES if any(squash(a) in sq for a in CATEGORIES[name]["aliases"])}
    if len(hits) == 1:
        return next(iter(hits)), None
    if hits == {"زمین", "کلنگی"}:
        return "کلنگی", None
    if hits == {"زمین", "ویلایی"}:
        return "ویلایی", None
    if not hits:
        return None, "نوع ملک در این مسیر باید «ویلایی»، «کلنگی» یا «زمین» باشد."
    return None, "در «نوع ملک» بیش از یک نوع نوشته شده است."


def detect_barter(fields):
    """تهاتر فقط از عنوان (خط اول) یا شرایط معامله / مشخصات ملک مورد تهاتر تشخیص داده می‌شود."""
    for key in fields:
        if _HEADER_RE.match(key.strip()) and "تهاتر" in key:
            return True
    blob = " ".join(str(fields.get(k, "")) for k in ("شرایط معامله", "نوع ملک مورد تهاتر", "ارزش ملک مورد تهاتر"))
    return bool(re.search(r"تهاتر|معاوضه", norm(blob)))


def _meter(fields, *keys):
    return _strip_meter_unit(_value(fields, *keys))


def build_land_record(fields, category, code):
    """همان خروجی build_record فروش (متن انتشار + کارت سایت)، برای قالب جدید؛ برمی‌گرداند (record، هشدارها)."""
    cat = CATEGORIES[category]
    warnings = []
    barter = detect_barter(fields)

    land_text = _meter(fields, "متراژ زمین", "عرصه", "متراژ")
    meter_dec = first_number(land_text)
    if meter_dec is None:
        warnings.append("متراژ زمین پیدا نشد؛ قیمت هر متر محاسبه نمی‌شود.")
    built = _meter(fields, "متراژ زیربنا", "متراژ بنا", "زیربنا")

    price_raw, _ = split_price_line(fields.get("قیمت کل", ""))
    price, price_error = parse_price(price_raw)
    if price is None:
        warnings.append("قیمت کل: " + price_error + " قیمت هر متر محاسبه نمی‌شود.")
    unit_price = per_meter(price, meter_dec) if (price and meter_dec) else None
    given_unit, _ = parse_price(fields.get("قیمت هر متر", "")) if not is_blank(fields.get("قیمت هر متر", "")) else (None, None)
    if given_unit and unit_price and abs(given_unit - unit_price) > max(unit_price // 20, 1):
        warnings.append("«قیمت هر متر» نوشته‌شده با محاسبه‌ی ربات (%s) تفاوت دارد؛ محاسبه‌ی ربات ملاک است." % toman_words(unit_price))

    region = _value(fields, "منطقه")
    location = _value(fields, "موقعیت") or region or "موقعیت ثبت نشده"
    header_place = region or location
    total_label = md_clean(price_raw)
    if total_label and "تومان" not in total_label:
        total_label += " تومان"

    pairs = [  # (کلید، ایموجی) به ترتیب قالب
        ("جهت ملک", "🧭"), ("گذر", "🛣"), ("بر", "📐"), ("وضعیت بنا", "🏚"), ("تعداد طبقه", "🏢"),
        ("تعداد واحد", "👥"), ("سال ساخت", "🏗"), ("میزان اصلاحی", "✂️"), ("نوع کاربری", "🏷"),
        ("سند", "📜"), ("شرایط معامله", "🤝"),
    ]
    values = {key: _value(fields, key) for key, _ in pairs}
    swap_type = _value(fields, "نوع ملک مورد تهاتر")
    swap_value = _value(fields, "ارزش ملک مورد تهاتر")
    description = _value(fields, "توضیحات عمومی", "توضیحات")
    display_note = re.sub(r"[ \t]{2,}", " ", _value(fields, "توضیحات نمایشی")).strip()[:800]  # فقط برای سایت و اپ‌ها؛ هرگز وارد متن کانال عمومی نمی‌شود

    tags = cat["tag"] + (" #تهاتر" if barter else "")
    lines = ["%s «%s»" % (tags, header_place), "کد %s" % code, "", "📍موقعیت: *%s*" % location, "", "📋 *مشخصات ملک*؛"]
    if land_text:
        lines.append("📏 متراژ زمین: * %s متر *" % land_text)
    if built:
        lines.append("🏠 متراژ زیربنا: * %s متر *" % built)
    for key, emoji in pairs:
        if values[key]:
            lines.append("%s %s: *%s*" % (emoji, key, values[key]))
    if barter and (swap_type or swap_value):
        lines.append("🔄 تهاتر با: *%s*" % " | ".join(x for x in (swap_type, ("ارزش " + swap_value) if swap_value else "") if x))
    lines += ["", "💰 شرایط :", "  🟢قیمت کل؛* %s*" % (md_clean(total_label) if total_label else "ثبت نشده")]
    if unit_price:
        lines.append("🔹قیمت هر متر؛* %s*" % toman_words(unit_price))
    if description:
        lines += ["", "🌟 *توضیحات*:[%s]" % description]
    lines += ["", " وضعیت: ✅* موجود* است ", "", "📞 *مشاهده تصاویر بیشتر ، اطلاعات تکمیلی و بازدید*"]
    lines += ["📱 " + phone for phone in SALE_PHONES]
    lines += ["", "⚖️ *صفحه خرید و فروش و اطلاعات ملکی:*👇", "🆔 *%s*" % SALE_CHANNEL_HANDLE]
    public_text = "\n".join(lines).strip()

    title = " ".join(x for x in ((land_text + " متری") if land_text else "", category) if x)
    info = []
    for key in ("سال ساخت",):
        if values[key]:
            info.append("%s %s" % (key, values[key]))
    if built:
        info.append("متراژ زیربنا %s متر" % built)
    for key in ("جهت ملک", "گذر", "بر", "وضعیت بنا", "تعداد طبقه", "تعداد واحد", "میزان اصلاحی", "نوع کاربری", "سند"):
        if values[key]:
            info.append("%s %s" % (key, values[key]))
    if barter:
        info.append("تهاتر " + (swap_type or "قابل انجام"))
    info = [to_fa(_short(item)) for item in info]

    site_card = {
        "code": code, "t": title, "a": location, "cat": cat["site"],
        "p": int(price // 1_000_000) if price else 0,
        "priceLabel": total_label or "قیمت ثبت نشده",
        "unit": toman_words(unit_price, with_unit=False) if unit_price else "",
        "m": int(meter_dec.quantize(Decimal(1), rounding=ROUND_HALF_UP)) if meter_dec else None,
        "r": None, "f": "—",
        "x": "، ".join(x for x in (values["شرایط معامله"], ("سند " + values["سند"]) if values["سند"] else "", description) if x),
        "am": [], "info": info, "barter": barter,
        "dn": display_note, "y": values["سال ساخت"] or "",
    }
    record = {
        "text": public_text, "kind": "فروش", "khab": None, "price": price, "meter": site_card["m"],
        "location": location, "sale_code": code, "sale_category": category, "unit_price": unit_price,
        "site_card": site_card, "barter": barter, "land_v3": True,
        "display_note": display_note,
    }
    return record, warnings
