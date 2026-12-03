import requests
import json
import time
import threading
import re
from datetime import datetime
import pytz
import os
from flask import Flask

# =========================
# CONFIG
# =========================

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
MY_CHAT_ID = "9117707312"

ISRAEL_TZ = pytz.timezone("Asia/Jerusalem")

SYSTEM_TIMES = ["00:00", "08:00", "08:01", "08:07", "08:11", "08:15"]
DEFAULT_KEYWORDS = ["BUY", "TERMINAL"]
CONFIG_FILE = "bot_config.json"

user_states = {}
last_status = {}
last_sent_dashboard = {}
auth_error_notified = False

config_lock = threading.Lock()

# =========================
# PERSISTENT CONFIG
# =========================

def load_config():
    default_data = {
        "manual_times": [],
        "custom_keywords": [],
        "dashboard_enabled": True
    }
    if not os.path.exists(CONFIG_FILE):
        return default_data
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            "manual_times": list(dict.fromkeys(data.get("manual_times", []))),
            "custom_keywords": list(dict.fromkeys(
                kw.strip() for kw in data.get("custom_keywords", []) if kw and kw.strip()
            )),
            "dashboard_enabled": bool(data.get("dashboard_enabled", True))
        }
    except Exception as e:
        print(f"Error loading config: {e}")
        return default_data

def save_config(data):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Error saving config: {e}")

bot_config = load_config()

def get_dashboard_enabled():
    with config_lock:
        return bot_config["dashboard_enabled"]

def set_dashboard_enabled(val):
    with config_lock:
        bot_config["dashboard_enabled"] = val
        save_config(bot_config)

def get_manual_times():
    with config_lock:
        return list(bot_config["manual_times"])

def add_manual_time(t):
    with config_lock:
        if t in SYSTEM_TIMES or t in bot_config["manual_times"]:
            return False
        bot_config["manual_times"].append(t)
        bot_config["manual_times"].sort()
        save_config(bot_config)
        return True

def remove_manual_time(t):
    with config_lock:
        if t not in bot_config["manual_times"]:
            return False
        bot_config["manual_times"].remove(t)
        save_config(bot_config)
        return True

def get_all_keywords():
    with config_lock:
        return list(dict.fromkeys(DEFAULT_KEYWORDS + bot_config["custom_keywords"]))

def get_custom_keywords():
    with config_lock:
        return list(bot_config["custom_keywords"])

def add_custom_keyword(kw):
    cleaned = " ".join(kw.strip().split())
    if not cleaned:
        return "empty"
    with config_lock:
        existing_upper = {k.upper() for k in DEFAULT_KEYWORDS + bot_config["custom_keywords"]}
        if cleaned.upper() in existing_upper:
            return "exists"
        bot_config["custom_keywords"].append(cleaned)
        save_config(bot_config)
        return "added"

def remove_custom_keyword(kw):
    cleaned = " ".join(kw.strip().split())
    with config_lock:
        for idx, existing in enumerate(bot_config["custom_keywords"]):
            if existing.upper() == cleaned.upper():
                bot_config["custom_keywords"].pop(idx)
                save_config(bot_config)
                return True
        return False

def is_valid_hhmm(t):
    if not re.fullmatch(r"\d{2}:\d{2}", t):
        return False
    hh, mm = map(int, t.split(":"))
    return 0 <= hh <= 23 and 0 <= mm <= 59

# =========================
# MENUS (REPLY KEYBOARD)
# =========================

def main_menu():
    enabled = get_dashboard_enabled()
    return {
        "keyboard": [
            [{"text": "🔥 בדוק פריטים במעקב עכשיו"}],
            [{"text": "📊 דוח מספרי קצר"}, {"text": "📄 דוח מוצרים מפורט"}],
            [{"text": "🎯 ניהול מעקב"}, {"text": "⏰ ניהול זמנים"}],
            [{"text": f"📊 דשבורד אוטומטי: {'ON 🟢' if enabled else 'OFF 🔴'}"}]
        ],
        "resize_keyboard": True,
        "one_time_keyboard": False
    }

def time_menu():
    return {
        "keyboard": [
            [{"text": "➕ הוסף זמן"}, {"text": "🗑 מחק זמן"}],
            [{"text": "📋 רשימת זמנים"}],
            [{"text": "⬅️ חזרה לתפריט הראשי"}]
        ],
        "resize_keyboard": True,
        "one_time_keyboard": False
    }

