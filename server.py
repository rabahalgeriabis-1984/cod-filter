import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", str(BASE_DIR / "cod_filter.db")))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "5070"))
AUTO_SHUTDOWN = ("--auto-shutdown" in sys.argv) or (os.environ.get("AUTO_SHUTDOWN") == "1")
IDLE_SHUTDOWN_SECONDS = 15

SESSION_TTL_SECONDS = 12 * 3600
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 60
MAX_BODY_BYTES = 1024 * 1024  # 1 MB

ALLOWED_STATUSES = {
    "قيد الانتظار",
    "مؤكد",
    "لم يرد",
    "ملغى",
    "مُصدّر لـ ZR Express",
}
ALLOWED_DELIVERY_TYPES = {"للمكتب", "للمنزل"}

LAST_PING = time.time()
DASHBOARD_OPENED = False

SESSION_LOCK = threading.Lock()
SESSIONS: dict[str, float] = {}
FAILED_LOGINS: dict[str, dict[str, float]] = {}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def auto_shutdown_watcher():
    while True:
        time.sleep(3)
        if AUTO_SHUTDOWN and DASHBOARD_OPENED and (time.time() - LAST_PING > IDLE_SHUTDOWN_SECONDS):
            os._exit(0)


def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def hash_pin(pin: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_pin(stored: str, candidate: str) -> bool:
    if stored.startswith("pbkdf2_sha256$"):
        parts = stored.split("$")
        if len(parts) != 3:
            return False
        _, salt, expected_hex = parts
        dk = hashlib.pbkdf2_hmac("sha256", candidate.encode("utf-8"), salt.encode("utf-8"), 100_000)
        return hmac.compare_digest(dk.hex(), expected_hex)
    return hmac.compare_digest(stored, candidate)


def init_db():
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                client_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                wilaya TEXT NOT NULL,
                commune TEXT NOT NULL,
                product_name TEXT NOT NULL,
                unit_price INTEGER NOT NULL DEFAULT 0,
                quantity INTEGER NOT NULL DEFAULT 1,
                delivery_type TEXT NOT NULL DEFAULT 'للمكتب',
                delivery_price INTEGER NOT NULL DEFAULT 0,
                total_price INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'TikTok Ads',
                score INTEGER NOT NULL DEFAULT 50,
                risk_label TEXT NOT NULL DEFAULT 'متوسط',
                status TEXT NOT NULL DEFAULT 'قيد الانتظار'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                price INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                store_title TEXT NOT NULL,
                store_subtitle TEXT NOT NULL,
                admin_pin TEXT NOT NULL DEFAULT '1234',
                default_desk_fee INTEGER NOT NULL DEFAULT 450,
                default_home_fee INTEGER NOT NULL DEFAULT 750
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO settings
            (id, store_title, store_subtitle, admin_pin, default_desk_fee, default_home_fee)
            VALUES (1, 'Smartech COD Shield | نظام فلترة وتأكيد الطلبيات', 'إدارة المنتجات، أسعار التوصيل، وتصدير الطلبيات المؤكدة إلى ZR Express', '1234', 450, 750)
            """
        )
        count_p = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
        if count_p == 0:
            conn.execute("INSERT INTO products (name, price) VALUES ('Soundcore A7PRO', 4500)")
        conn.commit()


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("00213") and len(digits) == 14:
        digits = "0" + digits[5:]
    elif digits.startswith("213") and len(digits) == 12:
        digits = "0" + digits[3:]
    elif len(digits) == 9 and digits.startswith(("5", "6", "7")):
        digits = "0" + digits
    return digits


def evaluate_order(conn, phone: str, wilaya: str, commune: str, client_name: str):
    norm_phone = normalize_phone(phone)
    score = 50

    if len(norm_phone) == 10 and norm_phone.startswith(("05", "06", "07")):
        score += 25
    else:
        score -= 35

    if wilaya.strip() and commune.strip():
        score += 15
    else:
        score -= 20

    if len(client_name.strip()) >= 3:
        score += 10
    else:
        score -= 15

    existing_phones = conn.execute("SELECT phone FROM orders").fetchall()
    if norm_phone:
        is_dup = any(normalize_phone(r["phone"]) == norm_phone for r in existing_phones)
    else:
        is_dup = any(r["phone"].strip() == phone.strip() for r in existing_phones)
    if is_dup:
        score -= 30

    score = max(0, min(100, score))
    if score >= 75:
        risk_label = "موثوق (أخضر)"
    elif score >= 45:
        risk_label = "يحتاج تأكيد (برتقالي)"
    else:
        risk_label = "مشكوك فيه (أحمر)"

    return score, risk_label


def sanitize_csv_cell(value) -> str:
    text = str(value if value is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def parse_int(value, field_name: str, min_val: int = 0, max_val: int | None = None) -> int:
    if isinstance(value, bool):
        raise ApiError(f"قيمة غير صالحة للحقل: {field_name}", 400)
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ApiError(f"يجب أن يكون الحقل {field_name} رقماً صحيحاً", 400)
    if num < min_val:
        raise ApiError(f"قيمة الحقل {field_name} يجب أن تكون {min_val} على الأقل", 400)
    if max_val is not None and num > max_val:
        raise ApiError(f"قيمة الحقل {field_name} يجب ألا تتجاوز {max_val}", 400)
    return num


def parse_positive_id(raw_id: str) -> int:
    try:
        val = int(raw_id)
        if val <= 0:
            raise ValueError
        return val
    except ValueError:
        raise ApiError("معرّف غير صالح", 400)


WILAYA_TARIFFS = {
    "01 - أدرار": {"home": 1400, "desk": 970},
    "02 - الشلف": {"home": 800, "desk": 520},
    "03 - الأغواط": {"home": 950, "desk": 670},
    "04 - أم البواقي": {"home": 750, "desk": 520},
    "05 - باتنة": {"home": 700, "desk": 520},
    "06 - بجاية": {"home": 800, "desk": 520},
    "07 - بسكرة": {"home": 500, "desk": 370},
    "08 - بشار": {"home": 1100, "desk": 720},
    "09 - البليدة": {"home": 800, "desk": 520},
    "10 - البويرة": {"home": 750, "desk": 520},
    "11 - تمنراست": {"home": 1600, "desk": 1120},
    "12 - تبسة": {"home": 800, "desk": 520},
    "13 - تلمسان": {"home": 950, "desk": 620},
    "14 - تيارت": {"home": 800, "desk": 520},
    "15 - تيزي وزو": {"home": 800, "desk": 520},
    "16 - الجزائر": {"home": 650, "desk": 520},
    "17 - الجلفة": {"home": 950, "desk": 570},
    "18 - جيجل": {"home": 800, "desk": 520},
    "19 - سطيف": {"home": 750, "desk": 520},
    "20 - سعيدة": {"home": 800, "desk": 570},
    "21 - سكيكدة": {"home": 750, "desk": 520},
    "22 - سيدي بلعباس": {"home": 800, "desk": 520},
    "23 - عنابة": {"home": 800, "desk": 520},
    "24 - قالمة": {"home": 750, "desk": 520},
    "25 - قسنطينة": {"home": 750, "desk": 520},
    "26 - المدية": {"home": 800, "desk": 520},
    "27 - مستغانم": {"home": 800, "desk": 520},
    "28 - المسيلة": {"home": 800, "desk": 570},
    "29 - معسكر": {"home": 800, "desk": 520},
    "30 - ورقلة": {"home": 950, "desk": 670},
    "31 - وهران": {"home": 800, "desk": 520},
    "32 - البيض": {"home": 1100, "desk": 670},
    "33 - إليزي": {"home": None, "desk": None},
    "34 - برج بوعريريج": {"home": 750, "desk": 520},
    "35 - بومرداس": {"home": 750, "desk": 520},
    "36 - الطارف": {"home": 800, "desk": 520},
    "37 - تندوف": {"home": None, "desk": None},
    "38 - تيسمسيلت": {"home": 800, "desk": 520},
    "39 - الوادي": {"home": 900, "desk": 670},
    "40 - خنشلة": {"home": 600, "desk": 520},
    "41 - سوق أهراس": {"home": 700, "desk": 520},
    "42 - تيبازة": {"home": 800, "desk": 520},
    "43 - ميلة": {"home": 700, "desk": 520},
    "44 - عين الدفلى": {"home": 800, "desk": 520},
    "45 - النعامة": {"home": 1100, "desk": 670},
    "46 - عين تموشنت": {"home": 850, "desk": 520},
    "47 - غرداية": {"home": 950, "desk": 670},
    "48 - غليزان": {"home": 800, "desk": 520},
    "49 - تيميمون": {"home": 1400, "desk": None},
    "50 - برج باجي مختار": {"home": None, "desk": None},
    "51 - أولاد جلال": {"home": 950, "desk": 520},
    "52 - بني عباس": {"home": 1000, "desk": 970},
    "53 - إن صالح": {"home": 1600, "desk": None},
    "54 - إن قزام": {"home": 1600, "desk": None},
    "55 - تقرت": {"home": 950, "desk": 670},
    "56 - جانت": {"home": None, "desk": None},
    "57 - المغير": {"home": 900, "desk": None},
    "58 - المنيعة": {"home": 1000, "desk": None},
}


def get_wilaya_delivery_fee(wilaya: str, delivery_type: str, default_desk: int, default_home: int) -> int | None:
    tariff = WILAYA_TARIFFS.get(wilaya)
    if tariff is not None:
        return tariff["home"] if delivery_type == "للمنزل" else tariff["desk"]
    return default_home if delivery_type == "للمنزل" else default_desk


WILAYAS_JS = """
    const ALL_WILAYAS_COMMUNES = {
      "01 - أدرار": ["أدرار", "رقان", "تيميمون", "أولف", "أوقروت", "أخرى (إدخال يدوي)"],
      "02 - الشلف": ["الشلف", "تنس", "أبو الحسن", "الكريمية", "وادي الفضة", "أخرى (إدخال يدوي)"],
      "03 - الأغواط": ["الأغواط", "آفلو", "قصر الحيران", "بريدة", "أخرى (إدخال يدوي)"],
      "04 - أم البواقي": ["أم البواقي", "عين البيضاء", "عين مليلة", "مسكيانة", "أخرى (إدخال يدوي)"],
      "05 - باتنة": ["باتنة", "بريكة", "عين التوتة", "مروانة", "أريس", "أخرى (إدخال يدوي)"],
      "06 - بجاية": ["بجاية", "أقبو", "سيدي عيش", "خراطة", "تازمالت", "أخرى (إدخال يدوي)"],
      "07 - بسكرة": ["بسكرة الوسط", "سيدي عقبة", "القنطرة", "طولقة", "الوطاية", "فوغالة", "ليوة", "جمورة", "أخرى (إدخال يدوي)"],
      "08 - بشار": ["بشار", "العبادلة", "القنادسة", "بني عباس", "أخرى (إدخال يدوي)"],
      "09 - البليدة": ["البليدة", "بوفاريك", "الأربعاء", "مفتاح", "بني مراد", "أخرى (إدخال يدوي)"],
      "10 - البويرة": ["البويرة", "الأخضرية", "سور الغزلان", "بشلول", "أخرى (إدخال يدوي)"],
      "11 - تمنراست": ["تمنراست", "إن صالح", "تازروك", "أخرى (إدخال يدوي)"],
      "12 - تبسة": ["تبسة", "العوينات", "الشريعة", "بئر العاتر", "الونزة", "أخرى (إدخال يدوي)"],
      "13 - تلمسان": ["تلمسان", "مغنية", "الغزوات", "سبدو", "رمشي", "أخرى (إدخال يدوي)"],
      "14 - تيارت": ["تيارت", "قصر الشلالة", "السوقر", "مهدية", "أخرى (إدخال يدوي)"],
      "15 - تيزي وزو": ["تيزي وزو", "عزازقة", "ذراع الميزان", "تيغزيرت", "أخرى (إدخال يدوي)"],
      "16 - الجزائر": ["الجزائر الوسطى", "باب الواد", "الحراش", "بئر مراد رايس", "الدار البيضاء", "الشراقة", "رويبة", "أخرى (إدخال يدوي)"],
      "17 - الجلفة": ["الجلفة", "مسعد", "عين وسارة", "حاسي بحبح", "أخرى (إدخال يدوي)"],
      "18 - جيجل": ["جيجل", "الطاهير", "الميلية", "الشقفة", "أخرى (إدخال يدوي)"],
      "19 - سطيف": ["سطيف", "العلمة", "عين ولمان", "بوقاعة", "عين أرنات", "أخرى (إدخال يدوي)"],
      "20 - سعيدة": ["سعيدة", "يوب", "الحساسنة", "أخرى (إدخال يدوي)"],
      "21 - سكيكدة": ["سكيكدة", "عزابة", "القل", "تمالوس", "أخرى (إدخال يدوي)"],
      "22 - سيدي بلعباس": ["سيدي بلعباس", "تلاغ", "بن باديس", "سفيزف", "أخرى (إدخال يدوي)"],
      "23 - عنابة": ["عنابة", "الحجار", "البوني", "برحال", "أخرى (إدخال يدوي)"],
      "24 - قالمة": ["قالمة", "وادي الزناتي", "بوشقوف", "هيليوبوليس", "أخرى (إدخال يدوي)"],
      "25 - قسنطينة": ["قسنطينة", "الخروب", "عين السمارة", "حامة بوزيان", "زيغود يوسف", "أخرى (إدخال يدوي)"],
      "26 - المدية": ["المدية", "البرواقية", "قصر البخاري", "بني سليمان", "أخرى (إدخال يدوي)"],
      "27 - مستغانم": ["مستغانم", "سيدي علي", "ماسرة", "عين تادلس", "أخرى (إدخال يدوي)"],
      "28 - المسيلة": ["المسيلة", "بوسعادة", "سيدي عيسى", "مقرة", "أخرى (إدخال يدوي)"],
      "29 - معسكر": ["معسكر", "المحمدية", "سيغ", "تيغنيف", "أخرى (إدخال يدوي)"],
      "30 - ورقلة": ["ورقلة", "حاسي مسعود", "الرويسات", "تقرت", "أخرى (إدخال يدوي)"],
      "31 - وهران": ["وهران", "السانيا", "بئر الجير", "عين الترك", "أرزيو", "أخرى (إدخال يدوي)"],
      "32 - البيض": ["البيض", "الأبيض سيدي الشيخ", "بوقطب", "أخرى (إدخال يدوي)"],
      "33 - إليزي": ["إليزي", "إن أمناس", "جانت", "أخرى (إدخال يدوي)"],
      "34 - برج بوعريريج": ["برج بوعريريج", "رأس الوادي", "المنصورة", "مجانة", "أخرى (إدخال يدوي)"],
      "35 - بومرداس": ["بومرداس", "الثنية", "برج منايل", "خميستي", "أخرى (إدخال يدوي)"],
      "36 - الطارف": ["الطارف", "القالة", "البسباس", "بن مهيدي", "أخرى (إدخال يدوي)"],
      "37 - تندوف": ["تندوف", "أم العسل", "أخرى (إدخال يدوي)"],
      "38 - تيسمسيلت": ["تيسمسيلت", "ثنية الحد", "برج بونعامة", "أخرى (إدخال يدوي)"],
      "39 - الوادي": ["الوادي", "الرباح", "الدبيلة", "قمار", "المغير", "أخرى (إدخال يدوي)"],
      "40 - خنشلة": ["خنشلة", "قايس", "ششار", "أولاد رشاش", "أخرى (إدخال يدوي)"],
      "41 - سوق أهراس": ["سوق أهراس", "سدراتة", "مداوروش", "تاورة", "أخرى (إدخال يدوي)"],
      "42 - تيبازة": ["تيبازة", "القليعة", "شرشال", "حجوط", "فوكة", "أخرى (إدخال يدوي)"],
      "43 - ميلة": ["ميلة", "شلغوم العيد", "فرجيوة", "تاجنانت", "أخرى (إدخال يدوي)"],
      "44 - عين الدفلى": ["عين الدفلى", "خميس مليانة", "العطاف", "مليانة", "أخرى (إدخال يدوي)"],
      "45 - النعامة": ["النعامة", "المشرية", "عين الصفراء", "أخرى (إدخال يدوي)"],
      "46 - عين تموشنت": ["عين تموشنت", "بني صاف", "حمام بوحجر", "أخرى (إدخال يدوي)"],
      "47 - غرداية": ["غرداية", "متليلي", "القرارة", "بريان", "أخرى (إدخال يدوي)"],
      "48 - غليزان": ["غليزان", "وادي رهيو", "مازونة", "يلل", "أخرى (إدخال يدوي)"],
      "49 - تيميمون": ["تيميمون", "أوقروت", "شروين", "أخرى (إدخال يدوي)"],
      "50 - برج باجي مختار": ["برج باجي مختار", "تيمياوين", "أخرى (إدخال يدوي)"],
      "51 - أولاد جلال": ["أولاد جلال", "سيدي خالد", "الدوسن", "رأس الميعاد", "أخرى (إدخال يدوي)"],
      "52 - بني عباس": ["بني عباس", "إقلي", "كرزاز", "أخرى (إدخال يدوي)"],
      "53 - إن صالح": ["إن صالح", "إن غار", "فقارة الزوى", "أخرى (إدخال يدوي)"],
      "54 - إن قزام": ["إن قزام", "تين زواتين", "أخرى (إدخال يدوي)"],
      "55 - تقرت": ["تقرت", "تماسين", "الطيبات", "المقارين", "أخرى (إدخال يدوي)"],
      "56 - جانت": ["جانت", "برج الحواس", "أخرى (إدخال يدوي)"],
      "57 - المغير": ["المغير", "جامعة", "سطيل", "أخرى (إدخال يدوي)"],
      "58 - المنيعة": ["المنيعة", "حاسي القارة", "منصورة", "أخرى (إدخال يدوي)"]
    };
    const WILAYA_TARIFFS = """ + json.dumps(WILAYA_TARIFFS, ensure_ascii=False) + """;
    function getWilayaDeliveryFee(wilaya, deliveryType, fallbackDesk, fallbackHome) {
      const t = WILAYA_TARIFFS[wilaya];
      if (t) {
        return deliveryType === 'للمنزل' ? t.home : t.desk;
      }
      return deliveryType === 'للمنزل' ? fallbackHome : fallbackDesk;
    }
"""

SHOP_PAGE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>طلب شراء — الدفع عند الاستلام</title>
  <style>
    * { box-sizing: border-box; font-family: system-ui, -apple-system, 'Segoe UI', Tahoma, Arial, sans-serif; -webkit-font-smoothing: antialiased; }
    body { margin: 0; background: #12090d; color: #fff; padding: 12px; font-weight: 600; }
    .box { max-width: 500px; margin: 10px auto; background: #221018; border: 1px solid rgba(251,113,133,0.3); border-radius: 18px; padding: 16px; display: flex; flex-direction: column; gap: 10px; }
    h1 { margin: 0; font-size: 20px; font-weight: 800; line-height: 1.4; color: #fda4af; text-align: center; }
    .sub { text-align: center; font-size: 13px; font-weight: 600; line-height: 1.5; color: #fbcfe8; }
    label { display: block; text-align: center; font-size: 14px; font-weight: 700; color: #ffe4e6; margin-bottom: 4px; }
    input, select, button { width: 100%; height: 38px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.15); padding: 0 12px; font-size: 14px; font-weight: 600; }
    input, select { background: #351824; color: #fff; }
    input::placeholder { color: rgba(255,255,255,0.65); font-weight: 500; }
    button { background: #e11d48; color: #fff; font-size: 15px; font-weight: 800; border: none; cursor: pointer; margin-top: 4px; }
    button:disabled { opacity: 0.6; cursor: not-allowed; }
    .msg { display: none; background: #064e3b; color: #a7f3d0; padding: 10px; border-radius: 10px; text-align: center; font-size: 14px; font-weight: 700; line-height: 1.5; }
    .err { display: none; background: #7f1d1d; color: #fecaca; padding: 10px; border-radius: 10px; text-align: center; font-size: 14px; font-weight: 700; line-height: 1.5; }
    .hidden { display: none; }
  </style>
</head>
<body>
  <div class="box">
    <h1 id="shopTitle">Smartech COD Shield</h1>
    <div class="sub">اطلب الآن والدفع نقداً عند الاستلام</div>

    <form id="buyerForm" style="display:flex;flex-direction:column;gap:10px;">
      <div>
        <label>اختر المنتج</label>
        <select id="productSelect" name="product_name" required></select>
      </div>
      <div>
        <label>الاسم الكامل</label>
        <input name="client_name" placeholder="أدخل اسمك الكامل" required />
      </div>
      <div>
        <label>رقم الهاتف</label>
        <input name="phone" placeholder="0550123456" required />
      </div>
      <div>
        <label>الولاية</label>
        <select id="wilayaSelect" name="wilaya" required></select>
      </div>
      <div>
        <label>البلدية</label>
        <select id="communeSelect" name="commune" required></select>
        <input id="customCommuneInput" class="hidden" style="margin-top:6px" placeholder="اكتب اسم البلدية..." />
      </div>
      <div>
        <label>الكمية</label>
        <input id="qtyInput" name="quantity" type="number" min="1" max="100" value="1" required />
      </div>
      <div>
        <label>نوع التوصيل</label>
        <select id="deliveryTypeSelect" name="delivery_type">
          <option value="للمكتب">للمكتب (Stop Desk)</option>
          <option value="للمنزل">للمنزل (Domicile)</option>
        </select>
      </div>
      <div>
        <label>المجموع مع التوصيل</label>
        <input id="totalInput" type="text" readonly style="font-weight:bold;color:#34d399;text-align:center;" />
      </div>
      <button id="submitBtn" type="submit">تأكيد الطلب الآن</button>
    </form>

    <div id="successBox" class="msg">تم استلام طلبك بنجاح! سنتصل بك قريباً لتأكيد التوصيل.</div>
    <div id="errorBox" class="err"></div>
  </div>

  <script>
""" + WILAYAS_JS + """
    function esc(v) {
      return String(v ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[ch]));
    }

    let settings = { default_desk_fee: 450, default_home_fee: 750 };
    let products = [];
    const productSelect = document.getElementById('productSelect');
    const wilayaSelect = document.getElementById('wilayaSelect');
    const communeSelect = document.getElementById('communeSelect');
    const customCommuneInput = document.getElementById('customCommuneInput');
    const qtyInput = document.getElementById('qtyInput');
    const deliveryTypeSelect = document.getElementById('deliveryTypeSelect');
    const totalInput = document.getElementById('totalInput');
    const submitBtn = document.getElementById('submitBtn');
    const successBox = document.getElementById('successBox');
    const errorBox = document.getElementById('errorBox');

    function selectedProduct() {
      return products.find(p => p.name === productSelect.value) || products[0] || { name: '', price: 0 };
    }

    function syncCustomCommuneField() {
      const isCustom = communeSelect.value === "أخرى (إدخال يدوي)";
      customCommuneInput.classList.toggle('hidden', !isCustom);
      customCommuneInput.required = isCustom;
      if (!isCustom) {
        customCommuneInput.value = '';
      }
    }

    function populateCommunes(w) {
      const list = ALL_WILAYAS_COMMUNES[w] || ["المركز", "أخرى (إدخال يدوي)"];
      communeSelect.innerHTML = list.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
      syncCustomCommuneField();
    }

    function syncDeliveryOptions() {
      const t = WILAYA_TARIFFS[wilayaSelect.value];
      const deskOpt = deliveryTypeSelect.querySelector('option[value="للمكتب"]');
      const homeOpt = deliveryTypeSelect.querySelector('option[value="للمنزل"]');
      if (deskOpt) deskOpt.disabled = Boolean(t && t.desk === null);
      if (homeOpt) homeOpt.disabled = Boolean(t && t.home === null);
      if (t) {
        if (deliveryTypeSelect.value === 'للمكتب' && t.desk === null && t.home !== null) {
          deliveryTypeSelect.value = 'للمنزل';
        } else if (deliveryTypeSelect.value === 'للمنزل' && t.home === null && t.desk !== null) {
          deliveryTypeSelect.value = 'للمكتب';
        }
      }
    }

    function calcTotal() {
      const prod = selectedProduct();
      const q = Math.max(1, Number(qtyInput.value || 1));
      const fee = getWilayaDeliveryFee(wilayaSelect.value, deliveryTypeSelect.value, settings.default_desk_fee, settings.default_home_fee);
      if (fee === null) {
        totalInput.value = 'التوصيل غير متوفر لهذه الولاية';
        submitBtn.disabled = true;
      } else {
        totalInput.value = `${(prod.price * q) + fee} دج (شامل التوصيل ${fee} دج)`;
        submitBtn.disabled = false;
      }
    }

    wilayaSelect.innerHTML = Object.keys(ALL_WILAYAS_COMMUNES).map(w => `<option value="${esc(w)}">${esc(w)}</option>`).join('');
    populateCommunes(wilayaSelect.value);
    syncDeliveryOptions();
    wilayaSelect.addEventListener('change', () => {
      populateCommunes(wilayaSelect.value);
      syncDeliveryOptions();
      calcTotal();
    });
    communeSelect.addEventListener('change', syncCustomCommuneField);
    productSelect.addEventListener('change', calcTotal);
    qtyInput.addEventListener('input', calcTotal);
    deliveryTypeSelect.addEventListener('change', calcTotal);

    (async () => {
      try {
        const [sRes, pRes] = await Promise.all([
          fetch('/api/settings', { cache: 'no-store' }),
          fetch('/api/products', { cache: 'no-store' })
        ]);
        if (sRes.ok) settings = await sRes.json();
        if (pRes.ok) products = await pRes.json();
        document.getElementById('shopTitle').textContent = settings.store_title || 'Smartech COD Shield';
        productSelect.innerHTML = products.map(p => `<option value="${esc(p.name)}">${esc(p.name)} — ${esc(p.price)} دج</option>`).join('');
        calcTotal();
      } catch (err) {
        errorBox.textContent = 'تعذر تحميل بيانات المتجر، يرجى تحديث الصفحة.';
        errorBox.style.display = 'block';
      }
    })();

    document.getElementById('buyerForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      successBox.style.display = 'none';
      errorBox.style.display = 'none';

      const prod = selectedProduct();
      const data = Object.fromEntries(new FormData(e.target).entries());
      if (data.commune === "أخرى (إدخال يدوي)") {
        const customVal = customCommuneInput.value.trim();
        if (!customVal) {
          errorBox.textContent = 'يرجى كتابة اسم البلدية.';
          errorBox.style.display = 'block';
          return;
        }
        data.commune = customVal;
      }
      data.product_name = prod.name;
      data.source = 'صفحة الطلب المباشرة';

      submitBtn.disabled = true;
      try {
        const res = await fetch('/api/orders', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(data)
        });
        const body = await res.json().catch(() => ({}));
        if (res.ok) {
          e.target.reset();
          populateCommunes(wilayaSelect.value);
          syncDeliveryOptions();
          calcTotal();
          successBox.style.display = 'block';
        } else {
          errorBox.textContent = body.error || 'تعذر إرسال الطلب، يرجى التحقق من البيانات والمحاولة مجدداً.';
          errorBox.style.display = 'block';
        }
      } catch (err) {
        errorBox.textContent = 'حدث خطأ في الاتصال بالخادم.';
        errorBox.style.display = 'block';
      } finally {
        submitBtn.disabled = false;
      }
    });
  </script>
</body>
</html>
"""

ADMIN_PAGE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Smartech COD Shield — نظام تأكيد الطلبيات</title>
  <style>
    * { box-sizing: border-box; font-family: Tahoma, Arial, sans-serif; }
    body { margin: 0; background: #12090d; color: #fff; padding: 16px; }
    .container { max-width: 1260px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
    .card { background: #221018; border: 1px solid rgba(251,113,133,0.25); border-radius: 18px; padding: 16px; }
    .top-bar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }
    h1 { margin: 0; font-size: 19px; color: #fda4af; }
    .top-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .btn-shop { background: #38bdf8; color: #082f49; width: auto; padding: 0 14px; text-decoration: none; display: inline-flex; align-items: center; height: 38px; border-radius: 10px; font-weight: bold; font-size: 13px; }
    .btn-logout { background: #475569; color: #fff; width: auto; padding: 0 14px; }
    .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; }
    .stat { background: #2e1520; border-radius: 14px; padding: 12px; border: 1px solid rgba(255,255,255,0.08); }
    .stat .num { font-size: 22px; font-weight: bold; margin-top: 4px; }
    .grid-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 10px; align-items: end; }
    .settings-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 10px; align-items: end; margin-top: 10px; }
    label { display: block; text-align: center; font-size: 14px; font-weight: bold; color: #ffe4e6; margin-bottom: 6px; }
    input, select, button { width: 100%; height: 38px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.15); padding: 0 10px; font-size: 13px; }
    input, select { background: #351824; color: #fff; }
    button { cursor: pointer; font-weight: bold; border: none; }
    .btn-primary { background: #e11d48; color: #fff; }
    .btn-export { background: #10b981; color: #06281e; width: auto; padding: 0 16px; }
    .btn-save { background: #38bdf8; color: #082f49; }
    .btn-sm { height: 28px; width: auto; padding: 0 8px; font-size: 11px; border-radius: 8px; }
    .filter-bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
    .filter-btn { width: auto; height: 32px; padding: 0 12px; font-size: 12px; border-radius: 999px; background: #2e1520; color: #fbcfe8; border: 1px solid rgba(251,113,133,0.2); }
    .filter-btn.active { background: #e11d48; color: #fff; border-color: #fda4af; }
    .ok { background: #10b981; color: #052e16; }
    .warn { background: #f59e0b; color: #271500; }
    .bad { background: #ef4444; color: #fff; }
    .del { background: #475569; color: #fff; }
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; min-width: 980px; }
    th, td { padding: 9px 8px; border-bottom: 1px solid rgba(255,255,255,0.08); text-align: center; }
    th { background: #2e1520; color: #fda4af; }
    .actions { display: flex; gap: 4px; justify-content: center; flex-wrap: wrap; }
    .hidden { display: none !important; }
    details summary { cursor: pointer; font-weight: bold; color: #fda4af; font-size: 14px; }
    .lock-overlay { position: fixed; inset: 0; background: #12090d; display: flex; align-items: center; justify-content: center; z-index: 9999; padding: 16px; }
    .lock-box { width: 100%; max-width: 360px; background: #221018; border: 1px solid rgba(251,113,133,0.35); border-radius: 18px; padding: 20px; display: flex; flex-direction: column; gap: 12px; text-align: center; }
    .prod-tags { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    .prod-tag { background: #2e1520; border: 1px solid rgba(255,255,255,0.1); padding: 6px 10px; border-radius: 10px; font-size: 12px; display: inline-flex; align-items: center; gap: 8px; }
    .risk-badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: bold; margin-top: 3px; }
    .risk-green { background: rgba(16,185,129,0.18); color: #34d399; }
    .risk-orange { background: rgba(245,158,11,0.18); color: #fbbf24; }
    .risk-red { background: rgba(239,68,68,0.18); color: #f87171; }
    .toast { position: fixed; bottom: 18px; left: 18px; z-index: 10000; padding: 10px 16px; border-radius: 10px; font-size: 13px; font-weight: bold; display: none; box-shadow: 0 8px 24px rgba(0,0,0,0.4); }
    .toast.ok-msg { background: #064e3b; color: #a7f3d0; border: 1px solid #10b981; }
    .toast.err-msg { background: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; }
    .login-err { color: #fca5a5; font-size: 12px; min-height: 16px; }
  </style>
</head>
<body>
  <div id="lockScreen" class="lock-overlay">
    <form id="unlockForm" class="lock-box">
      <h2 style="margin:0;color:#fda4af;font-size:18px;">دخول التاجر — لوحة التحكم</h2>
      <div style="font-size:12px;color:#fbcfe8;">أدخل الرمز السري (الافتراضي: 1234)</div>
      <input id="pinInput" type="password" placeholder="••••" autocomplete="current-password" style="text-align:center;font-size:16px;" required />
      <div id="loginError" class="login-err"></div>
      <button type="submit" class="btn-primary" id="unlockBtn">فتح لوحة التحكم</button>
    </form>
  </div>

  <div id="toastBox" class="toast"></div>

  <div id="dashboardContent" class="container hidden">
    <div class="card top-bar">
      <div>
        <h1 id="storeTitle">Smartech COD Shield | نظام فلترة وتأكيد الطلبيات</h1>
        <div id="storeSubtitle" style="font-size:12px;color:#fbcfe8;margin-top:3px;">إدارة المنتجات، أسعار التوصيل، وتصدير الطلبيات المؤكدة إلى ZR Express</div>
      </div>
      <div class="top-actions">
        <a href="/shop" target="_blank" class="btn-shop">صفحة الشاري (/shop)</a>
        <button type="button" class="btn-export" id="exportBtn">تصدير المؤكدة لـ ZR Express (CSV)</button>
        <button type="button" class="btn-logout" id="logoutBtn">قفل اللوحة</button>
      </div>
    </div>

    <div class="stats" id="statsBox"></div>

    <div class="card">
      <form id="orderForm" class="grid-form">
        <div>
          <label>اسم الزبون</label>
          <input name="client_name" placeholder="مثال: أمين بن علي" required />
        </div>
        <div>
          <label>رقم الهاتف</label>
          <input name="phone" placeholder="0550123456" required />
        </div>
        <div>
          <label>الولاية</label>
          <select id="wilayaSelect" name="wilaya" required></select>
        </div>
        <div>
          <label>البلدية</label>
          <select id="communeSelect" name="commune" required></select>
          <input id="customCommuneInput" class="hidden" style="margin-top:6px" placeholder="اكتب اسم البلدية..." />
        </div>
        <div>
          <label>المنتج</label>
          <select id="productSelect" name="product_name" required></select>
        </div>
        <div>
          <label>سعر المنتج (دج)</label>
          <input id="unitPriceInput" name="unit_price" type="number" min="0" value="4500" required />
        </div>
        <div>
          <label>الكمية</label>
          <input id="qtyInput" name="quantity" type="number" min="1" max="100" value="1" required />
        </div>
        <div>
          <label>نوع التوصيل</label>
          <select id="deliveryTypeSelect" name="delivery_type">
            <option value="للمكتب">للمكتب (Stop Desk)</option>
            <option value="للمنزل">للمنزل (Domicile)</option>
          </select>
        </div>
        <div>
          <label>سعر التوصيل (دج)</label>
          <input id="deliveryPriceInput" name="delivery_price" type="number" min="0" value="450" required />
        </div>
        <div>
          <label>المجموع (دج)</label>
          <input id="totalPreviewInput" type="text" readonly value="4950 دج" style="font-weight:bold;color:#34d399;" />
        </div>
        <div>
          <label>المصدر</label>
          <select name="source">
            <option>TikTok Ads</option>
            <option>Facebook Ads</option>
            <option>Instagram</option>
            <option>WhatsApp</option>
          </select>
        </div>
        <div>
          <button type="submit" class="btn-primary">+ إضافة وتقييم الطلب</button>
        </div>
      </form>
    </div>

    <div class="card">
      <details>
        <summary>إعدادات المتجر، المنتجات، والرمز السري</summary>
        <form id="settingsForm" class="settings-grid">
          <div>
            <label>اسم النظام / المتجر</label>
            <input id="setTitle" name="store_title" required />
          </div>
          <div>
            <label>الوصف الفرعي للمتجر</label>
            <input id="setSubtitle" name="store_subtitle" />
          </div>
          <div>
            <label>رمز سري جديد (اختياري)</label>
            <input id="setPin" name="admin_pin" type="password" placeholder="اتركه فارغاً للإبقاء على الحالي" autocomplete="new-password" />
          </div>
          <div>
            <label>سعر التوصيل للمكتب (دج)</label>
            <input id="setDeskFee" name="default_desk_fee" type="number" min="0" required />
          </div>
          <div>
            <label>سعر التوصيل للمنزل (دج)</label>
            <input id="setHomeFee" name="default_home_fee" type="number" min="0" required />
          </div>
          <div>
            <button type="submit" class="btn-save">حفظ الإعدادات</button>
          </div>
        </form>

        <form id="addProductForm" class="settings-grid" style="margin-top:14px;border-top:1px solid rgba(255,255,255,0.08);padding-top:12px;">
          <div>
            <label>إضافة / تحديث منتج</label>
            <input name="name" placeholder="اسم المنتج" required />
          </div>
          <div>
            <label>سعر البيع (دج)</label>
            <input name="price" type="number" min="0" placeholder="4500" required />
          </div>
          <div>
            <button type="submit" class="btn-primary">+ إضافة للقائمة</button>
          </div>
        </form>
        <div id="productTags" class="prod-tags"></div>
      </details>
    </div>

    <div class="card">
      <div class="filter-bar" id="filterBar">
        <button type="button" class="filter-btn active" data-filter="ACTIVE">النشطة (بدون الملغاة)</button>
        <button type="button" class="filter-btn" data-filter="قيد الانتظار">قيد الانتظار</button>
        <button type="button" class="filter-btn" data-filter="مؤكد">مؤكد</button>
        <button type="button" class="filter-btn" data-filter="لم يرد">لم يرد</button>
        <button type="button" class="filter-btn" data-filter="مُصدّر لـ ZR Express">مُصدّر لـ ZR Express</button>
        <button type="button" class="filter-btn" data-filter="ملغى">ملغى</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>#</th>
              <th>الزبون</th>
              <th>الهاتف</th>
              <th>الولاية والبلدية</th>
              <th>المنتج × الكمية</th>
              <th>التوصيل</th>
              <th>المجموع</th>
              <th>المصدر</th>
              <th>التقييم</th>
              <th>الحالة</th>
              <th>إجراء سريع</th>
            </tr>
          </thead>
          <tbody id="ordersBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
""" + WILAYAS_JS + """
    function esc(v) {
      return String(v ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[ch]));
    }

    const wilayaSelect = document.getElementById('wilayaSelect');
    const communeSelect = document.getElementById('communeSelect');
    const customCommuneInput = document.getElementById('customCommuneInput');
    const productSelect = document.getElementById('productSelect');
    const unitPriceInput = document.getElementById('unitPriceInput');
    const qtyInput = document.getElementById('qtyInput');
    const deliveryTypeSelect = document.getElementById('deliveryTypeSelect');
    const deliveryPriceInput = document.getElementById('deliveryPriceInput');
    const totalPreviewInput = document.getElementById('totalPreviewInput');
    const lockScreen = document.getElementById('lockScreen');
    const dashboardContent = document.getElementById('dashboardContent');
    const toastBox = document.getElementById('toastBox');
    const loginError = document.getElementById('loginError');

    let settingsData = { store_title: '', store_subtitle: '', default_desk_fee: 450, default_home_fee: 750 };
    let productsList = [];
    let allOrders = [];
    let currentFilter = 'ACTIVE';
    let toastTimer = null;

    function showToast(msg, isError = false) {
      toastBox.textContent = msg;
      toastBox.className = 'toast ' + (isError ? 'err-msg' : 'ok-msg');
      toastBox.style.display = 'block';
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { toastBox.style.display = 'none'; }, 3500);
    }

    function handleUnauthorized() {
      allOrders = [];
      document.getElementById('ordersBody').innerHTML = '';
      dashboardContent.classList.add('hidden');
      lockScreen.classList.remove('hidden');
    }

    async function apiFetch(url, options = {}) {
      const res = await fetch(url, { cache: 'no-store', ...options });
      if (res.status === 401) {
        handleUnauthorized();
        throw new Error('يرجى تسجيل الدخول مجدداً');
      }
      return res;
    }

    function updateTotalPreview() {
      const u = Math.max(0, Number(unitPriceInput.value || 0));
      const q = Math.max(1, Number(qtyInput.value || 1));
      const d = Math.max(0, Number(deliveryPriceInput.value || 0));
      totalPreviewInput.value = `${(u * q) + d} دج`;
    }

    function applyDefaultDeliveryFee() {
      const t = WILAYA_TARIFFS[wilayaSelect.value];
      const deskOpt = deliveryTypeSelect.querySelector('option[value="للمكتب"]');
      const homeOpt = deliveryTypeSelect.querySelector('option[value="للمنزل"]');
      if (deskOpt) deskOpt.disabled = Boolean(t && t.desk === null);
      if (homeOpt) homeOpt.disabled = Boolean(t && t.home === null);
      if (t) {
        if (deliveryTypeSelect.value === 'للمكتب' && t.desk === null && t.home !== null) {
          deliveryTypeSelect.value = 'للمنزل';
        } else if (deliveryTypeSelect.value === 'للمنزل' && t.home === null && t.desk !== null) {
          deliveryTypeSelect.value = 'للمكتب';
        }
      }
      const fee = getWilayaDeliveryFee(
        wilayaSelect.value,
        deliveryTypeSelect.value,
        settingsData.default_desk_fee,
        settingsData.default_home_fee
      );
      deliveryPriceInput.value = fee === null ? 0 : fee;
      updateTotalPreview();
    }

    function syncSelectedProductPrice() {
      const found = productsList.find(p => p.name === productSelect.value);
      if (found) unitPriceInput.value = found.price;
      updateTotalPreview();
    }

    function toggleCustomCommune() {
      const isCustom = communeSelect.value === "أخرى (إدخال يدوي)";
      customCommuneInput.classList.toggle("hidden", !isCustom);
      customCommuneInput.required = isCustom;
      if (!isCustom) customCommuneInput.value = '';
    }

    function populateCommunes(wilaya) {
      const communes = ALL_WILAYAS_COMMUNES[wilaya] || ["المركز", "أخرى (إدخال يدوي)"];
      communeSelect.innerHTML = communes.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
      toggleCustomCommune();
    }

    wilayaSelect.innerHTML = Object.keys(ALL_WILAYAS_COMMUNES).map(w => `<option value="${esc(w)}">${esc(w)}</option>`).join('');
    populateCommunes(wilayaSelect.value);
    applyDefaultDeliveryFee();

    wilayaSelect.addEventListener('change', () => {
      populateCommunes(wilayaSelect.value);
      applyDefaultDeliveryFee();
    });
    communeSelect.addEventListener('change', toggleCustomCommune);
    productSelect.addEventListener('change', syncSelectedProductPrice);
    deliveryTypeSelect.addEventListener('change', applyDefaultDeliveryFee);
    [unitPriceInput, qtyInput, deliveryPriceInput].forEach(el => el.addEventListener('input', updateTotalPreview));

    document.getElementById('unlockForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      loginError.textContent = '';
      const pin = document.getElementById('pinInput').value;
      try {
        const res = await fetch('/api/auth/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ pin })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          loginError.textContent = data.error || 'الرمز السري غير صحيح';
          return;
        }
        document.getElementById('pinInput').value = '';
        lockScreen.classList.add('hidden');
        dashboardContent.classList.remove('hidden');
        await Promise.all([loadSettingsAndProducts(true), loadOrders()]);
      } catch (err) {
        loginError.textContent = 'تعذر الاتصال بالخادم';
      }
    });

    document.getElementById('logoutBtn').addEventListener('click', async () => {
      await fetch('/api/auth/logout', { method: 'POST' }).catch(() => {});
      handleUnauthorized();
    });

    async function loadSettingsAndProducts(applyDefaults = false) {
      const [sRes, pRes] = await Promise.all([
        apiFetch('/api/settings'),
        apiFetch('/api/products')
      ]);
      settingsData = await sRes.json();
      productsList = await pRes.json();

      document.getElementById('storeTitle').textContent = settingsData.store_title;
      document.getElementById('storeSubtitle').textContent = settingsData.store_subtitle;
      document.title = settingsData.store_title;
      document.getElementById('setTitle').value = settingsData.store_title;
      document.getElementById('setSubtitle').value = settingsData.store_subtitle;
      document.getElementById('setPin').value = '';
      document.getElementById('setDeskFee').value = settingsData.default_desk_fee;
      document.getElementById('setHomeFee').value = settingsData.default_home_fee;

      const prevProduct = productSelect.value;
      productSelect.innerHTML = productsList.map(p => `<option value="${esc(p.name)}">${esc(p.name)}</option>`).join('');
      if (prevProduct && productsList.some(p => p.name === prevProduct)) {
        productSelect.value = prevProduct;
      }

      document.getElementById('productTags').innerHTML = productsList.map(p => `
        <span class="prod-tag">
          <b>${esc(p.name)}</b> (${esc(p.price)} دج)
          ${productsList.length > 1 ? `<button type="button" class="btn-sm bad" onclick="deleteProduct(${Number(p.id)})">×</button>` : ''}
        </span>
      `).join('');

      if (applyDefaults) {
        syncSelectedProductPrice();
        applyDefaultDeliveryFee();
      }
    }

    function riskClass(score) {
      if (score >= 75) return 'risk-green';
      if (score >= 45) return 'risk-orange';
      return 'risk-red';
    }

    function renderTable() {
      const rows = currentFilter === 'ACTIVE'
        ? allOrders.filter(o => o.status !== 'ملغى')
        : allOrders.filter(o => o.status === currentFilter);

      document.getElementById('ordersBody').innerHTML = rows.map(o => `
        <tr>
          <td>${Number(o.id)}</td>
          <td>${esc(o.client_name)}</td>
          <td dir="ltr">${esc(o.phone)}</td>
          <td>${esc(o.wilaya)} - ${esc(o.commune)}</td>
          <td>${esc(o.product_name)} × ${Number(o.quantity)}</td>
          <td>${esc(o.delivery_type)} (${Number(o.delivery_price)} دج)</td>
          <td><b>${Number(o.total_price)} دج</b></td>
          <td>${esc(o.source)}</td>
          <td>
            <b>${Number(o.score)}/100</b><br/>
            <span class="risk-badge ${riskClass(Number(o.score))}">${esc(o.risk_label)}</span>
          </td>
          <td>${esc(o.status)}</td>
          <td class="actions">
            <button type="button" class="btn-sm ok" onclick="setStatus(${Number(o.id)}, 'مؤكد')">مؤكد</button>
            <button type="button" class="btn-sm warn" onclick="setStatus(${Number(o.id)}, 'لم يرد')">لم يرد</button>
            <button type="button" class="btn-sm bad" onclick="setStatus(${Number(o.id)}, 'ملغى')">ملغى</button>
            <button type="button" class="btn-sm del" onclick="deleteOrder(${Number(o.id)})">حذف</button>
          </td>
        </tr>
      `).join('');
    }

    async function loadOrders() {
      const res = await apiFetch('/api/orders');
      if (!res.ok) return;
      allOrders = await res.json();

      const activeOrders = allOrders.filter(o => o.status !== 'ملغى');
      const total = activeOrders.length;
      const confirmed = activeOrders.filter(o => o.status === 'مؤكد' || o.status === 'مُصدّر لـ ZR Express').length;
      const noAnswer = activeOrders.filter(o => o.status === 'لم يرد').length;
      const risky = activeOrders.filter(o => o.score < 45).length;

      document.getElementById('statsBox').innerHTML = `
        <div class="stat"><div>الطلبات النشطة</div><div class="num">${total}</div></div>
        <div class="stat"><div>مؤكد / مُصدّر</div><div class="num" style="color:#34d399">${confirmed}</div></div>
        <div class="stat"><div>لم يرد</div><div class="num" style="color:#fb923c">${noAnswer}</div></div>
        <div class="stat"><div>مشكوك فيه (أقل من 45)</div><div class="num" style="color:#fbbf24">${risky}</div></div>
      `;

      renderTable();
    }

    document.getElementById('filterBar').addEventListener('click', (e) => {
      const btn = e.target.closest('.filter-btn');
      if (!btn) return;
      currentFilter = btn.dataset.filter;
      document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      renderTable();
    });

    async function setStatus(id, status) {
      try {
        const res = await apiFetch(`/api/orders/${id}/status`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.error || 'تعذر تحديث الحالة', true);
          return;
        }
        await loadOrders();
        showToast(`تم تحديث حالة الطلب #${id} إلى ${status}`);
      } catch (err) {
        showToast(err.message || 'خطأ في الاتصال', true);
      }
    }

    async function deleteOrder(id) {
      if (!confirm(`هل أنت متأكد من حذف الطلب #${id}؟`)) return;
      try {
        const res = await apiFetch(`/api/orders/${id}/delete`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.error || 'تعذر حذف الطلب', true);
          return;
        }
        await loadOrders();
        showToast(`تم حذف الطلب #${id}`);
      } catch (err) {
        showToast(err.message || 'خطأ في الاتصال', true);
      }
    }

    async function deleteProduct(id) {
      if (!confirm('هل تريد حذف هذا المنتج من القائمة؟')) return;
      try {
        const res = await apiFetch(`/api/products/${id}/delete`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.error || 'تعذر حذف المنتج', true);
          return;
        }
        await loadSettingsAndProducts(false);
        syncSelectedProductPrice();
        showToast('تم حذف المنتج بنجاح');
      } catch (err) {
        showToast(err.message || 'خطأ في الاتصال', true);
      }
    }

    document.getElementById('settingsForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const payload = Object.fromEntries(new FormData(e.target).entries());
      try {
        const res = await apiFetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.error || 'تعذر حفظ الإعدادات', true);
          return;
        }
        await loadSettingsAndProducts(true);
        showToast('تم حفظ الإعدادات بنجاح');
      } catch (err) {
        showToast(err.message || 'خطأ في الاتصال', true);
      }
    });

    document.getElementById('addProductForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const payload = Object.fromEntries(new FormData(e.target).entries());
      try {
        const res = await apiFetch('/api/products', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.error || 'تعذر إضافة المنتج', true);
          return;
        }
        e.target.reset();
        await loadSettingsAndProducts(false);
        showToast('تمت إضافة / تحديث المنتج بنجاح');
      } catch (err) {
        showToast(err.message || 'خطأ في الاتصال', true);
      }
    });

    document.getElementById('exportBtn').addEventListener('click', async () => {
      try {
        const res = await apiFetch('/api/export/zr-express', { method: 'POST' });
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          showToast(errData.error || 'لا توجد طلبيات مؤكدة للتصدير', true);
          return;
        }
        const exportedCount = res.headers.get('X-Exported-Count') || '';
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = 'zr_express_confirmed.csv';
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        await loadOrders();
        showToast(`تم تصدير ${exportedCount} طلبية مؤكدة بنجاح`);
      } catch (err) {
        showToast(err.message || 'تعذر تصدير الملف', true);
      }
    });

    document.getElementById('orderForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const formData = Object.fromEntries(new FormData(e.target).entries());
      if (formData.commune === "أخرى (إدخال يدوي)") {
        const customVal = customCommuneInput.value.trim();
        if (!customVal) {
          showToast('يرجى كتابة اسم البلدية', true);
          return;
        }
        formData.commune = customVal;
      }

      try {
        const res = await apiFetch('/api/orders', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(formData)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.error || 'تعذر إضافة الطلب', true);
          return;
        }

        const currentWilaya = wilayaSelect.value;
        const currentDeliveryType = deliveryTypeSelect.value;
        e.target.reset();
        wilayaSelect.value = currentWilaya;
        populateCommunes(currentWilaya);
        syncSelectedProductPrice();
        qtyInput.value = '1';
        deliveryTypeSelect.value = currentDeliveryType;
        applyDefaultDeliveryFee();
        await loadOrders();
        showToast(`تمت إضافة الطلب #${data.id} (التقييم: ${data.score}/100)`);
      } catch (err) {
        showToast(err.message || 'خطأ في الاتصال', true);
      }
    });

    setInterval(() => {
      fetch('/api/ping', { cache: 'no-store' }).catch(() => {});
    }, 3000);

    (async () => {
      try {
        const res = await fetch('/api/auth/status', { cache: 'no-store' });
        const status = await res.json();
        if (status.authenticated) {
          lockScreen.classList.add('hidden');
          dashboardContent.classList.remove('hidden');
          await Promise.all([loadSettingsAndProducts(true), loadOrders()]);
        }
      } catch (err) {
        // Keep lock screen visible
      }
    })();
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, payload, status=200, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status=200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _get_session_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            return None
        morsel = cookie.get("cod_session")
        return morsel.value if morsel else None

    def _is_authenticated(self) -> bool:
        token = self._get_session_token()
        if not token:
            return False
        now = time.time()
        with SESSION_LOCK:
            exp = SESSIONS.get(token)
            if exp is None:
                return False
            if exp < now:
                SESSIONS.pop(token, None)
                return False
            return True

    def _require_auth(self):
        if not self._is_authenticated():
            raise ApiError("غير مصرح — يرجى تسجيل الدخول", 401)

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            raise ApiError("ترويسة Content-Length غير صالحة", 400)
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError("حجم الطلب غير صالح", 400)
        raw = self.rfile.read(length) if length else b"{}"
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError("صيغة JSON غير صالحة", 400)
        if not isinstance(data, dict):
            raise ApiError("يجب أن يكون جسم الطلب كائن JSON", 400)
        return data

    def _client_ip(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return forwarded or self.client_address[0]

    def do_GET(self):
        global DASHBOARD_OPENED, LAST_PING
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/":
                DASHBOARD_OPENED = True
                LAST_PING = time.time()
                self._send_html(ADMIN_PAGE)
            elif parsed.path == "/api/ping":
                LAST_PING = time.time()
                self._send_json({"ok": True})
            elif parsed.path == "/shop":
                self._send_html(SHOP_PAGE)
            elif parsed.path == "/api/auth/status":
                self._send_json({"authenticated": self._is_authenticated()})
            elif parsed.path == "/api/settings":
                with get_conn() as conn:
                    row = conn.execute(
                        "SELECT id, store_title, store_subtitle, default_desk_fee, default_home_fee FROM settings WHERE id = 1"
                    ).fetchone()
                if row is None:
                    raise ApiError("إعدادات المتجر غير مهيأة", 500)
                self._send_json(dict(row))
            elif parsed.path == "/api/products":
                with get_conn() as conn:
                    rows = [dict(r) for r in conn.execute("SELECT id, name, price FROM products ORDER BY id ASC").fetchall()]
                self._send_json(rows)
            elif parsed.path == "/api/orders":
                self._require_auth()
                with get_conn() as conn:
                    rows = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()]
                self._send_json(rows)
            else:
                self._send_json({"error": "Not found"}, 404)
        except ApiError as e:
            self._send_json({"error": e.message}, e.status)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._send_json({"error": "خطأ داخلي في الخادم"}, 500)

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            data = self._read_json()

            if parsed.path == "/api/close":
                if not AUTO_SHUTDOWN:
                    raise ApiError("إغلاق السيرفر عن بُعد غير مفعّل", 403)
                self._require_auth()
                self._send_json({"ok": True})
                threading.Timer(0.5, lambda: os._exit(0)).start()
                return

            if parsed.path == "/api/auth/login":
                ip = self._client_ip()
                now = time.time()
                with SESSION_LOCK:
                    rec = FAILED_LOGINS.get(ip)
                    if rec and rec["locked_until"] > now:
                        wait_s = int(rec["locked_until"] - now) + 1
                        raise ApiError(f"تم حظر المحاولات مؤقتاً، انتظر {wait_s} ثانية", 429)

                pin = str(data.get("pin", "")).strip()
                with get_conn() as conn:
                    row = conn.execute("SELECT admin_pin FROM settings WHERE id = 1").fetchone()
                if row is None or not pin or not verify_pin(row["admin_pin"], pin):
                    with SESSION_LOCK:
                        rec = FAILED_LOGINS.setdefault(ip, {"attempts": 0, "locked_until": 0.0})
                        rec["attempts"] += 1
                        if rec["attempts"] >= MAX_LOGIN_ATTEMPTS:
                            rec["locked_until"] = now + LOCKOUT_SECONDS
                            rec["attempts"] = 0
                    raise ApiError("الرمز السري غير صحيح", 401)

                token = secrets.token_urlsafe(32)
                with SESSION_LOCK:
                    FAILED_LOGINS.pop(ip, None)
                    SESSIONS[token] = now + SESSION_TTL_SECONDS
                cookie_hdr = f"cod_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}"
                self._send_json({"ok": True}, 200, [("Set-Cookie", cookie_hdr)])
                return

            if parsed.path == "/api/auth/logout":
                token = self._get_session_token()
                if token:
                    with SESSION_LOCK:
                        SESSIONS.pop(token, None)
                self._send_json(
                    {"ok": True},
                    200,
                    [("Set-Cookie", "cod_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")],
                )
                return

            if parsed.path == "/api/settings":
                self._require_auth()
                title = str(data.get("store_title", "")).strip()
                if not title:
                    raise ApiError("اسم المتجر مطلوب", 400)
                subtitle = str(data.get("store_subtitle", "")).strip()
                new_pin = str(data.get("admin_pin", "")).strip()
                desk_fee = parse_int(data.get("default_desk_fee", 450), "سعر التوصيل للمكتب", 0)
                home_fee = parse_int(data.get("default_home_fee", 750), "سعر التوصيل للمنزل", 0)
                with get_conn() as conn:
                    if new_pin:
                        if len(new_pin) < 4:
                            raise ApiError("الرمز السري يجب أن يكون 4 أحرف/أرقام على الأقل", 400)
                        conn.execute(
                            """
                            UPDATE settings
                            SET store_title = ?, store_subtitle = ?, admin_pin = ?, default_desk_fee = ?, default_home_fee = ?
                            WHERE id = 1
                            """,
                            (title, subtitle, hash_pin(new_pin), desk_fee, home_fee),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE settings
                            SET store_title = ?, store_subtitle = ?, default_desk_fee = ?, default_home_fee = ?
                            WHERE id = 1
                            """,
                            (title, subtitle, desk_fee, home_fee),
                        )
                    conn.commit()
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/products":
                self._require_auth()
                name = str(data.get("name", "")).strip()
                if not name:
                    raise ApiError("اسم المنتج مطلوب", 400)
                price = parse_int(data.get("price", 0), "سعر المنتج", 0)
                with get_conn() as conn:
                    conn.execute(
                        """
                        INSERT INTO products (name, price) VALUES (?, ?)
                        ON CONFLICT(name) DO UPDATE SET price = excluded.price
                        """,
                        (name, price),
                    )
                    conn.commit()
                self._send_json({"ok": True})
                return

            if parsed.path.startswith("/api/products/") and parsed.path.endswith("/delete"):
                self._require_auth()
                parts = parsed.path.strip("/").split("/")
                if len(parts) != 4:
                    raise ApiError("مسار غير صالح", 404)
                prod_id = parse_positive_id(parts[2])
                with get_conn() as conn:
                    count_p = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
                    if count_p <= 1:
                        raise ApiError("لا يمكن حذف آخر منتج في القائمة", 400)
                    cur = conn.execute("DELETE FROM products WHERE id = ?", (prod_id,))
                    conn.commit()
                    if cur.rowcount == 0:
                        raise ApiError("المنتج غير موجود", 404)
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/orders":
                client_name = str(data.get("client_name", "")).strip()
                phone = str(data.get("phone", "")).strip()
                wilaya = str(data.get("wilaya", "")).strip()
                commune = str(data.get("commune", "")).strip()
                if not client_name or not phone or not wilaya or not commune:
                    raise ApiError("يرجى ملء الاسم، الهاتف، الولاية، والبلدية", 400)

                product_name = str(data.get("product_name", "")).strip()
                if not product_name:
                    raise ApiError("يرجى اختيار المنتج", 400)

                quantity = parse_int(data.get("quantity", 1), "الكمية", 1, 100)
                delivery_type = str(data.get("delivery_type", "للمكتب")).strip()
                if delivery_type not in ALLOWED_DELIVERY_TYPES:
                    raise ApiError("نوع التوصيل غير صالح", 400)

                source = str(data.get("source", "TikTok Ads")).strip() or "TikTok Ads"
                is_admin = self._is_authenticated()

                with get_conn() as conn:
                    prod_row = conn.execute(
                        "SELECT price FROM products WHERE name = ?", (product_name,)
                    ).fetchone()
                    settings_row = conn.execute(
                        "SELECT default_desk_fee, default_home_fee FROM settings WHERE id = 1"
                    ).fetchone()

                    if is_admin and "unit_price" in data and str(data.get("unit_price")).strip() != "":
                        unit_price = parse_int(data.get("unit_price"), "سعر المنتج", 0)
                    else:
                        if prod_row is None:
                            raise ApiError("المنتج المحدد غير موجود", 400)
                        unit_price = int(prod_row["price"])

                    if is_admin and "delivery_price" in data and str(data.get("delivery_price")).strip() != "":
                        delivery_price = parse_int(data.get("delivery_price"), "سعر التوصيل", 0)
                    else:
                        if settings_row is None:
                            raise ApiError("إعدادات التوصيل غير مهيأة", 500)
                        delivery_price = get_wilaya_delivery_fee(
                            wilaya,
                            delivery_type,
                            int(settings_row["default_desk_fee"]),
                            int(settings_row["default_home_fee"]),
                        )
                        if delivery_price is None:
                            raise ApiError("التوصيل غير متوفر حالياً لهذه الولاية أو نوع التوصيل المختار", 400)

                    total_price = (unit_price * quantity) + delivery_price
                    score, risk_label = evaluate_order(conn, phone, wilaya, commune, client_name)
                    cur = conn.execute(
                        """
                        INSERT INTO orders
                        (created_at, client_name, phone, wilaya, commune, product_name, unit_price, quantity, delivery_type, delivery_price, total_price, source, score, risk_label, status)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'قيد الانتظار')
                        """,
                        (
                            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            client_name,
                            phone,
                            wilaya,
                            commune,
                            product_name,
                            unit_price,
                            quantity,
                            delivery_type,
                            delivery_price,
                            total_price,
                            source,
                            score,
                            risk_label,
                        ),
                    )
                    conn.commit()
                    created = dict(
                        conn.execute("SELECT * FROM orders WHERE id = ?", (cur.lastrowid,)).fetchone()
                    )
                self._send_json(created, 201)
                return

            if parsed.path.startswith("/api/orders/") and parsed.path.endswith("/status"):
                self._require_auth()
                parts = parsed.path.strip("/").split("/")
                if len(parts) != 4:
                    raise ApiError("مسار غير صالح", 404)
                order_id = parse_positive_id(parts[2])
                status = str(data.get("status", "")).strip()
                if status not in ALLOWED_STATUSES:
                    raise ApiError("حالة الطلب غير صالحة", 400)
                with get_conn() as conn:
                    cur = conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
                    conn.commit()
                    if cur.rowcount == 0:
                        raise ApiError("الطلب غير موجود", 404)
                self._send_json({"ok": True, "id": order_id, "status": status})
                return

            if parsed.path.startswith("/api/orders/") and parsed.path.endswith("/delete"):
                self._require_auth()
                parts = parsed.path.strip("/").split("/")
                if len(parts) != 4:
                    raise ApiError("مسار غير صالح", 404)
                order_id = parse_positive_id(parts[2])
                with get_conn() as conn:
                    cur = conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
                    conn.commit()
                    if cur.rowcount == 0:
                        raise ApiError("الطلب غير موجود", 404)
                self._send_json({"ok": True, "deleted_id": order_id})
                return

            if parsed.path == "/api/export/zr-express":
                self._require_auth()
                with get_conn() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    rows = conn.execute(
                        "SELECT * FROM orders WHERE status = 'مؤكد' ORDER BY id ASC"
                    ).fetchall()
                    if not rows:
                        conn.rollback()
                        raise ApiError("لا توجد طلبيات مؤكدة للتصدير حالياً", 400)
                    ids = [r["id"] for r in rows]
                    placeholders = ",".join("?" for _ in ids)
                    conn.execute(
                        f"UPDATE orders SET status = 'مُصدّر لـ ZR Express' WHERE id IN ({placeholders})",
                        ids,
                    )
                    conn.commit()

                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["Nom", "Telephone", "Wilaya", "Commune", "Produit", "Quantite", "Type_Livraison", "Prix_Livraison", "Total_COD", "Source"])
                for r in rows:
                    writer.writerow([
                        sanitize_csv_cell(r["client_name"]),
                        sanitize_csv_cell(r["phone"]),
                        sanitize_csv_cell(r["wilaya"]),
                        sanitize_csv_cell(r["commune"]),
                        sanitize_csv_cell(r["product_name"]),
                        r["quantity"],
                        sanitize_csv_cell(r["delivery_type"]),
                        r["delivery_price"],
                        r["total_price"],
                        sanitize_csv_cell(r["source"]),
                    ])
                raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="zr_express_confirmed.csv"')
                self.send_header("X-Exported-Count", str(len(rows)))
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            self._send_json({"error": "Not found"}, 404)
        except ApiError as e:
            self._send_json({"error": e.message}, e.status)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._send_json({"error": "خطأ داخلي في الخادم"}, 500)

    def log_message(self, format, *args):
        sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {self.address_string()} - {format % args}\n")


if __name__ == "__main__":
    init_db()
    if AUTO_SHUTDOWN:
        threading.Thread(target=auto_shutdown_watcher, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"COD Filter running at http://127.0.0.1:{PORT}")
    server.serve_forever()
