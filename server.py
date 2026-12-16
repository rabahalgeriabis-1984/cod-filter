import csv
import io
import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "cod_filter.db"
HOST = "0.0.0.0"
PORT = 5070

LAST_PING = time.time()
DASHBOARD_OPENED = False


def auto_shutdown_watcher():
    while True:
        time.sleep(2)
        if DASHBOARD_OPENED and (time.time() - LAST_PING > 5):
            os._exit(0)


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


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


def evaluate_order(conn, phone: str, wilaya: str, commune: str, client_name: str):
    clean_phone = "".join(ch for ch in phone if ch.isdigit())
    score = 50

    if len(clean_phone) in (9, 10) and clean_phone.startswith(("05", "06", "07", "5", "6", "7")):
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

    dup_count = conn.execute(
        "SELECT COUNT(*) AS c FROM orders WHERE phone = ?", (phone.strip(),)
    ).fetchone()["c"]
    if dup_count > 0:
        score -= 30

    score = max(0, min(100, score))
    if score >= 75:
        risk_label = "موثوق (أخضر)"
    elif score >= 45:
        risk_label = "يحتاج تأكيد (برتقالي)"
    else:
        risk_label = "مشكوك فيه (أحمر)"

    return score, risk_label


WILAYAS_JS = """
    const ALL_WILAYAS_COMMUNES = {
      "07 - بسكرة": ["بسكرة الوسط", "سيدي عقبة", "القنطرة", "طولقة", "الوطاية", "فوغالة", "لواء", "جمورة", "أخرى (إدخال يدوي)"],
      "01 - أدرار": ["أدرار", "رقان", "تيميمون", "أولف", "أوقروت", "أخرى (إدخال يدوي)"],
      "02 - الشلف": ["الشلف", "تنس", "أبو الحسن", "الكريمية", "وادي الفضة", "أخرى (إدخال يدوي)"],
      "03 - الأغواط": ["الأغواط", "آفلو", "قصر الحيران", "بريدة", "أخرى (إدخال يدوي)"],
      "04 - أم البواقي": ["أم البواقي", "عين البيضاء", "عين مليلة", "مسكيانة", "أخرى (إدخال يدوي)"],
      "05 - باتنة": ["باتنة", "بريكة", "عين التوتة", "مروانة", "أريس", "أخرى (إدخال يدوي)"],
      "06 - بجاية": ["بجاية", "أقبو", "سيدي عيش", "خراطة", "تازمالت", "أخرى (إدخال يدوي)"],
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
"""