def tracking_menu():
    return {
        "keyboard": [
            [{"text": "➕ הוסף מילת מעקב"}, {"text": "🗑 הסר מילת מעקב"}],
            [{"text": "📋 רשימת מילות מעקב"}],
            [{"text": "⬅️ חזרה לתפריט הראשי"}]
        ],
        "resize_keyboard": True,
        "one_time_keyboard": False
    }

# =========================
# TELEGRAM API HELPERS
# =========================

def split_text_safely(text, max_len=3800):
    if len(text) <= max_len:
        return [text]
    chunks = []
    current = ""
    for line in text.split("\n"):
        if len(line) > max_len:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(line), max_len):
                chunks.append(line[i:i + max_len])
            continue
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > max_len:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks

def send_telegram(text, reply_markup=None, chat_id=MY_CHAT_ID):
    if not TELEGRAM_TOKEN:
        print("WARNING: TELEGRAM_TOKEN environment variable is missing!")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    parts = split_text_safely(text)
    for idx, part in enumerate(parts):
        payload = {
            "chat_id": chat_id,
            "text": part,
            "parse_mode": "HTML"
        }
        if reply_markup and idx == len(parts) - 1:
            payload["reply_markup"] = reply_markup
        try:
            requests.post(url, json=payload, timeout=10)
        except Exception as e:
            print(f"Error sending message: {e}")

# =========================
# STRAUSS API
# =========================

def get_all_items():
    global auth_error_notified
    try:
        if not os.path.exists("strauss_keys.json"):
            print("WARNING: strauss_keys.json not found in current directory!")
            return {}

        with open("strauss_keys.json", "r", encoding="utf-8") as f:
            keys = json.load(f)

        headers = dict(keys.get("headers", {}))
        headers.pop("content-length", None)
        headers.pop("accept-encoding", None)

        url = "https://cc.strauss-group.com/api/gifts/getGiftsPaginated"
        final_inventory = {}
        categories = [None, 1000, 1001, 1002, 1003, 1004, 1005]
        got_any_200 = False

        for cat in categories:
            for page in range(0, 5):
                payload = {
                    "requestPage": page,
                    "pageSize": 50,
                    "searchTerm": "",
                    "subCategoryId": None
                }
                if cat:
                    payload["categoryId"] = cat

                try:
                    r = requests.post(url, headers=headers, json=payload, timeout=10)
                    if r.status_code in (401, 403):
                        if not auth_error_notified:
                            auth_error_notified = True
                            send_telegram("⚠️ המפתחות ב-<code>strauss_keys.json</code> פגי תוקף (401/403). יש לעדכן אותם.")
                        return {}

                    if r.status_code != 200:
                        break

                    got_any_200 = True
                    body = r.json().get("body", {})
                    items = body.get("gifts") or body.get("items") or []

                    if not items:
                        break

                    for item in items:
                        title = item.get("title") or item.get("name") or "Unknown"
                        stock = item.get("stockCount") or 0
                        points = item.get("points", 0)
                        final_inventory[title] = {"stock": stock, "points": points}
                except Exception:
                    break

        if got_any_200:
            auth_error_notified = False
        return final_inventory
    except Exception as e:
        print(f"API General Error: {e}")
        return {}

def matching_keywords(name):
    upper_name = name.upper()
    return [kw for kw in get_all_keywords() if kw.upper() in upper_name]

def is_tracked_item(name):
    return len(matching_keywords(name)) > 0

def filter_tracked(items):
    return {k: v for k, v in items.items() if is_tracked_item(k)}

def all_times():
    return sorted(set(SYSTEM_TIMES + get_manual_times()))

# =========================
# ACTIONS
# =========================

def send_dashboard_report(chat_id=MY_CHAT_ID):
    items = get_all_items()
    if not items:
        send_telegram("⚠️ שגיאה בשליפת נתונים (אולי חסר קובץ מפתחות או שפג תוקפם?)", chat_id=chat_id)
        return

    tracked = filter_tracked(items)
    tracked_in_stock = sum(1 for v in tracked.values() if v["stock"] > 0)

    total = len(items)
    in_stock = sum(1 for v in items.values() if v["stock"] > 0)
    out_stock = total - in_stock
    now = datetime.now(ISRAEL_TZ).strftime("%H:%M:%S")

    text = f"📊 <b>דוח מצב מלאי</b>\n\n"
    text += f"🎯 פריטים במעקב: {len(tracked)} (זמינים: {tracked_in_stock})\n"
    text += f"📦 סה״כ פריטים: {total}\n"
    text += f"🟢 במלאי: {in_stock}\n"
    text += f"🔴 אזל: {out_stock}\n\n"
    text += f"🕒 נכון לשעה: {now}"

    send_telegram(text, chat_id=chat_id)

def send_detailed_report(chat_id=MY_CHAT_ID):
    items = get_all_items()
    if not items:
        send_telegram("⚠️ שגיאה בשליפת נתונים (אולי חסר קובץ מפתחות או שפג תוקפם?)", chat_id=chat_id)
        return

    tracked_items = filter_tracked(items)

    in_stock = []
    out_of_stock = []

    for name, data in items.items():
        if is_tracked_item(name):
            continue
        if data["stock"] > 0:
            in_stock.append(f"• {name} ({data['stock']} יח')")
        else:
            out_of_stock.append(f"• {name}")

    now = datetime.now(ISRAEL_TZ).strftime("%H:%M:%S")

    text = f"📊 <b>דוח מוצרים מפורט</b>\n"
    text += f"🕒 נכון לשעה: {now}\n"
    text += f"───────────────────\n\n"

    text += f"🎯 <b>פריטים במעקב ({len(tracked_items)}):</b>\n"
    if tracked_items:
        for name, data in tracked_items.items():
            status_icon = "🟢" if data["stock"] > 0 else "🔴"
            text += f"{status_icon} {name} (מלאי: {data['stock']})\n"
    else:
        text += "לא נמצאו פריטים התואמים למילות המעקב.\n"

    text += f"\n───────────────────\n\n"

    text += f"🟢 <b>שאר המוצרים במלאי ({len(in_stock)} פריטים):</b>\n"
    if in_stock:
        text += "\n".join(in_stock)
    else:
        text += "אין פריטים במלאי.\n"

    text += f"\n\n───────────────────\n\n"

    text += f"🔴 <b>שאר המוצרים שאזלו ({len(out_of_stock)} פריטים):</b>\n"
    if out_of_stock:
        text += "\n".join(out_of_stock)
    else:
        text += "אין פריטים שאזלו.\n"

    send_telegram(text, chat_id=chat_id)

def check_tracked_now():
    items = get_all_items()
    if not items:
        return "⚠️ לא הצלחתי לשלוף נתונים מהמערכת כרגע."

    default_kws = list(dict.fromkeys(DEFAULT_KEYWORDS))
    custom_kws = [
        kw for kw in get_custom_keywords()
        if kw.upper() not in {d.upper() for d in default_kws}
    ]
    all_kws = default_kws + custom_kws

    if not all_kws:
        return "לא מוגדרות מילות מעקב כרגע."

    grouped_in_stock = {kw: [] for kw in all_kws}
    assigned_items = set()

    for kw in all_kws:
        kw_upper = kw.upper()
        for name, data in items.items():
            if name in assigned_items:
                continue
            if kw_upper in name.upper() and data["stock"] > 0:
                grouped_in_stock[kw].append((name, data["stock"]))
                assigned_items.add(name)

    def render_section(title, kw_list):
        section = f"\n<b>{title}</b>\n"
        if not kw_list:
            return section + "• אין מילות חיפוש ברשימה זו\n"
        for kw in kw_list:
            section += f"\n🔎 <b>{kw}:</b>\n"
            found = grouped_in_stock.get(kw, [])
            if found:
                for name, stock in found:
                    section += f"• {name} ({stock} במלאי)\n"
            else:
                section += "• אין פריטים זמינים כרגע\n"
        return section

    text = "🟢 <b>פריטים במעקב הזמינים עכשיו (לפי מילות חיפוש):</b>\n"
    text += render_section("📌 מילות חיפוש מוגדרות מראש:", default_kws)
    text += "\n───────────────────\n"
    text += render_section("➕ מילות מעקב שהוספתי:", custom_kws)

    return text.strip()

# =========================
# BACKGROUND MONITORS
# =========================

def monitor_stock():
    global last_status
    print("Background Thread: Stock monitor initialized.")
    while True:
        try:
            items = get_all_items()
            if items:
                tracked = filter_tracked(items)
                for name, data in tracked.items():
                    current_stock = data["stock"]
                    old_stock = last_status.get(name)

                    if old_stock is not None and old_stock != current_stock:
                        if current_stock > 0 and old_stock == 0:
                            send_telegram(f"🟢 <b>{name}</b>\nחזר למלאי! 🎉 ({current_stock} זמינים)")
                        elif current_stock == 0 and old_stock > 0:
                            send_telegram(f"🔴 <b>{name}</b>\nאזל מהמלאי.")
                        else:
                            send_telegram(f"🔄 <b>{name}</b>\nשינוי מלאי: מ-{old_stock} ל-{current_stock} יח'.")

                    last_status[name] = current_stock
            time.sleep(60)
        except Exception as e:
            print(f"Monitor stock exception: {e}")
            time.sleep(60)