SHOP_PAGE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>طلب شراء — الدفع عند الاستلام</title>
  <style>
    * { box-sizing: border-box; font-family: Tahoma, Arial, sans-serif; }
    body { margin: 0; background: #12090d; color: #fff; padding: 12px; }
    .box { max-width: 500px; margin: 10px auto; background: #221018; border: 1px solid rgba(251,113,133,0.3); border-radius: 18px; padding: 16px; display: flex; flex-direction: column; gap: 10px; }
    h1 { margin: 0; font-size: 18px; color: #fda4af; text-align: center; }
    .sub { text-align: center; font-size: 12px; color: #fbcfe8; }
    label { display: block; text-align: center; font-size: 13px; font-weight: bold; color: #ffe4e6; margin-bottom: 4px; }
    input, select, button { width: 100%; height: 38px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.15); padding: 0 12px; font-size: 13px; }
    input, select { background: #351824; color: #fff; }
    button { background: #e11d48; color: #fff; font-weight: bold; border: none; cursor: pointer; margin-top: 4px; }
    .msg { display: none; background: #064e3b; color: #a7f3d0; padding: 10px; border-radius: 10px; text-align: center; font-size: 13px; }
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
        <input id="qtyInput" name="quantity" type="number" min="1" value="1" required />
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
      <button type="submit">تأكيد الطلب الآن</button>
    </form>

    <div id="successBox" class="msg">تم استلام طلبك بنجاح! سنتصل بك قريباً لتأكيد التوصيل.</div>
  </div>

  <script>
""" + WILAYAS_JS + """
    let settings = { default_desk_fee: 450, default_home_fee: 750 };
    let products = [];
    const productSelect = document.getElementById('productSelect');
    const wilayaSelect = document.getElementById('wilayaSelect');
    const communeSelect = document.getElementById('communeSelect');
    const customCommuneInput = document.getElementById('customCommuneInput');
    const qtyInput = document.getElementById('qtyInput');
    const deliveryTypeSelect = document.getElementById('deliveryTypeSelect');
    const totalInput = document.getElementById('totalInput');

    function selectedProduct() {
      return products.find(p => p.name === productSelect.value) || { name: 'Soundcore A7PRO', price: 4500 };
    }

    function populateCommunes(w) {
      const list = ALL_WILAYAS_COMMUNES[w] || ["المركز", "أخرى (إدخال يدوي)"];
      communeSelect.innerHTML = list.map(c => `<option value="${c}">${c}</option>`).join('');
      customCommuneInput.classList.toggle('hidden', communeSelect.value !== "أخرى (إدخال يدوي)");
    }

    function calcTotal() {
      const prod = selectedProduct();
      const q = Math.max(1, Number(qtyInput.value || 1));
      const fee = deliveryTypeSelect.value === 'للمنزل' ? settings.default_home_fee : settings.default_desk_fee;
      totalInput.value = `${(prod.price * q) + fee} دج (شامل التوصيل ${fee} دج)`;
    }

    wilayaSelect.innerHTML = Object.keys(ALL_WILAYAS_COMMUNES).map(w => `<option value="${w}">${w}</option>`).join('');
    populateCommunes(wilayaSelect.value);
    wilayaSelect.addEventListener('change', () => populateCommunes(wilayaSelect.value));
    communeSelect.addEventListener('change', () => {
      const isCustom = communeSelect.value === "أخرى (إدخال يدوي)";
      customCommuneInput.classList.toggle('hidden', !isCustom);
      customCommuneInput.required = isCustom;
    });
    productSelect.addEventListener('change', calcTotal);
    qtyInput.addEventListener('input', calcTotal);
    deliveryTypeSelect.addEventListener('change', calcTotal);

    (async () => {
      const [sRes, pRes] = await Promise.all([
        fetch('/api/settings', { cache: 'no-store' }),
        fetch('/api/products', { cache: 'no-store' })
      ]);
      settings = await sRes.json();
      products = await pRes.json();
      document.getElementById('shopTitle').textContent = settings.store_title;
      productSelect.innerHTML = products.map(p => `<option value="${p.name}">${p.name} — ${p.price} دج</option>`).join('');
      calcTotal();
    })();

    document.getElementById('buyerForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const prod = selectedProduct();
      const data = Object.fromEntries(new FormData(e.target).entries());
      if (data.commune === "أخرى (إدخال يدوي)") {
        data.commune = customCommuneInput.value.trim() || "أخرى";
      }
      data.product_name = prod.name;
      data.unit_price = prod.price;
      data.delivery_price = data.delivery_type === 'للمنزل' ? settings.default_home_fee : settings.default_desk_fee;
      data.source = 'صفحة الطلب المباشرة';

      const res = await fetch('/api/orders', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data)
      });
      if (res.ok) {
        e.target.reset();
        populateCommunes(wilayaSelect.value);
        calcTotal();
        document.getElementById('successBox').style.display = 'block';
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
    .hidden { display: none; }
    details summary { cursor: pointer; font-weight: bold; color: #fda4af; font-size: 14px; }
    .lock-overlay { position: fixed; inset: 0; background: #12090d; display: flex; align-items: center; justify-content: center; z-index: 9999; padding: 16px; }
    .lock-box { width: 100%; max-width: 360px; background: #221018; border: 1px solid rgba(251,113,133,0.35); border-radius: 18px; padding: 20px; display: flex; flex-direction: column; gap: 12px; text-align: center; }
    .prod-tags { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    .prod-tag { background: #2e1520; border: 1px solid rgba(255,255,255,0.1); padding: 6px 10px; border-radius: 10px; font-size: 12px; display: inline-flex; align-items: center; gap: 8px; }
  </style>
</head>
<body>
  <div id="lockScreen" class="lock-overlay">
    <div class="lock-box">
      <h2 style="margin:0;color:#fda4af;font-size:18px;">دخول التاجر — لوحة التحكم</h2>
      <div style="font-size:12px;color:#fbcfe8;">أدخل الرمز السري (الافتراضي: 1234)</div>
      <input id="pinInput" type="password" placeholder="••••" style="text-align:center;font-size:16px;" />
      <button type="button" class="btn-primary" id="unlockBtn">فتح لوحة التحكم</button>
    </div>
  </div>

  <div class="container">
    <div class="card top-bar">
      <div>
        <h1 id="storeTitle">Smartech COD Shield | نظام فلترة وتأكيد الطلبيات</h1>
        <div id="storeSubtitle" style="font-size:12px;color:#fbcfe8;margin-top:3px;">إدارة المنتجات، أسعار التوصيل، وتصدير الطلبيات المؤكدة إلى ZR Express</div>
      </div>
      <div class="top-actions">
        <a href="/shop" target="_blank" class="btn-shop">صفحة الشاري (/shop)</a>
        <button type="button" class="btn-export" id="exportBtn">تصدير المؤكدة لـ ZR Express (CSV)</button>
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
          <input id="qtyInput" name="quantity" type="number" min="1" value="1" required />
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
            <label>الرمز السري للدخول</label>
            <input id="setPin" name="admin_pin" required />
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
            <label>إضافة منتج جديد</label>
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
              <th>الدرجة</th>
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
    const wilayaSelect = document.getElementById('wilayaSelect');
    const communeSelect = document.getElementById('communeSelect');
    const customCommuneInput = document.getElementById('customCommuneInput');
    const productSelect = document.getElementById('productSelect');
    const unitPriceInput = document.getElementById('unitPriceInput');
    const qtyInput = document.getElementById('qtyInput');
    const deliveryTypeSelect = document.getElementById('deliveryTypeSelect');
    const deliveryPriceInput = document.getElementById('deliveryPriceInput');
    const totalPreviewInput = document.getElementById('totalPreviewInput');

    let settingsData = { store_title: '', store_subtitle: '', admin_pin: '1234', default_desk_fee: 450, default_home_fee: 750 };
    let productsList = [];
    let allOrders = [];
    let currentFilter = 'ACTIVE';

    function updateTotalPreview() {
      const u = Math.max(0, Number(unitPriceInput.value || 0));
      const q = Math.max(1, Number(qtyInput.value || 1));
      const d = Math.max(0, Number(deliveryPriceInput.value || 0));
      totalPreviewInput.value = `${(u * q) + d} دج`;
    }

    function applyDefaultDeliveryFee() {
      deliveryPriceInput.value = deliveryTypeSelect.value === 'للمنزل'
        ? settingsData.default_home_fee
        : settingsData.default_desk_fee;
      updateTotalPreview();
    }

    function syncSelectedProductPrice() {
      const found = productsList.find(p => p.name === productSelect.value);
      if (found) unitPriceInput.value = found.price;
      updateTotalPreview();
    }

    function populateCommunes(wilaya) {
      const communes = ALL_WILAYAS_COMMUNES[wilaya] || ["المركز", "أخرى (إدخال يدوي)"];
      communeSelect.innerHTML = communes.map(c => `<option value="${c}">${c}</option>`).join('');
      toggleCustomCommune();
    }

    function toggleCustomCommune() {
      const isCustom = communeSelect.value === "أخرى (إدخال يدوي)";
      customCommuneInput.classList.toggle("hidden", !isCustom);
      customCommuneInput.required = isCustom;
    }

    wilayaSelect.innerHTML = Object.keys(ALL_WILAYAS_COMMUNES).map(w => `<option value="${w}">${w}</option>`).join('');
    populateCommunes(wilayaSelect.value);

    wilayaSelect.addEventListener('change', () => populateCommunes(wilayaSelect.value));
    communeSelect.addEventListener('change', toggleCustomCommune);
    productSelect.addEventListener('change', syncSelectedProductPrice);
    deliveryTypeSelect.addEventListener('change', applyDefaultDeliveryFee);
    [unitPriceInput, qtyInput, deliveryPriceInput].forEach(el => el.addEventListener('input', updateTotalPreview));

    document.getElementById('unlockBtn').addEventListener('click', () => {
      if (document.getElementById('pinInput').value === settingsData.admin_pin) {
        sessionStorage.setItem('cod_unlocked', '1');
        document.getElementById('lockScreen').style.display = 'none';
      } else {
        alert('الرمز السري غير صحيح');
      }
    });

    async function loadSettingsAndProducts() {
      const [sRes, pRes] = await Promise.all([
        fetch('/api/settings', { cache: 'no-store' }),
        fetch('/api/products', { cache: 'no-store' })
      ]);
      settingsData = await sRes.json();
      productsList = await pRes.json();

      if (sessionStorage.getItem('cod_unlocked') === '1') {
        document.getElementById('lockScreen').style.display = 'none';
      }

      document.getElementById('storeTitle').textContent = settingsData.store_title;
      document.getElementById('storeSubtitle').textContent = settingsData.store_subtitle;
      document.title = settingsData.store_title;
      document.getElementById('setTitle').value = settingsData.store_title;
      document.getElementById('setPin').value = settingsData.admin_pin;
      document.getElementById('setDeskFee').value = settingsData.default_desk_fee;
      document.getElementById('setHomeFee').value = settingsData.default_home_fee;

      productSelect.innerHTML = productsList.map(p => `<option value="${p.name}">${p.name}</option>`).join('');
      document.getElementById('productTags').innerHTML = productsList.map(p => `
        <span class="prod-tag">
          <b>${p.name}</b> (${p.price} دج)
          ${productsList.length > 1 ? `<button type="button" class="btn-sm bad" onclick="deleteProduct(${p.id})">×</button>` : ''}
        </span>
      `).join('');

      syncSelectedProductPrice();
      applyDefaultDeliveryFee();
    }

    function renderTable() {
      const rows = currentFilter === 'ACTIVE'
        ? allOrders.filter(o => o.status !== 'ملغى')
        : allOrders.filter(o => o.status === currentFilter);

      document.getElementById('ordersBody').innerHTML = rows.map(o => `
        <tr>
          <td>${o.id}</td>
          <td>${o.client_name}</td>
          <td dir="ltr">${o.phone}</td>
          <td>${o.wilaya} - ${o.commune}</td>
          <td>${o.product_name} × ${o.quantity}</td>
          <td>${o.delivery_type} (${o.delivery_price} دج)</td>
          <td><b>${o.total_price} دج</b></td>
          <td>${o.source}</td>
          <td><b>${o.score}/100</b></td>
          <td>${o.status}</td>
          <td class="actions">
            <button class="btn-sm ok" onclick="setStatus(${o.id}, 'مؤكد')">مؤكد</button>
            <button class="btn-sm warn" onclick="setStatus(${o.id}, 'لم يرد')">لم يرد</button>
            <button class="btn-sm bad" onclick="setStatus(${o.id}, 'ملغى')">ملغى</button>
            <button class="btn-sm del" onclick="deleteOrder(${o.id})">حذف</button>
          </td>
        </tr>
      `).join('');
    }

    async function loadOrders() {
      const res = await fetch('/api/orders', { cache: 'no-store' });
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
      await fetch(`/api/orders/${id}/status`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status })
      });
      await loadOrders();
    }

    async function deleteOrder(id) {
      await fetch(`/api/orders/${id}/delete`, { method: 'POST' });
      await loadOrders();
    }

    async function deleteProduct(id) {
      await fetch(`/api/products/${id}/delete`, { method: 'POST' });
      await loadSettingsAndProducts();
    }

    document.getElementById('settingsForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const payload = Object.fromEntries(new FormData(e.target).entries());
      payload.store_subtitle = settingsData.store_subtitle;
      await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      await loadSettingsAndProducts();
    });

    document.getElementById('addProductForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const payload = Object.fromEntries(new FormData(e.target).entries());
      await fetch('/api/products', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      e.target.reset();
      await loadSettingsAndProducts();
    });

    document.getElementById('exportBtn').addEventListener('click', async () => {
      const res = await fetch('/api/export/zr-express');
      if (!res.ok) return;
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
    });

    document.getElementById('orderForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const formData = Object.fromEntries(new FormData(e.target).entries());
      if (formData.commune === "أخرى (إدخال يدوي)") {
        formData.commune = customCommuneInput.value.trim() || "أخرى";
      }

      await fetch('/api/orders', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(formData)
      });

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
    });

    setInterval(() => {
      fetch('/api/ping', { cache: 'no-store' }).catch(() => {});
    }, 2000);

    window.addEventListener('pagehide', () => {
      navigator.sendBeacon('/api/close');
    });

    (async () => {
      await loadSettingsAndProducts();
      await loadOrders();
      updateTotalPreview();
    })();
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global DASHBOARD_OPENED, LAST_PING
        parsed = urlparse(self.path)
        if parsed.path == "/":
            DASHBOARD_OPENED = True
            LAST_PING = time.time()
            body = ADMIN_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/ping":
            LAST_PING = time.time()
            self._send_json({"ok": True})
        elif parsed.path == "/shop":
            body = SHOP_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/settings":
            with get_conn() as conn:
                row = dict(conn.execute("SELECT * FROM settings WHERE id = 1").fetchone())
            self._send_json(row)
        elif parsed.path == "/api/products":
            with get_conn() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()]
            self._send_json(rows)
        elif parsed.path == "/api/orders":
            with get_conn() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()]
            self._send_json(rows)
        elif parsed.path == "/api/export/zr-express":
            with get_conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM orders WHERE status = 'مؤكد' ORDER BY id ASC"
                ).fetchall()
                conn.execute(
                    "UPDATE orders SET status = 'مُصدّر لـ ZR Express' WHERE status = 'مؤكد'"
                )
                conn.commit()

            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["Nom", "Telephone", "Wilaya", "Commune", "Produit", "Quantite", "Type_Livraison", "Prix_Livraison", "Total_COD", "Source"])
            for r in rows:
                writer.writerow(
                    [r["client_name"], r["phone"], r["wilaya"], r["commune"], r["product_name"], r["quantity"], r["delivery_type"], r["delivery_price"], r["total_price"], r["source"]]
                )
            raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="zr_express_confirmed.csv"')
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        else:
            self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8")) if raw.strip() else {}

        if parsed.path == "/api/close":
            self._send_json({"ok": True})
            threading.Timer(0.5, lambda: os._exit(0)).start()
        elif parsed.path == "/api/settings":
            title = str(data.get("store_title", "")).strip() or "Smartech COD Shield"
            subtitle = str(data.get("store_subtitle", "")).strip() or ""
            admin_pin = str(data.get("admin_pin", "1234")).strip() or "1234"
            desk_fee = max(0, int(data.get("default_desk_fee", 450) or 0))
            home_fee = max(0, int(data.get("default_home_fee", 750) or 0))
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE settings
                    SET store_title = ?, store_subtitle = ?, admin_pin = ?, default_desk_fee = ?, default_home_fee = ?
                    WHERE id = 1
                    """,
                    (title, subtitle, admin_pin, desk_fee, home_fee),
                )
                conn.commit()
            self._send_json({"ok": True})
        elif parsed.path == "/api/products":
            name = str(data.get("name", "")).strip()
            price = max(0, int(data.get("price", 0) or 0))
            if name:
                with get_conn() as conn:
                    conn.execute("INSERT OR REPLACE INTO products (name, price) VALUES (?, ?)", (name, price))
                    conn.commit()
            self._send_json({"ok": True})
        elif parsed.path.startswith("/api/products/") and parsed.path.endswith("/delete"):
            parts = parsed.path.strip("/").split("/")
            prod_id = int(parts[2])
            with get_conn() as conn:
                conn.execute("DELETE FROM products WHERE id = ?", (prod_id,))
                conn.commit()
            self._send_json({"ok": True})
        elif parsed.path == "/api/orders":
            client_name = str(data.get("client_name", "")).strip()
            phone = str(data.get("phone", "")).strip()
            wilaya = str(data.get("wilaya", "")).strip()
            commune = str(data.get("commune", "")).strip()
            product_name = str(data.get("product_name", "Soundcore A7PRO")).strip() or "Soundcore A7PRO"
            unit_price = max(0, int(data.get("unit_price", 0) or 0))
            quantity = max(1, int(data.get("quantity", 1) or 1))
            delivery_type = str(data.get("delivery_type", "للمكتب")).strip() or "للمكتب"
            delivery_price = max(0, int(data.get("delivery_price", 0) or 0))
            total_price = (unit_price * quantity) + delivery_price
            source = str(data.get("source", "TikTok Ads")).strip() or "TikTok Ads"

            with get_conn() as conn:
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
        elif parsed.path.startswith("/api/orders/") and parsed.path.endswith("/status"):
            parts = parsed.path.strip("/").split("/")
            order_id = int(parts[2])
            status = str(data.get("status", "قيد الانتظار")).strip()
            with get_conn() as conn:
                conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
                conn.commit()
            self._send_json({"ok": True, "id": order_id, "status": status})
        elif parsed.path.startswith("/api/orders/") and parsed.path.endswith("/delete"):
            parts = parsed.path.strip("/").split("/")
            order_id = int(parts[2])
            with get_conn() as conn:
                conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
                conn.commit()
            self._send_json({"ok": True, "deleted_id": order_id})
        else:
            self._send_json({"error": "Not found"}, 404)

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    init_db()
    threading.Thread(target=auto_shutdown_watcher, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"COD Filter running at http://127.0.0.1:{PORT}")
    server.serve_forever()