def monitor_schedules():
    global last_sent_dashboard
    print("Background Thread: Schedule monitor initialized.")
    while True:
        try:
            if not get_dashboard_enabled():
                time.sleep(30)
                continue

            now = datetime.now(ISRAEL_TZ).strftime("%H:%M")
            today = datetime.now(ISRAEL_TZ).date()

            if now in all_times():
                if last_sent_dashboard.get(now) != today:
                    send_dashboard_report()
                    last_sent_dashboard[now] = today
            time.sleep(30)
        except Exception as e:
            print(f"Monitor schedules exception: {e}")
            time.sleep(30)

# =========================
# TELEGRAM BOT HANDLER
# =========================

def handle_updates():
    last_id = 0
    print("Background Thread: Telegram updater initialized.")
    send_telegram("🚀 הבוט הופעל בהצלחה בענן!", main_menu())

    while True:
        try:
            if not TELEGRAM_TOKEN:
                time.sleep(10)
                continue

            r = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
                params={"offset": last_id + 1, "timeout": 20},
                timeout=30
            )
            if r.status_code != 200:
                time.sleep(5)
                continue

            data = r.json()

            for u in data.get("result", []):
                last_id = u["update_id"]

                if "message" in u and "text" in u["message"]:
                    text = u["message"]["text"].strip()
                    chat_id = str(u["message"]["chat"]["id"])

                    if chat_id != MY_CHAT_ID:
                        continue

                    state = user_states.get(chat_id)

                    # --- קלט זמנים ---
                    if state == "waiting_for_add_time":
                        if is_valid_hhmm(text):
                            if add_manual_time(text):
                                send_telegram(f"✅ הזמן <b>{text}</b> נוסף ונשמר!", chat_id=chat_id)
                            else:
                                send_telegram(f"⚠️ הזמן {text} כבר קיים.", chat_id=chat_id)
                        else:
                            send_telegram("❌ פורמט שגוי. יש להקליד שעה תקינה כגון 14:30", chat_id=chat_id)
                        user_states[chat_id] = None
                        send_telegram("חזרה לתפריט הזמנים:", reply_markup=time_menu(), chat_id=chat_id)
                        continue

                    elif state == "waiting_for_remove_time":
                        if remove_manual_time(text):
                            send_telegram(f"✅ הזמן <b>{text}</b> הוסר!", chat_id=chat_id)
                        else:
                            send_telegram("❌ הזמן לא נמצא ברשימה הידנית.", chat_id=chat_id)
                        user_states[chat_id] = None
                        send_telegram("חזרה לתפריט הזמנים:", reply_markup=time_menu(), chat_id=chat_id)
                        continue

                    # --- קלט מילות מעקב ---
                    elif state == "waiting_for_add_keyword":
                        res = add_custom_keyword(text)
                        if res == "added":
                            send_telegram(f"✅ נוספה מילת מעקב: <b>{text}</b>", chat_id=chat_id)
                        elif res == "exists":
                            send_telegram(f"⚠️ מילת המעקב <b>{text}</b> כבר קיימת.", chat_id=chat_id)
                        else:
                            send_telegram("❌ לא הוזנה מילת מעקב תקינה.", chat_id=chat_id)
                        user_states[chat_id] = None
                        send_telegram("חזרה לתפריט ניהול מעקב:", reply_markup=tracking_menu(), chat_id=chat_id)
                        continue

                    elif state == "waiting_for_remove_keyword":
                        if remove_custom_keyword(text):
                            send_telegram(f"✅ מילת המעקב <b>{text}</b> הוסרה.", chat_id=chat_id)
                        else:
                            send_telegram("❌ מילת המעקב לא נמצאה ברשימה הידנית (לא ניתן להסיר ברירות מחדל).", chat_id=chat_id)
                        user_states[chat_id] = None
                        send_telegram("חזרה לתפריט ניהול מעקב:", reply_markup=tracking_menu(), chat_id=chat_id)
                        continue

                    # --- כפתורים ראשיים ---
                    if text in ["🔥 בדוק פריטים במעקב עכשיו", "🔥 בדוק BUYME ו-TERMINAL X עכשיו", "🔥 בדוק BUYME עכשיו"]:
                        send_telegram(check_tracked_now(), reply_markup=main_menu(), chat_id=chat_id)

                    elif text == "📊 דוח מספרי קצר":
                        send_dashboard_report(chat_id=chat_id)

                    elif text == "📄 דוח מוצרים מפורט":
                        send_detailed_report(chat_id=chat_id)

                    elif text == "🎯 ניהול מעקב":
                        send_telegram("🎯 תפריט ניהול מילות מעקב פתוח במקלדת למטה:", reply_markup=tracking_menu(), chat_id=chat_id)

                    elif text == "⏰ ניהול זמנים":
                        send_telegram("⏰ תפריט ניהול זמנים פתוח במקלדת למטה:", reply_markup=time_menu(), chat_id=chat_id)

                    elif text in ["⬅️ חזרה לתפריט הראשי", "⬅️ חזרה לתפריט הראשית", "/start", "תפריט"]:
                        user_states[chat_id] = None
                        send_telegram("תפריט ראשי:", reply_markup=main_menu(), chat_id=chat_id)

                    elif text.startswith("📊 דשבורד אוטומטי:"):
                        new_state = not get_dashboard_enabled()
                        set_dashboard_enabled(new_state)
                        status_text = "הופעל 🟢" if new_state else "כובה 🔴"
                        send_telegram(f"הדשבורד האוטומטי {status_text}", reply_markup=main_menu(), chat_id=chat_id)

                    # --- כפתורי תפריט מעקב ---
                    elif text == "➕ הוסף מילת מעקב":
                        user_states[chat_id] = "waiting_for_add_keyword"
                        send_telegram("✍️ הקלד מילת מפתח או חלק משם מוצר למעקב (למשל: <code>גולדה</code> או <code>XTRA</code>):", chat_id=chat_id)

                    elif text == "🗑 הסר מילת מעקב":
                        user_states[chat_id] = "waiting_for_remove_keyword"
                        custom = get_custom_keywords()
                        custom_str = ", ".join(custom) if custom else "אין מילות מעקב נוספות"
                        send_telegram(f"🗑 הקלד מילת מעקב להסרה מתוך הרשימה הנוספת:\n<b>{custom_str}</b>", chat_id=chat_id)

                    elif text == "📋 רשימת מילות מעקב":
                        all_kw = get_all_keywords()
                        kw_str = "\n".join(f"• {k}" for k in all_kw)
                        send_telegram(f"🎯 <b>מילות מעקב פעילות:</b>\n{kw_str}", reply_markup=tracking_menu(), chat_id=chat_id)

                    # --- כפתורי תפריט זמנים ---
                    elif text == "➕ הוסף זמן":
                        user_states[chat_id] = "waiting_for_add_time"
                        send_telegram("✍️ הקלד זמן להוספה בפורמט HH:MM (למשל: 14:30):", chat_id=chat_id)

                    elif text == "🗑 מחק זמן":
                        user_states[chat_id] = "waiting_for_remove_time"
                        custom_times = ", ".join(get_manual_times()) if get_manual_times() else "אין זמנים ידניים"
                        send_telegram(f"🗑 הקלד זמן למחיקה מתוך הרשימה הידנית:\n<b>{custom_times}</b>", chat_id=chat_id)

                    elif text == "📋 רשימת זמנים":
                        times_str = ", ".join(all_times())
                        send_telegram(f"⏰ <b>זמנים מוגדרים:</b>\n{times_str}", reply_markup=time_menu(), chat_id=chat_id)

        except Exception as e:
            print(f"Telegram Handler Exception: {e}")
            time.sleep(5)

# =========================
# WEB SERVER FOR RENDER
# =========================

app = Flask(__name__)

@app.route("/")
def home():
    return "BOT IS RUNNING WELL!"

def start_bot_threads():
    print("Starting background threads...")
    threading.Thread(target=monitor_stock, daemon=True).start()
    threading.Thread(target=monitor_schedules, daemon=True).start()
    threading.Thread(target=handle_updates, daemon=True).start()

# =========================
# START
# =========================

if __name__ == "__main__":
    threading.Timer(2.0, start_bot_threads).start()

    port = int(os.environ.get("PORT", 10000))
    print(f"Starting Flask web server on port {port}...")
    app.run(host="0.0.0.0", port=port)
